"""Measurement log endpoints (/api/logs).

The pH and temperature of a log are taken from the instrument's own live reading of
the requested sensor at the moment of the request; values sent by a client are ignored.

Permissions: creating needs `create_manual_logs`; reading needs `view_historical_data`;
exporting needs `export_data`; clearing the temporary table removes only your own rows
unless you hold `delete_logs`.
"""
import hashlib
import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional, Tuple

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from ...config import settings
from ...deps import require_permission, user_has_permission
from ...hardware.thermal_printer import get_printer, run_print
from ...infrastructure.database import get_db
from ...infrastructure.json_store import get_store
from ...services import calibration_compliance as compliance
from ...services import file_service as files
from ...services.audit_policies import format_utc
from ...services.audit_service import AuditService
from ...utils.csv_export import build_csv

logger = logging.getLogger(__name__)

_COLUMNS = ("id, user_id, user_name, date_time, ph, temperature, field1, field2, field3, "
            "custom_field_1, custom_field_2, mode, sensor_id, temp_is_fallback, record_id, "
            "timestamp_utc, voltage_mv, calibration_id, probe_id, user_role, record_hash")
# What a measurement record's hash covers, in this order.
_HASHED = ("record_id", "user_id", "user_name", "user_role", "date_time", "timestamp_utc", "ph",
           "temperature", "temp_is_fallback", "voltage_mv", "sensor_id", "probe_id", "calibration_id",
           "mode", "field1", "field2", "field3", "custom_field_1", "custom_field_2")


def measurement_hash(record: dict) -> str:
    parts = []
    for key in _HASHED:
        value = record.get(key)
        if isinstance(value, bool):
            value = int(value)
        text = "" if value is None else str(value)
        parts.append(f"{len(text)}:{text}")
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
_LOG_MODES = ("Manual", "Interval")
MAX_CSV_ROWS = 50000
MAX_PDF_ROWS = 2000


class CreateLogRequest(BaseModel):
    # Accepted for compatibility with older clients but never stored: the server
    # records its own reading.
    ph: Optional[float] = None
    temperature: Optional[float] = None
    field1: str = Field("", max_length=200)
    field2: str = Field("", max_length=200)
    field3: str = Field("", max_length=200)
    custom_field_1: str = Field("", max_length=200)
    custom_field_2: str = Field("", max_length=200)
    mode: str = Field("", max_length=20)


def _row_to_log(row) -> dict:
    return {
        "id": row[0], "user_id": row[1], "user_name": row[2], "date_time": row[3],
        "ph": row[4], "temperature": row[5], "field1": row[6], "field2": row[7],
        "field3": row[8], "custom_field_1": row[9], "custom_field_2": row[10],
        "mode": row[11], "sensor_id": row[12], "temp_is_fallback": bool(row[13]),
        "record_id": row[14], "timestamp_utc": row[15], "voltage_mv": row[16],
        "calibration_id": row[17], "probe_id": row[18], "user_role": row[19],
        "record_hash": row[20],
    }


def _check_sensor(sensor_id: Optional[str]) -> None:
    if sensor_id is not None and sensor_id not in settings.SENSOR_IDS:
        raise HTTPException(status_code=404, detail=f"Sensor {sensor_id} not found")


def _parse_day(value: str, name: str) -> date:
    try:
        return date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{name} must be a date like 2026-01-31")


async def _live_reading(sensor_id: str) -> Tuple[float, float, bool, Optional[float]]:
    """(pH, temperature, temperature_is_fallback, voltage_mv) for a sensor, or 409 if it has none."""
    reading = await get_store().get_sensor_data(sensor_id)
    status = reading.get("status")
    try:
        ph = float(reading.get("pH"))
        temperature = float(reading.get("temp"))
    except (TypeError, ValueError):
        ph = temperature = None
    if status != "RUN" or ph is None:
        reasons = {
            "CALIBRATING": "it is being calibrated",
            "NOT_CALIBRATED": "it is not calibrated",
            "OUT_OF_RANGE": "its reading is outside the measurable range",
            "OFFLINE": "it is offline",
        }
        raise HTTPException(
            status_code=409,
            detail=f"Sensor {sensor_id} has no valid pH reading: "
                   f"{reasons.get(status, 'no reading is available yet')}.")
    try:
        voltage = round(float(reading.get("voltage_mv")), 2)
    except (TypeError, ValueError):
        voltage = None
    return ph, temperature, bool(reading.get("temp_is_fallback", False)), voltage


