from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Depends
from ...infrastructure.json_store import JsonStore
from ...infrastructure.database import get_db
import aiosqlite
import asyncio
import logging
from datetime import datetime

logger = logging.getLogger(__name__)


def format_last_calibration(timestamp_value) -> str:
    """Format last calibration timestamp to human-readable format"""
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

                # Get sensors data (multi-sensor support)
                sensors = data.get("sensors", {})

                # Count active sensors
                active_sensors = sum(1 for s in sensors.values() if s.get("connection_status") == "connected")

                # Get logs today count
                today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
                cursor = await db.execute(
                    "SELECT COUNT(*) FROM all_logs WHERE date_time >= ?",
                    (today_start,)
                )
                logs_today = (await cursor.fetchone())[0]

                # Active alerts (placeholder)
                active_alerts = 0

                # Send multi-sensor data
                await websocket.send_json({
                    "sensors": sensors,
                    "active_sensors": active_sensors,
                    "logs_today": logs_today,
                    "active_alerts": active_alerts,
                    "ts": data.get("ts", 0),
                })

                await asyncio.sleep(0.2)

        except WebSocketDisconnect:
            logger.info("WebSocket client disconnected")
        except Exception as e:
            logger.error(f"WebSocket error: {e}")

    return router