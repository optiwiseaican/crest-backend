"""Calibration history endpoints (/api/calibration/history).

Permissions: reading needs `view_calibration_reports`; exporting needs `export_data`;
deleting needs `delete_logs`; adding a record by hand needs `perform_calibration`.
"""
import json
from datetime import datetime
from typing import List, Optional

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from ... import background
from ...config import settings
from ...deps import require_permission, require_recent_reauth
from ...services import calibration_compliance as compliance
from ...services import file_service as files
from ...services.audit_policies import ReasonError, validate_reason
from ...services.esignature_service import ESignatureService
from ...domain.calibration_engine import BUFFER_COUNTS, slope_status
from ...infrastructure.calibration_history_store_db import (
    CalibrationHistoryStore, STATUS_IMPORTED, new_calibration_id,
)
from ...infrastructure.database import get_db
from ...services.audit_service import AuditService
from ...utils.csv_export import build_csv

MAX_EXPORT_ROWS = 5000


class CalibrationPointIn(BaseModel):
    step: int = Field(..., ge=0, le=9)
    buffer_ph: float = Field(..., gt=0, lt=14)
    buffer_name: str = Field(..., max_length=40)
    captured_voltage: float
    datetime: str = Field(..., max_length=40)


class CalibrationSaveRequest(BaseModel):
    device_id: str = Field(..., max_length=50)
    mode: str
    temperature: Optional[float] = None
    slope_average: float
    points: List[CalibrationPointIn] = Field(..., min_length=2, max_length=10)
    notes: Optional[str] = Field(None, max_length=500)
    sensor_id: Optional[str] = None


class InvalidateRequest(BaseModel):
    reason: str = Field(max_length=500)


def _json_or(value, default):
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def _with_status(calibration: dict) -> dict:
    calibration["slope_status"] = slope_status(calibration.get("slope_average"))
    calibration["failure_reasons"] = _json_or(calibration.get("failure_reasons"), [])
    calibration["acceptance_profile"] = _json_or(calibration.get("acceptance_profile"), None)
    calibration["invalidated"] = calibration.get("invalidated_at") is not None
    # In use = accepted on this instrument and not invalidated.
    calibration["usable"] = (calibration.get("status") == "completed"
                             and not calibration["invalidated"])
    return calibration


async def _with_review(db: aiosqlite.Connection, calibrations: List[dict]) -> List[dict]:
    """Add each record's electronic-signature stage."""
    ids = [c["calibration_id"] for c in calibrations]
    by_record: dict = {}
    if ids:
        cursor = await db.execute(
            "SELECT * FROM electronic_signatures WHERE record_type = 'calibration' "
            "AND version_id = 'V1' AND authentication_result = 'SUCCESS' "
            "AND outcome_status NOT LIKE 'FAILED%' "
            f"AND record_id IN ({','.join('?' * len(ids))}) ORDER BY id", ids)
        for row in await cursor.fetchall():
            by_record.setdefault(row["record_id"], []).append(dict(row))
    for calibration in calibrations:
        state = ESignatureService.stage_of(by_record.get(calibration["calibration_id"], []))
        calibration["review_stage"] = state["stage"]
        calibration["review_stage_label"] = state["stage_label"]
        _with_status(calibration)
    return calibrations