def get_router(get_current_user_dependency=None) -> APIRouter:
    router = APIRouter(prefix="/api/logs", tags=["logs"])

    can_create = require_permission("create_manual_logs")
    can_view = require_permission("view_historical_data")
    can_export = require_permission("export_data")
    can_clear = require_permission("create_manual_logs", "delete_logs")

    async def _create(request: CreateLogRequest, sensor_id: str, db, user: dict, do_print: bool) -> dict:
        _check_sensor(sensor_id)
        # The sensor must be fit for use: probe in service, calibration accepted and in date.
        fitness = (await compliance.sensor_statuses(db, [sensor_id], user_id=user["id"]))[sensor_id]
        if fitness["block_reason"]:
            await AuditService.log_action(
                db=db, user_id=user["id"], action="measurement_blocked", entity_type="log",
                entity_id=sensor_id, sensor_id=sensor_id, status="failed",
                new_value=f"calibration_status={fitness['status']}; probe_status={fitness['probe_status'] or ''}",
                error_message=fitness["block_reason"], best_effort=True)
            raise HTTPException(status_code=409, detail=fitness["block_reason"])
        ph, temperature, temp_is_fallback, voltage = await _live_reading(sensor_id)
        mode = request.mode.strip().capitalize() or "Manual"
        if mode not in _LOG_MODES:
            raise HTTPException(status_code=400, detail=f"mode must be one of: {', '.join(_LOG_MODES)}")

        now = datetime.now()
        date_time = now.isoformat()
        user_name = user.get("full_name") or user.get("username") or "Unknown"
        record = {
            "user_id": user["id"], "user_name": user_name, "date_time": date_time,
            "ph": round(ph, 2), "temperature": round(temperature, 1),
            "field1": request.field1, "field2": request.field2, "field3": request.field3,
            "custom_field_1": request.custom_field_1, "custom_field_2": request.custom_field_2,
            "mode": mode, "sensor_id": sensor_id, "temp_is_fallback": temp_is_fallback,
            "record_id": f"MEAS-{now:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}",
            "timestamp_utc": format_utc(datetime.now(timezone.utc)), "voltage_mv": voltage,
            "calibration_id": fitness["calibration_id"], "probe_id": fitness["probe_id"],
            "user_role": user.get("role"),
        }
        record["record_hash"] = measurement_hash(record)
        values = tuple(record.values())
        insert = (f"INSERT INTO {{table}} ({', '.join(record)}) VALUES ({', '.join('?' * len(record))})")
        try:
            temp_id = (await db.execute(insert.format(table="temporary_logs"), values)).lastrowid
            permanent_id = (await db.execute(insert.format(table="all_logs"), values)).lastrowid
            # The record and its audit entry are committed together.
            await AuditService.log_action(
                db=db, user_id=user["id"], action="log_create", entity_type="log",
                entity_id=record["record_id"], sensor_id=sensor_id,
                new_value=(f"ph={ph:.2f}; temperature={temperature:.1f}; "
                           f"temperature_measured={not temp_is_fallback}; mode={mode}; "
                           f"calibration_id={record['calibration_id'] or ''}; "
                           f"probe_id={record['probe_id'] or ''}; row={permanent_id}"),
                status="success")
        except Exception:
            await db.rollback()
            raise

        printed = False
        if do_print:
            cursor = await db.execute("SELECT friendly_name FROM sensors WHERE sensor_id = ?", (sensor_id,))
            row = await cursor.fetchone()
            sensor_name = f"{row[0]} ({sensor_id})" if row and row[0] else f"pH Sensor {sensor_id}"
            printed = await run_print(
                get_printer().print_ph_log_receipt,
                timestamp=now, project_name=request.field1 or "Lab Measurement",
                log_id=permanent_id, sensor_name=sensor_name, ph_value=ph,
                temperature=temperature, user_name=user_name,
                temperature_is_fallback=temp_is_fallback)

        if do_print:
            await AuditService.log_action(
                db=db, user_id=user["id"], action="log_print", entity_type="log",
                entity_id=record["record_id"], sensor_id=sensor_id,
                new_value=f"printed={printed}", status="success" if printed else "failed",
                best_effort=True)

        if not do_print:
            message = "Log created successfully"
        elif printed:
            message = "Log created and printed successfully"
        else:
            message = "Log created, but the receipt could not be printed"
        return {
            "success": True,
            "message": message,
            "log": {"id": temp_id, **record, "permanent_id": permanent_id},
            "printed": printed,
        }

    @router.post("/create-and-print")
    async def create_log_and_print(
            request: CreateLogRequest,
            sensor_id: str = Query(..., description="Sensor ID (e.g., PH-001)"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_create),
    ):
        """Record the sensor's current reading and print a receipt. `printed` tells
        whether the receipt really came out."""
        return await _create(request, sensor_id, db, current_user, do_print=True)

    @router.post("")
    async def create_log(
            request: CreateLogRequest,
            sensor_id: str = Query(..., description="Sensor ID (e.g., PH-001)"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_create),
    ):
        """Record the sensor's current reading."""
        return await _create(request, sensor_id, db, current_user, do_print=False)

    async def _list(db, table: str, sensor_id: Optional[str], limit: int, offset: int) -> dict:
        _check_sensor(sensor_id)
        where, params = ("WHERE sensor_id = ?", [sensor_id]) if sensor_id else ("", [])
        total = (await (await db.execute(f"SELECT COUNT(*) FROM {table} {where}", params)).fetchone())[0]
        cursor = await db.execute(
            f"SELECT {_COLUMNS} FROM {table} {where} ORDER BY date_time DESC, id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset])
        logs = [_row_to_log(row) for row in await cursor.fetchall()]
        return {"logs": logs, "count": len(logs), "total": total}

    @router.get("/temporary")
    async def get_temporary_logs(
            limit: int = Query(100, ge=1, le=1000),
            offset: int = Query(0, ge=0),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        return await _list(db, "temporary_logs", sensor_id, limit, offset)

    @router.get("/all")
    async def get_all_logs(
            limit: int = Query(100, ge=1, le=1000),
            offset: int = Query(0, ge=0),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        return await _list(db, "all_logs", sensor_id, limit, offset)

    @router.get("/date-range")
    async def get_logs_by_date_range(
            start_date: str = Query(..., description="First day, YYYY-MM-DD"),
            end_date: str = Query(..., description="Last day (inclusive), YYYY-MM-DD"),
            limit: int = Query(10000, ge=1, le=10000),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        """Logs from start_date up to and including the whole of end_date."""
        _check_sensor(sensor_id)
        first = _parse_day(start_date, "start_date")
        last = _parse_day(end_date, "end_date")
        if last < first:
            raise HTTPException(status_code=400, detail="end_date is before start_date")
        # date_time is an ISO string ("2026-01-31T10:00:00"), so compare against plain
        # day prefixes: >= first day and < the day after the last one.
        where = "WHERE date_time >= ? AND date_time < ?"
        params: List = [first.isoformat(), (last + timedelta(days=1)).isoformat()]
        if sensor_id:
            where += " AND sensor_id = ?"
            params.append(sensor_id)
        cursor = await db.execute(
            f"SELECT {_COLUMNS} FROM all_logs {where} ORDER BY date_time DESC, id DESC LIMIT ?",
            [*params, limit])
        logs = [_row_to_log(row) for row in await cursor.fetchall()]
        return {"logs": logs, "count": len(logs)}

    @router.delete("/temporary")
    async def clear_temporary_logs(
            sensor_id: Optional[str] = Query(None, description="Only clear this sensor's logs"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_clear),
    ):
        """Clear the temporary (on-screen) table. The permanent copy in all_logs is kept.
        Without `delete_logs` only your own rows are removed."""
        _check_sensor(sensor_id)
        everyone = await user_has_permission(db, current_user, "delete_logs")
        clauses, params = [], []
        if not everyone:
            clauses.append("user_id = ?")
            params.append(current_user["id"])
        if sensor_id:
            clauses.append("sensor_id = ?")
            params.append(sensor_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cursor = await db.execute(f"DELETE FROM temporary_logs {where}", params)
        await db.commit()
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="logs_clear_temporary", entity_type="log",
            entity_id=sensor_id,
            new_value=f"Cleared {cursor.rowcount} temporary logs"
                      + ("" if everyone else " (own rows only)")
                      + (f" for sensor {sensor_id}" if sensor_id else ""),
            status="success")
        return {"success": True, "message": f"Cleared {cursor.rowcount} temporary logs",
                "count": cursor.rowcount, "scope": "all_users" if everyone else "own"}

    async def _export_rows(db, temporary: bool, sensor_id: Optional[str], limit: int) -> Tuple[str, list, int]:
        _check_sensor(sensor_id)
        table = "temporary_logs" if temporary else "all_logs"
        where, params = ("WHERE sensor_id = ?", [sensor_id]) if sensor_id else ("", [])
        total = (await (await db.execute(f"SELECT COUNT(*) FROM {table} {where}", params)).fetchone())[0]
        cursor = await db.execute(
            f"SELECT {_COLUMNS} FROM {table} {where} ORDER BY date_time DESC, id DESC LIMIT ?",
            [*params, limit])
        return table, [_row_to_log(row) for row in await cursor.fetchall()], total

    @router.get("/verify")
    async def verify_measurement_records(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_export),
    ):
        """Recompute the hash of every permanent measurement record and report any that
        no longer match what was stored when it was made."""
        cursor = await db.execute(
            f"SELECT {_COLUMNS} FROM all_logs WHERE record_id IS NOT NULL ORDER BY id")
        checked, failed = 0, []
        for row in await cursor.fetchall():
            record = _row_to_log(row)
            checked += 1
            if measurement_hash(record) != record["record_hash"]:
                failed.append(record["record_id"])
        legacy = (await (await db.execute(
            "SELECT COUNT(*) FROM all_logs WHERE record_id IS NULL")).fetchone())[0]
        await AuditService.log_action(
            db=db, user_id=current_user["id"],
            action="measurement_integrity_failed" if failed else "measurement_integrity_verified",
            entity_type="log", new_value=f"verified_records={checked}; failed={len(failed)}",
            error_message=("Changed records: " + ", ".join(failed[:20])) if failed else None,
            status="failed" if failed else "success", best_effort=True)
        return {"valid": not failed, "verified_records": checked, "failed_record_ids": failed[:100],
                "legacy_records_without_hash": legacy}

    @router.get("/export")
    async def export_logs_csv(
            temporary: bool = Query(False, description="Export temporary logs only"),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            limit: int = Query(MAX_CSV_ROWS, ge=1, le=MAX_CSV_ROWS),
            format: str = Query("json", pattern="^(json|csv)$",
                                description="'csv' returns a text/csv file, 'json' wraps it in JSON"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_export),
    ):
        table, logs, total = await _export_rows(db, temporary, sensor_id, limit)
        csv_content = build_csv(
            ["ID", "Date/Time", "User", "Sensor ID", "pH", "Temperature (°C)", "Field 1", "Field 2",
             "Field 3", "Custom Field 1", "Custom Field 2", "Mode", "Record ID", "Date/Time (UTC)",
             "Role", "Voltage (mV)", "Probe ID", "Calibration ID", "Temperature Measured", "Record Hash"],
            ([l["id"], l["date_time"], l["user_name"], l["sensor_id"], l["ph"], l["temperature"],
              l["field1"], l["field2"], l["field3"], l["custom_field_1"], l["custom_field_2"], l["mode"],
              l["record_id"], l["timestamp_utc"], l["user_role"], l["voltage_mv"], l["probe_id"],
              l["calibration_id"], "No" if l["temp_is_fallback"] else "Yes", l["record_hash"]]
             for l in logs))
        await files.register(
            db, content=csv_content.encode("utf-8"), base_name=f"logs_{sensor_id or 'all'}", extension="csv", category=files.MEASUREMENT_REPORT,
            report_type="measurement_log_csv", user=current_user, sensor_id=sensor_id, filters=f"table={table}")
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="logs_export", entity_type="log",
            new_value=f"Exported {len(logs)} of {total} logs as CSV from {table}"
                      + (f" for sensor {sensor_id}" if sensor_id else ""),
            status="success")
        if format == "csv":
            filename = f"logs_{sensor_id or 'all'}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
            return Response(
                content=csv_content, media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{filename}"',
                         "X-Total-Count": str(total), "X-Exported-Count": str(len(logs))})
        return {"success": True, "count": len(logs), "total": total,
                "truncated": len(logs) < total, "csv": csv_content}

    @router.get("/export-pdf")
    async def export_logs_pdf(
            temporary: bool = Query(False, description="Export temporary logs only"),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            limit: int = Query(1000, ge=1, le=MAX_PDF_ROWS),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_export),
    ):
        from ...utils.pdf_generator import PDFGenerator

        table, logs, total = await _export_rows(db, temporary, sensor_id, limit)
        pdf_bytes = PDFGenerator("Sensor Logs Report").generate_logs_pdf(logs, sensor_id=sensor_id)
        await files.register(
            db, content=pdf_bytes, base_name=f"logs_{sensor_id or 'all'}", extension="pdf", category=files.MEASUREMENT_REPORT,
            report_type="measurement_log_pdf", user=current_user, sensor_id=sensor_id, filters=f"table={table}")
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="logs_export_pdf", entity_type="log",
            new_value=f"Exported {len(logs)} of {total} logs as PDF from {table}"
                      + (f" for sensor {sensor_id}" if sensor_id else ""),
            status="success")
        filename = f"logs_{sensor_id or 'all'}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
        return Response(
            content=pdf_bytes, media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{filename}"',
                     "X-Total-Count": str(total), "X-Exported-Count": str(len(logs))})

    @router.get("/stats")
    async def get_log_stats(
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        _check_sensor(sensor_id)
        where, params = ("WHERE sensor_id = ?", [sensor_id]) if sensor_id else ("", [])

        async def count(table: str, extra: str = "", extra_params: tuple = ()) -> int:
            clause = where + ((" AND " if where else "WHERE ") + extra if extra else "")
            cursor = await db.execute(f"SELECT COUNT(*) FROM {table} {clause}", [*params, *extra_params])
            return (await cursor.fetchone())[0]

        today = date.today()
        return {
            "temporary_logs": await count("temporary_logs"),
            "all_logs": await count("all_logs"),
            "today_logs": await count("all_logs", "date_time >= ? AND date_time < ?",
                                      (today.isoformat(), (today + timedelta(days=1)).isoformat())),
            "sensor_id": sensor_id,
        }

    return router
