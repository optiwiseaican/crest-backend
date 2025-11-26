from fastapi import APIRouter, Depends
from ...infrastructure.json_store import JsonStore
from ...infrastructure.database import get_db
import aiosqlite
import time
from datetime import datetime


def format_last_calibration(timestamp_value) -> str:
    """Format last calibration timestamp to human readable format"""
    if not timestamp_value:
        return "Never"

    try:
        # Try parsing as ISO format string first
        if isinstance(timestamp_value, str):
            cal_dt = datetime.fromisoformat(timestamp_value.replace('Z', ''))
        # Try parsing as Unix timestamp
        elif isinstance(timestamp_value, (int, float)):
            cal_dt = datetime.fromtimestamp(timestamp_value)
        else:
            return "Unknown"

        now = datetime.now()
        diff = now - cal_dt

        if diff.days > 0:
            return f"{diff.days}d ago"
        elif diff.seconds >= 3600:
            hours = diff.seconds // 3600
            return f"{hours}h ago"
        elif diff.seconds >= 60:
            minutes = diff.seconds // 60
            return f"{minutes}m ago"
        else:
            return "Just now"
    except Exception as e:
        return "Unknown"


def get_router(store: JsonStore) -> APIRouter:
    router = APIRouter()

    @router.get("/health")
    async def health():
        return {"ok": True, "ts": time.time(), "calibration_active": store.data.get("calibration_active", False)}

    @router.get("/api/status")
    async def api_status(db: aiosqlite.Connection = Depends(get_db)):
        data = store.get_all()

        # Count active sensors
        sensors_connected = data.get("sensors_connected", {"ph": False, "ec": False, "do": False})
        active_sensors = sum(1 for v in sensors_connected.values() if v)

        # Get logs today count
        today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        cursor = await db.execute(
            "SELECT COUNT(*) FROM all_logs WHERE date_time >= ?",
            (today_start,)
        )
        logs_today = (await cursor.fetchone())[0]

        # Get active alerts count
        active_alerts = 0

        # Get last calibration - using helper function
        last_cal_timestamp = data.get("last_calibration_timestamp")
        last_calibration_text = format_last_calibration(last_cal_timestamp)

        return {
            **data,
            "active_sensors": active_sensors,  # ✅ REMOVE str()
            "logs_today": logs_today,  # ✅ REMOVE str()
            "active_alerts": active_alerts,  # ✅ REMOVE str()
            "last_calibration": last_calibration_text
        }

    @router.get("/status")
    async def get_status():
        data = store.get_all()
        return {
            "device_id": data.get("device", "EPT2006"),
            "status": data.get("status", "RUN"),
            "pH": data.get("pH", "0.00"),
            "temperature": data.get("temp", "0.0"),
            "battery": data.get("bat", "0.0"),
            "calibration_active": data.get("calibration_active", False),
            "sensors_connected": data.get("sensors_connected", {
                "ph": False, "ec": False, "do": False
            })
        }

    # @router.get("/api/calibration/status")
    # async def calibration_status():
    #     state = store.get_all()
    #     return {
    #         "active": state.get("calibration_active", False),
    #         "mode": "5_point",
    #         "current_buffer_index": state.get("current_buffer_index", 0),
    #         "buffers": state.get("bufferValue", []),
    #         "captured_voltages": state.get("phCalValue", []),
    #         "coefficients": state.get("phCalCoeff", []),
    #         "slopes": state.get("buf_slope", []),
    #         "slope_average": state.get("slope_total", 0.0),
    #     }

    return router