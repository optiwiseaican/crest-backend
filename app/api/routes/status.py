from fastapi import APIRouter
from ...infrastructure.json_store import JsonStore
import time

def get_router(store: JsonStore) -> APIRouter:
    router = APIRouter()

    @router.get("/health")
    async def health():
        return {"ok": True, "ts": time.time(), "calibration_active": store.data.get("calibration_active", False)}

    @router.get("/api/status")
    async def api_status():
        return store.get_all()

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

    @router.get("/api/calibration/status")
    async def calibration_status():
        state = store.get_all()
        return {
            "active": state.get("calibration_active", False),
            "mode": "5_point",
            "current_buffer_index": state.get("current_buffer_index", 0),
            "buffers": state.get("bufferValue", []),
            "captured_voltages": state.get("phCalValue", []),
            "coefficients": state.get("phCalCoeff", []),
            "slopes": state.get("buf_slope", []),
            "slope_average": state.get("slope_total", 0.0),
        }

    return router