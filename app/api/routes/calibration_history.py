from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import List, Optional
from datetime import datetime
from ...infrastructure.calibration_history_store import CalibrationHistoryStore


class CalibrationPointSchema(BaseModel):
    step: int
    buffer_ph: float
    buffer_name: str
    captured_voltage: float
    datetime: str


class SaveCalibrationRequest(BaseModel):
    device_id: str
    mode: str
    temperature: float
    slope_average: float
    points: List[CalibrationPointSchema]


class CalibrationHistoryResponse(BaseModel):
    id: str
    device_id: str
    mode: str
    timestamp: str
    temperature: float
    slope_average: float
    points: List[CalibrationPointSchema]


def get_router(history_store: CalibrationHistoryStore) -> APIRouter:
    router = APIRouter(prefix="/api/calibration/history")

    @router.post("")
    async def save_calibration(req: SaveCalibrationRequest):
        """Save a completed calibration to history"""
        calibration_data = {
            "id": f"cal_{int(datetime.now().timestamp() * 1000)}",
            "device_id": req.device_id,
            "mode": req.mode,
            "timestamp": datetime.now().isoformat(),
            "temperature": req.temperature,
            "slope_average": req.slope_average,
            "points": [point.model_dump() for point in req.points]
        }

        success = await history_store.save_calibration(calibration_data)
        if not success:
            raise HTTPException(status_code=500, detail="Failed to save calibration")

        return {"success": True, "calibration": calibration_data}

    @router.get("", response_model=List[CalibrationHistoryResponse])
    async def get_all_calibrations():
        """Get all calibration history"""
        calibrations = await history_store.get_all()
        return calibrations

    @router.get("/last")
    async def get_last_calibration():
        """Get the most recent calibration"""
        last_cal = await history_store.get_last()
        if not last_cal:
            return {"calibration": None}
        return {"calibration": last_cal}

    @router.delete("/{calibration_id}")
    async def delete_calibration(calibration_id: str):
        """Delete a specific calibration by ID"""
        success = await history_store.delete_by_id(calibration_id)
        if not success:
            raise HTTPException(status_code=404, detail="Calibration not found")
        return {"success": True, "message": "Calibration deleted"}

    @router.delete("")
    async def clear_all_history():
        """Clear all calibration history"""
        success = await history_store.clear_all()
        if not success:
            raise HTTPException(status_code=500, detail="Failed to clear history")
        return {"success": True, "message": "All history cleared"}

    return router