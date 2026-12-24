"""Calibration workflow endpoints (/api/calibration).

Permissions: every step needs `perform_calibration`; printing needs `print_reports`;
reading the status needs any logged-in user.

One calibration can be in progress at a time. Errors:
  400  invalid request or the captured points cannot produce a calibration
  404  unknown sensor / calibration
  409  another sensor is being calibrated, no calibration in progress, or the
       reading is not stable yet
"""
import json
import logging
from typing import List, Optional

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ... import background
from ...config import settings
from datetime import datetime, timezone

from ...deps import get_current_user, require_change_reason, require_permission, user_has_permission
from ...services import calibration_compliance as compliance
from ...services import probe_service as probes
from ...services.audit_policies import ReasonError, format_utc, validate_reason
from ...domain.calibration_engine import (
    BUFFER_COUNTS, DEFAULT_BUFFERS, SLOPE_BANDS, CalibrationError, slope_status, validate_buffers,
)
from ...hardware.thermal_printer import get_printer, run_print
from ...infrastructure.calibration_history_store_db import (
    CalibrationHistoryStore, STATUS_COMPLETED, STATUS_FAILED, new_calibration_id,
)
from ...infrastructure.database import get_db
from ...services.audit_service import AuditService
from ...services.calibration_service import CalibrationService, CalibrationStateError

logger = logging.getLogger(__name__)

_BUFFER_COLUMNS = {"3_point": "buffer_values_3pt", "5_point": "buffer_values_5pt"}


class CalibrationPoint(BaseModel):
    step: int
    buffer_name: str
    captured_voltage: float
    datetime: str


class PrintCalibrationRequest(BaseModel):
    # Identify the calibration to print. The numbers on the printout always come from
    # the database; the remaining fields are only used to find the record.
    calibration_id: Optional[str] = Field(None, description="'CAL-...' id or the numeric row id")
    device_id: Optional[str] = None
    timestamp: Optional[str] = None
    mode: Optional[str] = None
    temperature: Optional[float] = None
    slope_average: Optional[float] = None
    points: Optional[List[CalibrationPoint]] = None


class StartCalibrationRequest(BaseModel):
    mode: str = Field(..., description="Calibration mode: '3_point' or '5_point'")


class UpdateBuffersRequest(BaseModel):
    mode: str = Field(..., description="'3_point' or '5_point'")
    buffers: List[float] = Field(..., description="Buffer pH values in ascending order")


class AcceptanceProfileRequest(BaseModel):
    reason: str = Field(max_length=500)
    settings: dict


class CaptureBufferRequest(BaseModel):
    buffer_index: int = Field(..., ge=0, description="Buffer step index (0-based)")
    # Ignored: the buffer for a step is the one stored for the sensor when calibration started.
    buffer_ph: Optional[float] = None


