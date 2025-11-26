from fastapi import APIRouter, Depends, HTTPException, status, Header
from pydantic import BaseModel
from typing import List, Dict, Optional
import aiosqlite

from ...infrastructure.database import get_db
from ...infrastructure.calibration_history_store_db import CalibrationHistoryStore
from ...services.auth_service import AuthService
from ...services.audit_service import AuditService


class CalibrationSaveRequest(BaseModel):
    device_id: str
    mode: str
    temperature: float
    slope_average: float
    points: List[Dict]
    notes: Optional[str] = None


# Helper to get current user optionally
async def get_current_user_optional(
        authorization: Optional[str] = Header(None),
        db: aiosqlite.Connection = Depends(get_db)
):
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization.replace("Bearer ", "")
    try:
        return await AuthService.get_current_user(db, token)
    except:
        return None


def get_router(get_current_user_dependency) -> APIRouter:
    router = APIRouter(prefix="/api/calibration/history", tags=["calibration_history"])

    @router.post("")
    async def save_calibration(
            request: CalibrationSaveRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Save calibration history (Operator/Admin/Super Admin)"""
        if not AuthService.check_permission(current_user["role"], "operator"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

        try:
            result = await CalibrationHistoryStore.save_calibration(
                db=db,
                device_id=request.device_id,
                mode=request.mode,
                temperature=request.temperature,
                slope_average=request.slope_average,
                points=request.points,
                user_id=current_user["id"],
                notes=request.notes
            )

            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="calibration_save",
                entity_type="calibration",
                entity_id=str(result.get("calibration_id", "")),
                new_value=f"Saved {request.mode} calibration for device {request.device_id}, slope: {request.slope_average}%",
                status="success"
            )
            return result
        except Exception as e:
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="calibration_save",
                entity_type="calibration",
                status="failed",
                error_message=str(e)
            )
            raise HTTPException(status_code=500, detail=str(e))

    # ... [Keep get_all_calibrations, get_last_calibration, delete, clear, stats as is] ...
    # They are already generic enough based on previous analysis.

    @router.get("")
    async def get_all_calibrations(
            device_id: Optional[str] = None,
            limit: int = 50,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_optional)
    ):
        user_id_filter = None
        if current_user and current_user["role"] == "operator":
            user_id_filter = current_user["id"]

        calibrations = await CalibrationHistoryStore.get_all_calibrations(
            db=db,
            device_id=device_id,
            user_id=user_id_filter,
            limit=limit
        )
        return {"calibrations": calibrations}

    @router.get("/last")
    async def get_last_calibration(
            device_id: Optional[str] = None,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_optional)
    ):
        calibration = await CalibrationHistoryStore.get_last_calibration(db=db, device_id=device_id)
        if not calibration: return {"calibration": None}
        if current_user and current_user["role"] == "operator":
            if calibration.get("performed_by") != current_user["id"]: return {"calibration": None}
        return {"calibration": calibration}

    @router.delete("/{calibration_id}")
    async def delete_calibration(
            calibration_id: int,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

        try:
            success = await CalibrationHistoryStore.delete_calibration(db=db, calibration_id=calibration_id,
                                                                       user_id=current_user["id"])
            if success: return {"message": "Deleted"}
            raise HTTPException(status_code=404, detail="Not found")
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    return router