"""Calibration history queries (tables `calibrations` and `calibration_points`)."""
import logging
import uuid
from datetime import datetime
from typing import Dict, List, Optional

import aiosqlite

from ..services.calibration_compliance import IN_USE_FILTER

logger = logging.getLogger(__name__)

# Rows the sensor loop converts pH with. Anything else ('imported') is a record only.
STATUS_COMPLETED = "completed"
STATUS_IMPORTED = "imported"
# Made on this instrument but outside the acceptance limits: kept, never used.
STATUS_FAILED = "failed"

_SELECT = """
    SELECT c.*, COALESCE(c.operator_username, u.username) AS performed_by_username,
           COALESCE(c.operator_name, u.full_name) AS performed_by_name,
           i.reason AS invalidation_reason, i.invalidated_at, i.invalidated_by_username
    FROM calibrations c
    LEFT JOIN users u ON c.performed_by = u.id
    LEFT JOIN calibration_invalidations i ON i.calibration_row_id = c.id
"""


_EXTRA_COLUMNS = frozenset({
    "result", "failure_reasons", "slope_mv_per_ph", "offset_mv", "ph7_voltage_mv",
    "max_deviation_ph", "acceptance_profile", "next_due_at", "timestamp_utc",
    "operator_username", "operator_name", "probe_id",
})


def new_calibration_id() -> str:
    """Unique, sortable id, e.g. CAL-20260131-101500-3f9a2c."""
    return f"CAL-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


