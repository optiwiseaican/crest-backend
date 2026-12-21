import logging
import time
from datetime import datetime
from typing import Any, Dict, Optional

import aiosqlite
from fastapi import APIRouter, Depends

from ...config import settings
from ...deps import get_current_user
from ...infrastructure.database import db_instance, get_db
from ...infrastructure.json_store import JsonStore

logger = logging.getLogger(__name__)

# connection_status values that mean "this sensor is plugged in and readable".
ONLINE_STATUSES = ("connected", "online")

_OFFLINE_SENSOR = {
    "pH": "0.00",
    "voltage_mv": 0.0,
    "temp": "0.0",
    "status": "OFFLINE",
    "connection_status": "offline",
    "data_source": "not_initialized",
    "is_calibrated": False,
    "calibration_active": False,
}


def format_last_calibration(timestamp_value) -> str:
    """'Never', 'Just now', '5m ago', '3h ago' or '2d ago' for an ISO string or Unix time."""
    if not timestamp_value:
        return "Never"
    try:
        if isinstance(timestamp_value, str):
            cal_dt = datetime.fromisoformat(timestamp_value.replace("Z", ""))
        elif isinstance(timestamp_value, (int, float)):
            cal_dt = datetime.fromtimestamp(timestamp_value)
        else:
            return "Unknown"
    except (ValueError, OSError, OverflowError):
        return "Unknown"

    diff = datetime.now() - cal_dt
    if diff.days > 0:
        return f"{diff.days}d ago"
    if diff.seconds >= 3600:
        return f"{diff.seconds // 3600}h ago"
    if diff.seconds >= 60:
        return f"{diff.seconds // 60}m ago"
    return "Just now"