def get_router(get_current_user_dependency=None) -> APIRouter:
    router = APIRouter(prefix="/api/calibration/history", tags=["calibration_history"])

    can_view = require_permission("view_calibration_reports")
    can_export = require_permission("export_data")
    can_delete = require_permission("delete_logs")
    can_calibrate = require_permission("perform_calibration")

    async def _find(db: aiosqlite.Connection, calibration_id: str) -> dict:
        if calibration_id.isdigit():
            calibration = await CalibrationHistoryStore.get_calibration(db, row_id=int(calibration_id))
        else:
            calibration = await CalibrationHistoryStore.get_calibration(db, calibration_id=calibration_id)
        if calibration is None:
            raise HTTPException(status_code=404, detail="Calibration not found")
        return calibration

    @router.post("")
    async def save_calibration(
            request: CalibrationSaveRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_calibrate),
    ):
        """Add a calibration record that was produced elsewhere.

        It is stored with status 'imported' and is never used to convert pH: only a
        calibration finalised on this instrument (POST /api/calibration/finalize) is.
        """
        if request.mode not in BUFFER_COUNTS:
            raise HTTPException(status_code=400, detail="mode must be '3_point' or '5_point'")
        if request.sensor_id is not None and request.sensor_id not in settings.SENSOR_IDS:
            raise HTTPException(status_code=404, detail=f"Sensor {request.sensor_id} not found")
        calibration_id = new_calibration_id()
        try:
            row_id = await CalibrationHistoryStore.insert_calibration(
                db, calibration_id=calibration_id, device_id=request.device_id, mode=request.mode,
                temperature=request.temperature, slope_average=request.slope_average,
                slope_total=request.slope_average, status=STATUS_IMPORTED,
                user_id=current_user["id"], sensor_id=request.sensor_id, coefficients_json=None,
                points=[p.model_dump() for p in request.points], notes=request.notes)
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="calibration_record_import",
            entity_type="calibration", entity_id=calibration_id,
            new_value=f"Imported record for {request.sensor_id or request.device_id}, "
                      f"slope {request.slope_average:.1f}%",
            status="success")
        return {
            "id": row_id, "calibration_id": calibration_id, "device_id": request.device_id,
            "mode": request.mode, "temperature": request.temperature,
            "slope_average": request.slope_average, "status": STATUS_IMPORTED,
            "timestamp": datetime.now().isoformat(),
        }

    @router.get("")
    async def get_calibration_history(
            device_id: Optional[str] = Query(None, description="Filter by device ID"),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            limit: int = Query(50, ge=1, le=500),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        calibrations = await CalibrationHistoryStore.get_all_calibrations(
            db, device_id=device_id, sensor_id=sensor_id, limit=limit)
        return {"calibrations": await _with_review(db, calibrations)}

    @router.get("/last")
    async def get_last_calibration(
            device_id: Optional[str] = Query(None, description="Filter by device ID"),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        calibration = await CalibrationHistoryStore.get_last_calibration(
            db, device_id=device_id, sensor_id=sensor_id)
        return {"calibration": (await _with_review(db, [calibration]))[0] if calibration else None}

    # Static routes are declared before /{calibration_id}.

    @router.get("/stats")
    async def get_calibration_stats(
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        stats = await CalibrationHistoryStore.get_stats(db, sensor_id=sensor_id)
        if sensor_id:
            stats["sensor_id"] = sensor_id
        return stats

    @router.get("/export")
    async def export_calibrations_csv(
            device_id: Optional[str] = Query(None, description="Filter by device ID"),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            limit: int = Query(1000, ge=1, le=MAX_EXPORT_ROWS),
            format: str = Query("json", pattern="^(json|csv)$",
                                description="'csv' returns a text/csv file, 'json' wraps it in JSON"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_export),
    ):
        calibrations = await CalibrationHistoryStore.get_all_calibrations(
            db, device_id=device_id, sensor_id=sensor_id, limit=limit)
        csv_content = build_csv(
            ["ID", "Calibration ID", "Date", "Sensor ID", "Device ID", "Mode", "Temperature (°C)",
             "Slope (%)", "Result", "Status", "Performed By", "Points"],
            ([c["id"], c.get("calibration_id"), c.get("timestamp"), c.get("sensor_id"),
              c.get("device_id"), c.get("mode"), c.get("temperature"), c.get("slope_average"),
              slope_status(c.get("slope_average")), c.get("status"),
              c.get("performed_by_name") or c.get("performed_by_username"),
              "; ".join(f"pH {p['buffer_ph']}: {p['captured_voltage']} mV" for p in c.get("points", []))]
             for c in calibrations))
        await files.register(
            db, content=csv_content.encode("utf-8"), base_name=f"calibrations_{sensor_id or 'all'}", extension="csv", category=files.CALIBRATION_REPORT,
            report_type="calibration_history_csv", user=current_user, sensor_id=sensor_id)
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="calibration_export", entity_type="calibration",
            new_value=f"Exported {len(calibrations)} calibrations as CSV"
                      + (f" for sensor {sensor_id}" if sensor_id else ""),
            status="success")
        if format == "csv":
            filename = f"calibrations_{sensor_id or 'all'}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
            return Response(content=csv_content, media_type="text/csv; charset=utf-8",
                            headers={"Content-Disposition": f'attachment; filename="{filename}"'})
        return {"success": True, "count": len(calibrations), "csv": csv_content}

    @router.get("/export-pdf")
    async def export_calibrations_pdf(
            device_id: Optional[str] = Query(None, description="Filter by device ID"),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            limit: int = Query(1000, ge=1, le=MAX_EXPORT_ROWS),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_export),
    ):
        from ...utils.pdf_generator import PDFGenerator

        calibrations = await CalibrationHistoryStore.get_all_calibrations(
            db, device_id=device_id, sensor_id=sensor_id, limit=limit)
        rows = [{
            "id": c.get("id"),
            "timestamp": c.get("timestamp"),
            "sensor_id": c.get("sensor_id"),
            "calibration_type": c.get("mode"),
            "temperature": c.get("temperature"),
            "slope": c.get("slope_average"),
            "slope_status": slope_status(c.get("slope_average")),
            "performed_by": c.get("performed_by_name") or c.get("performed_by_username"),
        } for c in calibrations]
        pdf_bytes = PDFGenerator("Calibration History Report").generate_calibration_pdf(rows)
        await files.register(
            db, content=pdf_bytes, base_name=f"calibrations_{sensor_id or 'all'}", extension="pdf", category=files.CALIBRATION_REPORT,
            report_type="calibration_history_pdf", user=current_user, sensor_id=sensor_id)
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="calibration_export_pdf",
            entity_type="calibration",
            new_value=f"Exported {len(calibrations)} calibrations as PDF"
                      + (f" for sensor {sensor_id}" if sensor_id else ""),
            status="success")
        filename = f"calibrations_{sensor_id or 'all'}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
        return Response(content=pdf_bytes, media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @router.get("/{calibration_id}")
    async def get_calibration(
            calibration_id: str,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        """One calibration record ('CAL-...' id or numeric row id) with its points."""
        calibration = await _find(db, calibration_id)
        return {"calibration": (await _with_review(db, [calibration]))[0]}

    @router.get("/{calibration_id}/report")
    async def calibration_report(
            calibration_id: str,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_export),
    ):
        """The signed calibration report for one record, as a PDF. Each generation is kept
        in the file manager as a new version of this record's report."""
        import asyncio

        from ...utils.calibration_report import CalibrationReport

        calibration = (await _with_review(db, [await _find(db, calibration_id)]))[0]
        record_id = calibration["calibration_id"]
        signatures = await ESignatureService.history(db, "calibration", record_id)
        review = {**ESignatureService.stage_of(signatures), "signatures": signatures}
        version = (await (await db.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 FROM managed_files WHERE category = ? "
            "AND report_type = 'calibration_record_pdf' AND related_record_id = ?",
            (files.CALIBRATION_REPORT, record_id))).fetchone())[0]
        report_id = f"{record_id}-V{version}"
        generated_by = current_user.get("full_name") or current_user.get("username") or ""
        pdf_bytes = await asyncio.to_thread(
            lambda: CalibrationReport().build(calibration, review, report_id=report_id,
                                              version=version, generated_by=generated_by))
        stored = await files.register(
            db, content=pdf_bytes, base_name=f"calibration_report_{record_id}", extension="pdf",
            category=files.CALIBRATION_REPORT, report_type="calibration_record_pdf",
            user=current_user, related_record_id=record_id, sensor_id=calibration.get("sensor_id"))
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="calibration_report_generated",
            entity_type="calibration", entity_id=record_id, sensor_id=calibration.get("sensor_id"),
            new_value=(f"report_id={report_id}; file_id={stored['file_id']}; "
                       f"record_status={review['stage_label']}; signatures={len(signatures)}"),
            status="success")
        return Response(content=pdf_bytes, media_type="application/pdf", headers={
            "Content-Disposition": f'attachment; filename="{stored["file_name"]}"',
            "X-File-Id": stored["file_id"], "X-Report-Id": report_id})

    @router.post("/{calibration_id}/invalidate")
    async def invalidate_calibration(
            calibration_id: str,
            payload: InvalidateRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_delete),
            _confirmed: dict = Depends(require_recent_reauth()),
    ):
        """Take a calibration out of use. The record stays; the sensor falls back to its
        previous accepted calibration (or becomes uncalibrated). Needs a reason and a
        password confirmation in the last few minutes."""
        try:
            reason = validate_reason(payload.reason)
        except ReasonError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        calibration = await _find(db, calibration_id)
        if calibration.get("invalidated_at"):
            raise HTTPException(status_code=409, detail="This calibration is already invalidated")
        now_uses = None
        try:
            await compliance.invalidate(db, calibration["id"], reason, current_user)
            if calibration.get("sensor_id"):
                now_uses = await CalibrationHistoryStore.repoint_sensor(db, calibration["sensor_id"])
            await AuditService.log_action(
                db=db, user_id=current_user["id"], action="calibration_invalidated",
                entity_type="calibration", entity_id=str(calibration["calibration_id"]),
                sensor_id=calibration.get("sensor_id"),
                old_value=f"status={calibration.get('status')}; invalidated=False",
                new_value=f"invalidated=True; sensor_now_uses_calibration_row={now_uses or ''}",
                reason=reason, require_reason=True, status="success")
        except Exception:
            await db.rollback()
            raise
        background.invalidate_caches()
        return {"message": "Calibration invalidated", "sensor_id": calibration.get("sensor_id"),
                "sensor_now_uses_calibration": now_uses}

    @router.delete("/{calibration_id}")
    async def delete_calibration(
            calibration_id: str,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_delete),
    ):
        """Calibration records are permanent. The attempt is refused and audited."""
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="calibration_delete_blocked",
            entity_type="calibration", entity_id=calibration_id, status="failed",
            error_message="Calibration records cannot be deleted", best_effort=True)
        raise HTTPException(
            status_code=409,
            detail="Calibration records are permanent and cannot be deleted. "
                   "Invalidate the record instead.")

    return router