class CalibrationHistoryStore:
    @staticmethod
    async def insert_calibration(
            db: aiosqlite.Connection, *, calibration_id: str, device_id: str, mode: str,
            temperature: Optional[float], slope_average: Optional[float],
            slope_total: Optional[float], status: str, user_id: Optional[int],
            sensor_id: Optional[str], coefficients_json: Optional[str], points: List[Dict],
            notes: Optional[str] = None, extra: Optional[Dict] = None) -> int:
        """Insert a calibration and its points. Does NOT commit: the caller owns the transaction.

        `extra` holds the acceptance columns (result, failure_reasons, slope_mv_per_ph,
        offset_mv, ph7_voltage_mv, max_deviation_ph, acceptance_profile, next_due_at,
        timestamp_utc, operator_username, operator_name). Records cannot be changed later.
        """
        extra = {k: v for k, v in (extra or {}).items() if k in _EXTRA_COLUMNS}
        columns = ["calibration_id", "device_id", "mode", "temperature", "slope_average",
                   "slope_total", "status", "performed_by", "sensor_id", "phCalCoeff", "notes",
                   *extra]
        values = [calibration_id, device_id, mode, temperature, slope_average, slope_total, status,
                  user_id, sensor_id, coefficients_json, notes, *extra.values()]
        cursor = await db.execute(
            f"INSERT INTO calibrations ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
            values)
        row_id = cursor.lastrowid
        await db.executemany("""
            INSERT INTO calibration_points (calibration_id, step, buffer_ph, buffer_name,
                                            captured_voltage, datetime, back_calculated_ph, deviation_ph)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, [(row_id, p["step"], p["buffer_ph"], p["buffer_name"], p["captured_voltage"], p["datetime"],
               p.get("back_calculated_ph"), p.get("deviation_ph"))
              for p in points])
        return row_id

    @staticmethod
    async def _attach_points(db: aiosqlite.Connection, calibrations: List[Dict]) -> List[Dict]:
        if not calibrations:
            return []
        ids = [c["id"] for c in calibrations]
        cursor = await db.execute(
            f"SELECT * FROM calibration_points WHERE calibration_id IN ({','.join('?' * len(ids))}) "
            "ORDER BY calibration_id, step", ids)
        by_calibration: Dict[int, List[Dict]] = {}
        for point in await cursor.fetchall():
            by_calibration.setdefault(point["calibration_id"], []).append(dict(point))
        for calibration in calibrations:
            calibration["points"] = by_calibration.get(calibration["id"], [])
        return calibrations

    @staticmethod
    async def get_all_calibrations(db: aiosqlite.Connection, device_id: Optional[str] = None,
                                   sensor_id: Optional[str] = None, user_id: Optional[int] = None,
                                   limit: int = 50) -> List[Dict]:
        query, params = _SELECT + " WHERE 1=1", []
        for column, value in (("c.device_id", device_id), ("c.sensor_id", sensor_id),
                              ("c.performed_by", user_id)):
            if value:
                query += f" AND {column} = ?"
                params.append(value)
        query += " ORDER BY c.timestamp DESC, c.id DESC LIMIT ?"
        params.append(limit)
        cursor = await db.execute(query, params)
        rows = [dict(row) for row in await cursor.fetchall()]
        return await CalibrationHistoryStore._attach_points(db, rows)

    @staticmethod
    async def get_last_calibration(db: aiosqlite.Connection, device_id: Optional[str] = None,
                                   sensor_id: Optional[str] = None) -> Optional[Dict]:
        rows = await CalibrationHistoryStore.get_all_calibrations(
            db, device_id=device_id, sensor_id=sensor_id, limit=1)
        return rows[0] if rows else None

    @staticmethod
    async def get_calibration(db: aiosqlite.Connection, row_id: Optional[int] = None,
                              calibration_id: Optional[str] = None) -> Optional[Dict]:
        if row_id is not None:
            cursor = await db.execute(_SELECT + " WHERE c.id = ?", (row_id,))
        elif calibration_id:
            cursor = await db.execute(_SELECT + " WHERE c.calibration_id = ?", (calibration_id,))
        else:
            return None
        row = await cursor.fetchone()
        if not row:
            return None
        return (await CalibrationHistoryStore._attach_points(db, [dict(row)]))[0]

    @staticmethod
    async def find_calibration(db: aiosqlite.Connection, device_id: str, timestamp: str) -> Optional[Dict]:
        """Look a calibration up by the device id and timestamp a client was shown."""
        cursor = await db.execute(
            _SELECT + " WHERE c.device_id = ? AND c.timestamp = ? ORDER BY c.id DESC LIMIT 1",
            (device_id, timestamp))
        row = await cursor.fetchone()
        if not row:
            return None
        return (await CalibrationHistoryStore._attach_points(db, [dict(row)]))[0]

    @staticmethod
    async def repoint_sensor(db: aiosqlite.Connection, sensor_id: str) -> Optional[int]:
        """Point the sensor at its newest accepted, not invalidated calibration (no commit)."""
        row = await (await db.execute("""
            SELECT c.id FROM calibrations c WHERE c.sensor_id = ? AND c.status = ?
              AND """ + IN_USE_FILTER + """
            ORDER BY c.id DESC LIMIT 1
        """, (sensor_id, STATUS_COMPLETED))).fetchone()
        replacement_id = row[0] if row else None
        await db.execute("UPDATE sensors SET last_calibration_id = ? WHERE sensor_id = ?",
                         (replacement_id, sensor_id))
        return replacement_id

    @staticmethod
    async def get_stats(db: aiosqlite.Connection, sensor_id: Optional[str] = None) -> Dict:
        where, params = ("WHERE sensor_id = ?", [sensor_id]) if sensor_id else ("", [])
        cursor = await db.execute(
            f"SELECT COUNT(*), AVG(slope_average) FROM calibrations {where}", params)
        total, avg_slope = await cursor.fetchone()
        cursor = await db.execute(
            f"SELECT mode, COUNT(*) FROM calibrations {where} GROUP BY mode", params)
        by_mode = {row[0]: row[1] for row in await cursor.fetchall()}
        return {"total_calibrations": total or 0, "by_mode": by_mode,
                "average_slope": round(avg_slope, 2) if avg_slope is not None else 0}
