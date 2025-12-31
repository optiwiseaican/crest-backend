from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Depends
from ...infrastructure.json_store import JsonStore
from ...infrastructure.database import get_db
import aiosqlite
import asyncio
import logging
import json
from typing import Any, Dict
from datetime import datetime

logger = logging.getLogger(__name__)


def make_json_safe(obj: Any) -> Any:
    """Convert any object to JSON-safe format"""
    if obj is None:
        return None
    elif isinstance(obj, (str, int, float, bool)):
        return obj
    elif isinstance(obj, dict):
        return {k: make_json_safe(v) for k, v in obj.items()}
    elif isinstance(obj, (list, tuple)):
        return [make_json_safe(item) for item in obj]
    else:
        return str(obj)


def format_last_calibration(timestamp_value) -> str:
    """Format last calibration timestamp to human readable format"""
    if not timestamp_value:
        return "Never"

    try:
        if isinstance(timestamp_value, str):
            cal_dt = datetime.fromisoformat(timestamp_value.replace('Z', ''))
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
        logger.error(f"Error formatting calibration timestamp: {e}")
        return "Unknown"


def get_router(store: JsonStore) -> APIRouter:
    router = APIRouter()

    @router.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket, db: aiosqlite.Connection = Depends(get_db)):
        await websocket.accept()

        try:
            while True:
                data = store.get_all()

                # Get multi-sensor data
                sensors_data = await store.get_all_sensors()

                # Count active sensors (connected)
                active_sensors = sum(
                    1 for sensor in sensors_data.values()
                    if sensor.get("connection_status") == "connected"
                )

                # Get logs today count
                today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
                cursor = await db.execute(
                    "SELECT COUNT(*) FROM all_logs WHERE date_time >= ?",
                    (today_start,)
                )
                logs_today = (await cursor.fetchone())[0]

                # Get active alerts count
                cursor = await db.execute(
                    "SELECT COUNT(*) FROM alerts WHERE is_active = TRUE AND acknowledged = FALSE"
                )
                active_alerts = (await cursor.fetchone())[0]

                # ✅ MULTI-SENSOR FORMAT: Send sensors object with all sensor data
                await websocket.send_json({
                    # Multi-sensor data (NEW)
                    "sensors": make_json_safe(sensors_data),

                    # Global stats
                    "active_sensors": active_sensors,
                    "logs_today": logs_today,
                    "active_alerts": active_alerts,

                    # Device info
                    "device": data.get("device", "EPT2006"),
                    "bat": data.get("bat", "3.90"),

                    # Timestamp
                    "ts": data.get("ts", 0),

                    # Legacy fields for backward compatibility (from first sensor or defaults)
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
                    "data_source": data.get("data_source", "dummy"),
                    "is_calibrated": data.get("calibration_completed", False),
                    "last_calibration_timestamp": data.get("last_calibration_timestamp"),
                    "sensors_connected": data.get("sensors_connected", {"ph": False, "ec": False, "do": False}),
                    "adc": data.get("adc", {}),
                })

                await asyncio.sleep(0.2)

        except WebSocketDisconnect:
            logger.info("WebSocket client disconnected")
        except Exception as e:
            logger.error(f"WebSocket error: {e}", exc_info=True)

    return router