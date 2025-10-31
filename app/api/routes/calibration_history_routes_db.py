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
    mode: str = "5_point"  # Only 5_point supported
    temperature: float
    slope_average: float
    points: List[Dict]
    notes: Optional[str] = None


# Helper to get current user optionally (for endpoints that can work without auth)
async def get_current_user_optional(
        authorization: Optional[str] = Header(None),
        db: aiosqlite.Connection = Depends(get_db)
):
    """Get current user if token provided, otherwise return None"""
    if not authorization or not authorization.startswith("Bearer "):
        return None

    token = authorization.replace("Bearer ", "")
    try:
        user = await AuthService.get_current_user(db, token)
        return user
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
        """Save calibration history (Operator/Admin/Super Admin) - Only 5-point"""
        if not AuthService.check_permission(current_user["role"], "operator"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to save calibrations"
            )

        # Validate mode
        if request.mode != "5_point":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only 5_point calibration mode is supported"
            )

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

            # Log calibration save
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="calibration_save",
                entity_type="calibration",
                entity_id=str(result.get("calibration_id", "")),
                new_value=f"Saved calibration for device {request.device_id}, slope: {request.slope_average}%",
                status="success"
            )

            return result

        except Exception as e:
            # Log error
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="calibration_save",
                entity_type="calibration",
                status="failed",
                error_message=str(e)
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to save calibration: {str(e)}"
            )

    @router.get("")
    async def get_all_calibrations(
            device_id: Optional[str] = None,
            limit: int = 50,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_optional)
    ):
        """Get all calibrations (authentication optional)"""
        # If authenticated, operators can only see their own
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
        """Get the most recent calibration (authentication optional)"""
        calibration = await CalibrationHistoryStore.get_last_calibration(
            db=db,
            device_id=device_id
        )

        if not calibration:
            return {"calibration": None}

        # If authenticated and operator, only show their own
        if current_user and current_user["role"] == "operator":
            if calibration.get("performed_by") != current_user["id"]:
                return {"calibration": None}

        return {"calibration": calibration}

    @router.delete("/{calibration_id}")
    async def delete_calibration(
            calibration_id: int,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Delete a calibration (Admin/Super Admin only)"""
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to delete calibrations"
            )

        try:
            # Get calibration for audit
            cursor = await db.execute(
                "SELECT calibration_id, device_id FROM calibrations WHERE id = ?",
                (calibration_id,)
            )
            cal = await cursor.fetchone()

            if not cal:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Calibration not found"
                )

            success = await CalibrationHistoryStore.delete_calibration(
                db=db,
                calibration_id=calibration_id,
                user_id=current_user["id"]
            )

            if success:
                # Log deletion
                await AuditService.log_action(
                    db=db,
                    user_id=current_user["id"],
                    action="calibration_delete",
                    entity_type="calibration",
                    entity_id=str(calibration_id),
                    old_value=f"Deleted calibration {cal['calibration_id']} for device {cal['device_id']}",
                    status="success"
                )

                return {"message": "Calibration deleted successfully"}
            else:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Calibration not found"
                )

        except HTTPException:
            raise
        except Exception as e:
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="calibration_delete",
                entity_type="calibration",
                entity_id=str(calibration_id),
                status="failed",
                error_message=str(e)
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to delete calibration: {str(e)}"
            )

    @router.delete("")
    async def clear_all_history(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Clear all calibration history (Super Admin only)"""
        if current_user["role"] != "super_admin":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only super admin can clear all history"
            )

        try:
            await CalibrationHistoryStore.clear_all_history(db)

            # Log action
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="calibration_clear_all",
                entity_type="calibration",
                new_value="Cleared all calibration history",
                status="success"
            )

            return {"message": "All calibration history cleared"}

        except Exception as e:
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="calibration_clear_all",
                entity_type="calibration",
                status="failed",
                error_message=str(e)
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to clear history: {str(e)}"
            )

    @router.get("/stats")
    async def get_calibration_stats(
            device_id: Optional[str] = None,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get calibration statistics (Admin/Super Admin only)"""
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to view statistics"
            )

        stats = await CalibrationHistoryStore.get_calibration_stats(
            db=db,
            device_id=device_id
        )

        return stats

    return router