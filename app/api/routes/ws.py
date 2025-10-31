from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from ...infrastructure.json_store import JsonStore
import asyncio
import logging
import json
from typing import Any, Dict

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
        # Convert any other type to string
        return str(obj)


def get_router(store: JsonStore) -> APIRouter:
    router = APIRouter()

    @router.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        await websocket.accept()
        logger.info("WebSocket client connected")

        try:
            while True:
                # Send current data to client
                data = store.get_all()

                # Ensure data is JSON-serializable
                await websocket.send_json({
                    "device": data.get("device", "EPT2006"),
                    "status": data.get("status", "RUN"),
                    "pH": data.get("pH", "0.00"),
                    "temp": data.get("temp", "0.0"),
                    "bat": data.get("bat", "0.0"),
                    "adc": data.get("adc", {}),
                    "voltage_mv": data.get("voltage_mv", 0.0),
                    "slope_total": data.get("slope_total", 0.0),
                    "calibration_active": data.get("calibration_active", False),
                    "calibration_step": data.get("calibration_step"),
                    "expected_buffer_ph": data.get("expected_buffer_ph"),
                    "sensors_connected": data.get("sensors_connected", {
                        "ph": False, "ec": False, "do": False
                    }),
                    "data_source": data.get("data_source","dummy"),
                    "ts": data.get("ts", 0)
                })
                # logger.info(data.get("data_source","dummy"))
                await asyncio.sleep(0.2)  # Send updates every 200ms

        except WebSocketDisconnect:
            logger.info("WebSocket client disconnected")
        except Exception as e:
            logger.error(f"WebSocket error: {e}")

    return router