def known_sensors(sensors_data: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Runtime data for exactly the configured sensors, with offline placeholders for missing ones."""
    return {
        sensor_id: sensors_data.get(sensor_id) or {"sensor_id": sensor_id, **_OFFLINE_SENSOR}
        for sensor_id in settings.SENSOR_IDS
    }


def count_online(sensors_data: Dict[str, Dict[str, Any]]) -> int:
    return sum(1 for s in sensors_data.values() if s.get("connection_status") in ONLINE_STATUSES)


class DashboardCounts:
    """logs_today / active_alerts / total_sensors, queried at most once a second for everyone."""

    def __init__(self, max_age_sec: float = 1.0):
        self._max_age = max_age_sec
        self._value = {"logs_today": 0, "active_alerts": 0, "total_sensors": len(settings.SENSOR_IDS)}
        self._fetched_at = 0.0

    async def get(self, db: Optional[aiosqlite.Connection] = None) -> Dict[str, int]:
        if time.monotonic() - self._fetched_at < self._max_age:
            return self._value

        self._fetched_at = time.monotonic()  # set first: concurrent callers reuse the old value
        own = db is None
        if own:
            db = await db_instance.get_connection()
        try:
            today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
            row = await (await db.execute("""
                SELECT (SELECT COUNT(*) FROM all_logs WHERE date_time >= ?),
                       (SELECT COUNT(*) FROM alerts WHERE is_active = TRUE AND acknowledged = FALSE),
                       (SELECT COUNT(*) FROM sensors WHERE is_active = TRUE)
            """, (today_start,))).fetchone()
            self._value = {"logs_today": row[0], "active_alerts": row[1], "total_sensors": row[2]}
        except Exception:
            logger.exception("Could not refresh dashboard counts")
        finally:
            if own:
                await db_instance.return_connection(db)
        return self._value


dashboard_counts = DashboardCounts()


def legacy_fields(data: Dict[str, Any]) -> Dict[str, Any]:
    """Top-level single-sensor fields that older parts of the UI still read."""
    return {
        "device": data.get("device", "EPT2006"),
        "bat": data.get("bat", "3.90"),
        "status": data.get("status", "RUN"),
        "pH": data.get("pH", "0.00"),
        "temp": data.get("temp", "0.0"),
        "voltage_mv": data.get("voltage_mv", 0.0),
        "calibration_active": data.get("calibration_active", False),
        "calibration_step": data.get("calibration_step"),
        "expected_buffer_ph": data.get("expected_buffer_ph"),
        "cal_mode": data.get("cal_mode", 5),
        "current_buffer_index": data.get("current_buffer_index", 0),
        "bufferValue": data.get("bufferValue", []),
        "phCalValue": data.get("phCalValue", []),
        "phCalCoeff": data.get("phCalCoeff", []),
        "buf_slope": data.get("buf_slope", []),
        "slope_total": data.get("slope_total", 0.0),
        "data_source": data.get("data_source", "unknown"),
        "is_calibrated": data.get("calibration_completed", False),
        "last_calibration_timestamp": data.get("last_calibration_timestamp"),
        "sensors_connected": data.get("sensors_connected", {"ph": False, "ec": False, "do": False}),
        "adc": data.get("adc", {}),
    }


async def build_live_payload(store: JsonStore, db: Optional[aiosqlite.Connection] = None) -> Dict[str, Any]:
    """The snapshot served by GET /api/status and pushed over /ws."""
    data = store.get_all()
    sensors = known_sensors(await store.get_all_sensors())
    counts = await dashboard_counts.get(db)
    return {
        "sensors": sensors,
        "total_sensors": counts["total_sensors"],
        "active_sensors": count_online(sensors),
        "logs_today": counts["logs_today"],
        "active_alerts": counts["active_alerts"],
        "last_calibration": format_last_calibration(data.get("last_calibration_timestamp")),
        "ts": data.get("ts") or time.time(),
        **legacy_fields(data),
    }


def get_router(store: JsonStore) -> APIRouter:
    router = APIRouter()

    @router.get("/health")
    async def health():
        """Liveness probe. Public, and deliberately says nothing about the instrument."""
        return {"ok": True, "ts": time.time()}

    @router.get("/api/status")
    async def api_status(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """System status including live data for every configured sensor."""
        return await build_live_payload(store, db)

    @router.get("/status")
    async def get_status(current_user: dict = Depends(get_current_user)):
        """Small status summary (legacy)."""
        data = store.get_all()
        sensors = known_sensors(await store.get_all_sensors())
        return {
            "device_id": data.get("device", "EPT2006"),
            "status": data.get("status", "RUN"),
            "pH": data.get("pH", "0.00"),
            "temperature": data.get("temp", "0.0"),
            "battery": data.get("bat", "0.0"),
            "calibration_active": data.get("calibration_active", False),
            "active_sensors": count_online(sensors),
            "sensors_connected": data.get("sensors_connected", {"ph": False, "ec": False, "do": False}),
        }

    @router.get("/api/sensors/status")
    async def get_sensors_status(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """Registry details plus live data for every configured sensor."""
        runtime = await store.get_all_sensors()
        placeholders = ",".join("?" * len(settings.SENSOR_IDS))
        cursor = await db.execute(f"""
            SELECT sensor_id, friendly_name, hardware_port, connection_status, last_seen_at
            FROM sensors
            WHERE is_active = TRUE AND sensor_id IN ({placeholders})
            ORDER BY sensor_id
        """, settings.SENSOR_IDS)

        result = []
        for row in await cursor.fetchall():
            live = runtime.get(row["sensor_id"], {})
            result.append({
                "sensor_id": row["sensor_id"],
                "friendly_name": row["friendly_name"],
                "hardware_port": row["hardware_port"],
                "connection_status": live.get("connection_status", row["connection_status"]),
                "last_seen_at": row["last_seen_at"],
                "pH": live.get("pH", "N/A"),
                "temp": live.get("temp", "N/A"),
                "voltage_mv": live.get("voltage_mv", 0.0),
                "status": live.get("status", "UNKNOWN"),
                "is_calibrated": live.get("is_calibrated", False),
                "calibration_active": live.get("calibration_active", False),
                "data_source": live.get("data_source", "unknown"),
            })
        return {"sensors": result, "count": len(result)}

    return router