def get_router(service: CalibrationService, get_current_user_dependency=None):
    router = APIRouter(prefix="/api/calibration", tags=["calibration"])
    can_calibrate = require_permission("perform_calibration")
    can_print = require_permission("print_reports")
    can_configure = require_permission("configure_device")

    def _check_mode(mode: str) -> None:
        if mode not in BUFFER_COUNTS:
            raise HTTPException(status_code=400, detail="Mode must be '3_point' or '5_point'")

    async def _sensor_or_404(db: aiosqlite.Connection, sensor_id: str) -> dict:
        cursor = await db.execute("SELECT * FROM sensors WHERE sensor_id = ?", (sensor_id,))
        row = await cursor.fetchone()
        if not row or sensor_id not in settings.SENSOR_IDS:
            raise HTTPException(status_code=404, detail=f"Sensor {sensor_id} not found")
        return dict(row)

    def _sensor_buffers(sensor: dict, mode: str) -> List[float]:
        """The sensor's own buffers for a mode; defaults if none are stored or they are invalid."""
        raw = sensor.get(_BUFFER_COLUMNS[mode])
        if raw:
            try:
                return validate_buffers(mode, json.loads(raw))
            except (CalibrationError, TypeError, ValueError):
                logger.warning("Stored %s buffers of %s are invalid; using defaults",
                               mode, sensor["sensor_id"])
        return list(DEFAULT_BUFFERS[mode])

    async def _audit(db, user, action: str, entity_id: str, new_value: str,
                     old_value: Optional[str] = None) -> None:
        await AuditService.log_action(
            db=db, user_id=user["id"], action=action, entity_type="calibration",
            entity_id=entity_id, old_value=old_value, new_value=new_value, status="success")

    @router.post("/buffers", dependencies=[Depends(require_change_reason)])
    async def update_calibration_buffers(
            req: UpdateBuffersRequest,
            sensor_id: str = Query(..., description="Sensor ID to update buffers for"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_calibrate),
    ):
        """Store the buffer set a sensor is calibrated against (0 < pH < 14, ascending)."""
        _check_mode(req.mode)
        sensor = await _sensor_or_404(db, sensor_id)
        if service.active_sensor_id() == sensor_id:
            raise HTTPException(status_code=409,
                                detail="Buffers cannot be changed while this sensor is being calibrated")
        try:
            buffers = validate_buffers(req.mode, req.buffers)
        except CalibrationError as e:
            raise HTTPException(status_code=400, detail=str(e))

        old = _sensor_buffers(sensor, req.mode)
        # The column name comes from the fixed mapping above, never from the request.
        await db.execute(f"UPDATE sensors SET {_BUFFER_COLUMNS[req.mode]} = ? WHERE sensor_id = ?",
                         (json.dumps(buffers), sensor_id))
        # The change and its audit record are committed together.
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="calibration_buffers_update",
            entity_type="calibration", entity_id=sensor_id, sensor_id=sensor_id,
            old_value=f"{req.mode}: {old}", new_value=f"{req.mode}: {buffers}",
            changes={f"buffers_{req.mode}": (old, buffers)}, unit="pH", status="success")
        return {"message": "Buffers saved", "saved_values": buffers, "mode": req.mode,
                "sensor_id": sensor_id}

    @router.post("/start")
    async def start_calibration(
            req: StartCalibrationRequest,
            sensor_id: str = Query(..., description="Sensor ID to calibrate (e.g., PH-001)"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_calibrate),
    ):
        """Begin calibrating a sensor with its own stored buffers. 409 if another sensor
        is already being calibrated."""
        _check_mode(req.mode)
        sensor = await _sensor_or_404(db, sensor_id)
        buffers = _sensor_buffers(sensor, req.mode)
        gate = (await compliance.sensor_statuses(db, [sensor_id], user_id=current_user["id"]))[sensor_id]
        if not gate["calibration_allowed"]:
            await AuditService.log_action(
                db=db, user_id=current_user["id"], action="calibration_blocked",
                entity_type="calibration", entity_id=sensor_id, sensor_id=sensor_id,
                status="failed", error_message=gate["probe_block_reason"], best_effort=True)
            raise HTTPException(status_code=409, detail=gate["probe_block_reason"])
        try:
            result = await service.start(sensor_id, req.mode, buffers, current_user["id"])
        except CalibrationStateError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e))
        await _audit(db, current_user, "calibration_start", sensor_id,
                     new_value=f"Started {req.mode} for sensor {sensor_id} with buffers {buffers}")
        return result

    @router.post("/capture")
    async def capture_buffer(
            req: CaptureBufferRequest,
            sensor_id: str = Query(..., description="Sensor ID being calibrated"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_calibrate),
    ):
        """Capture the current voltage for one buffer step. 409 if the reading is not stable."""
        try:
            result = await service.capture(sensor_id, req.buffer_index)
        except CalibrationStateError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e))
        await _audit(db, current_user, "calibration_capture", sensor_id,
                     new_value=f"Captured buffer {req.buffer_index + 1} (pH {result['buffer_ph']}): "
                               f"{result['captured_voltage']:.2f} mV")
        return result

    @router.post("/finalize")
    async def finalize_calibration(
            sensor_id: str = Query(..., description="Sensor ID being calibrated"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_calibrate),
    ):
        """Compute and store the calibration. On any error (400/409) nothing is stored and
        the calibration stays in progress so points can be recaptured or it can be cancelled."""
        sensor = await _sensor_or_404(db, sensor_id)
        try:
            computed = await service.compute(sensor_id)
        except CalibrationStateError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e))
        except CalibrationError as e:
            raise HTTPException(status_code=400, detail=str(e))

        result = computed["result"]
        profile = await compliance.load_profile(db)
        probe = await probes.in_service_probe(db, sensor_id)
        verdict = compliance.evaluate(
            profile, slope_pct=result.slope_pct, slope_mv_per_ph=result.slope_mv_per_ph,
            ph7_voltage_mv=result.ph7_voltage_mv, offset_mv=result.offset_mv,
            points=computed["points"])
        points = [{**point, **deviation}
                  for point, deviation in zip(computed["points"], verdict.point_deviations)]
        now = datetime.now(timezone.utc)
        interval = int(probe.get("calibration_interval_days") or 0) if probe else 0
        next_due_at = compliance.next_due(datetime.now(), profile, interval) if verdict.passed else None
        calibration_id = new_calibration_id()
        try:
            row_id = await CalibrationHistoryStore.insert_calibration(
                db, calibration_id=calibration_id,
                device_id=sensor.get("device_id") or sensor_id, mode=computed["mode"],
                temperature=computed["temperature"], slope_average=result.slope_pct,
                slope_total=result.slope_pct,
                status=STATUS_COMPLETED if verdict.passed else STATUS_FAILED,
                user_id=current_user["id"], sensor_id=sensor_id,
                coefficients_json=result.calibration.to_json(), points=points,
                extra={
                    "result": verdict.result,
                    "failure_reasons": json.dumps(verdict.failure_reasons),
                    "slope_mv_per_ph": result.slope_mv_per_ph, "offset_mv": result.offset_mv,
                    "ph7_voltage_mv": result.ph7_voltage_mv,
                    "max_deviation_ph": verdict.max_deviation_ph,
                    "acceptance_profile": verdict.profile_json(), "next_due_at": next_due_at,
                    "timestamp_utc": format_utc(now),
                    "operator_username": current_user.get("username"),
                    "operator_name": current_user.get("full_name"),
                    "probe_id": probe["probe_id"] if probe else None,
                })
            if verdict.passed:
                await db.execute("UPDATE sensors SET last_calibration_id = ? WHERE sensor_id = ?",
                                 (row_id, sensor_id))
            # The record and its audit entry are committed together.
            await AuditService.log_action(
                db=db, user_id=current_user["id"],
                action="calibration_finalize" if verdict.passed else "calibration_failed",
                entity_type="calibration", entity_id=calibration_id, sensor_id=sensor_id,
                new_value=(f"probe_id={probe['probe_id'] if probe else ''}; "
                           f"mode={computed['mode']}; slope_pct={result.slope_pct:.2f}; "
                           f"offset_mv={'' if result.offset_mv is None else f'{result.offset_mv:.2f}'}; "
                           f"max_deviation_ph={verdict.max_deviation_ph}; result={verdict.result}; "
                           f"next_due_at={next_due_at or ''}"),
                error_message=" ".join(verdict.failure_reasons) or None,
                status="success" if verdict.passed else "failed")
        except Exception as e:
            await db.rollback()
            logger.error("Could not store calibration for %s: %s", sensor_id, e, exc_info=True)
            raise HTTPException(status_code=500,
                                detail="The calibration could not be saved. Nothing was changed; try again.")

        # The database has it: now close the in-progress state and tell the sensor loop.
        # A failed calibration is recorded but never applied.
        if verdict.passed:
            await service.commit(sensor_id, result)
        else:
            await service.cancel()
        background.invalidate_caches()

        coefficients = result.calibration.to_flat()
        return {
            "success": True,
            "accepted": verdict.passed,
            "result": verdict.result,
            "failure_reasons": verdict.failure_reasons,
            "max_deviation_ph": verdict.max_deviation_ph,
            "offset_evaluated": verdict.offset_evaluated,
            "acceptance": profile.as_dict(),
            "next_due_at": next_due_at,
            "sensor_id": sensor_id,
            "calibration_id": calibration_id,
            "id": row_id,
            "mode": computed["mode"],
            "phCalCoeff": coefficients,
            "coefficients": coefficients,
            "slopes": result.segment_slopes_ph_per_mv,
            "slope_avg": result.slope_pct,
            "slope_average": result.slope_pct,
            "slope_total": result.slope_pct,
            "slope_mv_per_ph": result.slope_mv_per_ph,
            "slope_status": result.status,
            "slope_bands": SLOPE_BANDS,
            "ph7_voltage_mv": result.ph7_voltage_mv,
            "offset_mv": result.offset_mv,
            "temperature": computed["temperature"],
            "points": points,
            "message": (f"Calibration completed for {sensor_id}. Slope: {result.slope_pct:.1f}% "
                        f"({result.status})") if verdict.passed else (
                f"Calibration FAILED acceptance and was not applied to {sensor_id}. "
                + " ".join(verdict.failure_reasons)),
        }

    async def _cancel(sensor_id: Optional[str], db, current_user: dict) -> dict:
        active = service.active_sensor_id()
        if active is None:
            return {"success": True, "message": "No calibration was in progress", "sensor_id": None}
        if sensor_id and sensor_id != active:
            raise HTTPException(status_code=409,
                                detail=f"Sensor {sensor_id} is not being calibrated (active: {active})")
        started_by = service.started_by()
        if started_by not in (None, current_user["id"]) and not await user_has_permission(
                db, current_user, "configure_device"):
            raise HTTPException(status_code=403,
                                detail="This calibration was started by another user")
        await service.cancel()
        await _audit(db, current_user, "calibration_cancel", active,
                     new_value=f"Cancelled calibration of {active}")
        return {"success": True, "message": "Calibration cancelled", "sensor_id": active}

    @router.post("/cancel")
    async def cancel_calibration(
            sensor_id: Optional[str] = Query(None, description="Sensor being calibrated"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_calibrate),
    ):
        """Abandon the calibration in progress. Only the user who started it (or someone
        with `configure_device`) may cancel it."""
        return await _cancel(sensor_id, db, current_user)

    @router.post("/reset")
    async def reset_calibration(
            sensor_id: Optional[str] = Query(None, description="Sensor being calibrated"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_calibrate),
    ):
        """Same as /cancel (kept for existing clients)."""
        return await _cancel(sensor_id, db, current_user)

    @router.get("/status")
    async def get_calibration_status(
            sensor_id: Optional[str] = Query(None, description="Sensor ID to get buffer values for"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """Calibration-in-progress state plus the buffer sets of the given sensor."""
        state = service.store.get_all()
        if sensor_id:
            sensor = await _sensor_or_404(db, sensor_id)
            buf_3, buf_5 = _sensor_buffers(sensor, "3_point"), _sensor_buffers(sensor, "5_point")
        else:
            buf_3, buf_5 = list(DEFAULT_BUFFERS["3_point"]), list(DEFAULT_BUFFERS["5_point"])
        active = service.active_sensor_id()
        voltages = state.get("phCalValue") or []
        return {
            "calibration_active": active is not None,
            "active_sensor_id": active,
            "started_by": service.started_by() if active else None,
            "cal_mode": state.get("cal_mode", 5),
            "current_buffer_index": state.get("current_buffer_index", 0) if active else 0,
            "active_buffers": state.get("bufferValue", []) if active else [],
            "captured_voltages": voltages if active else [],
            "buffer_values_3pt": buf_3,
            "buffer_values_5pt": buf_5,
            "slope_bands": SLOPE_BANDS,
        }

    @router.get("/acceptance")
    async def get_acceptance_profile(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """The limits a calibration must meet and how often sensors are recalibrated."""
        return {
            "settings": (await compliance.load_profile(db)).as_dict(),
            "limits": {key: {"default": default, "min": low, "max": high}
                       for key, (default, low, high) in compliance.ACCEPTANCE_LIMITS.items()},
        }

    @router.put("/acceptance")
    async def update_acceptance_profile(
            payload: AcceptanceProfileRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_configure),
    ):
        """Change the acceptance limits. Needs a reason; applies to future calibrations only."""
        try:
            reason = validate_reason(payload.reason)
            changed = await compliance.update_profile(db, payload.settings, current_user["id"])
        except (ReasonError, compliance.AcceptanceError) as exc:
            await db.rollback()
            raise HTTPException(status_code=400, detail=str(exc))
        if changed:
            await AuditService.log_action(
                db=db, user_id=current_user["id"], action="calibration_acceptance_updated",
                entity_type="settings", entity_id="calibration_acceptance",
                old_value="; ".join(f"{k}={old}" for k, (old, _) in changed.items()),
                new_value="; ".join(f"{k}={new}" for k, (_, new) in changed.items()),
                changes=changed, reason=reason, require_reason=True, status="success")
            background.invalidate_caches()
        return {"message": "Calibration acceptance updated" if changed else "No changes made",
                "settings": (await compliance.load_profile(db)).as_dict()}

    @router.get("/due-status")
    async def get_due_status(
            sensor_id: Optional[str] = Query(None, description="One sensor; all sensors if omitted"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """Whether each sensor is calibrated, due soon, overdue or failed, and whether it
        may be used to record measurements."""
        if sensor_id is not None:
            await _sensor_or_404(db, sensor_id)
        sensor_ids = [sensor_id] if sensor_id else list(settings.SENSOR_IDS)
        statuses = await compliance.sensor_statuses(db, sensor_ids)
        return {"sensors": [{"sensor_id": sid, **statuses[sid]} for sid in sensor_ids]}

    @router.post("/print")
    async def print_calibration(
            request: PrintCalibrationRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_print),
    ):
        """Print a stored calibration. The printout uses the database record, not the
        numbers in the request. `printed` is true only if the report really printed."""
        calibration = None
        if request.calibration_id:
            if request.calibration_id.isdigit():
                calibration = await CalibrationHistoryStore.get_calibration(
                    db, row_id=int(request.calibration_id))
            else:
                calibration = await CalibrationHistoryStore.get_calibration(
                    db, calibration_id=request.calibration_id)
        elif request.device_id and request.timestamp:
            calibration = await CalibrationHistoryStore.find_calibration(
                db, request.device_id, request.timestamp)
        if calibration is None:
            raise HTTPException(
                status_code=404,
                detail="Calibration record not found. Send its calibration_id "
                       "(or the device_id and timestamp exactly as listed in the history).")

        printer = get_printer()
        printed = await run_print(
            printer.print_calibration_report,
            device_id=calibration.get("device_id") or "",
            sensor_id=calibration.get("sensor_id"),
            mode=calibration.get("mode") or "",
            timestamp=calibration.get("timestamp") or "",
            temperature=calibration.get("temperature"),
            slope_average=calibration.get("slope_average"),
            status=slope_status(calibration.get("slope_average")),
            points=calibration.get("points", []))
        await _audit(db, current_user, "calibration_print", str(calibration.get("calibration_id")),
                     new_value=f"Printed: {printed}")
        if not printed:
            return {"printed": False, "message": "Printer not available or the print failed"}
        return {"printed": True, "message": f"Calibration printed on {printer.port}",
                "port": printer.port, "connection_type": "USB" if printer.is_usb else "UART"}

    return router
