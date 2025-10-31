from fastapi import APIRouter, Depends, HTTPException, status
from typing import Optional
from pydantic import BaseModel, Field
import aiosqlite

from ...services.calibration_service import CalibrationService
from ...services.audit_service import AuditService
from ...infrastructure.database import get_db


class StartCalibrationRequest(BaseModel):
    mode: str = Field(default="5_point", description="Calibration mode: only '5_point' is supported")


class CaptureBufferRequest(BaseModel):
    buffer_index: int = Field(..., description="Buffer step index (0-4)")
    buffer_ph: float = Field(..., description="Expected pH value of buffer")

    class Config:
        populate_by_name = True


def get_router(service: CalibrationService, get_current_user_dependency=None):
    router = APIRouter(prefix="/api/calibration", tags=["calibration"])

    @router.post("/start")
    async def start_calibration(
            req: StartCalibrationRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_dependency) if get_current_user_dependency else None
    ):
        """Start calibration process (5-point only)"""
        try:
            # Validate mode
            if req.mode != "5_point":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid mode. Only '5_point' is supported"
                )

            result = await service.start(mode_label=req.mode)

            # Log action if user is authenticated
            if current_user:
                await AuditService.log_action(
                    db=db,
                    user_id=current_user["id"],
                    action="calibration_start",
                    entity_type="calibration",
                    new_value=f"Started {req.mode} calibration",
                    status="success"
                )

            return result

        except HTTPException:
            raise
        except Exception as e:
            if current_user:
                await AuditService.log_action(
                    db=db,
                    user_id=current_user["id"],
                    action="calibration_start",
                    entity_type="calibration",
                    status="failed",
                    error_message=str(e)
                )

            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Failed to start calibration: {str(e)}"
            )

    @router.post("/capture")
    async def capture_buffer(
            req: CaptureBufferRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_dependency) if get_current_user_dependency else None
    ):
        """Capture a buffer point"""
        try:
            result = await service.capture(buffer_index=req.buffer_index, buffer_ph=req.buffer_ph)

            # Check for error in result
            if "error" in result:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=result["error"]
                )

            # Log action if user is authenticated
            if current_user:
                await AuditService.log_action(
                    db=db,
                    user_id=current_user["id"],
                    action="calibration_capture",
                    entity_type="calibration",
                    new_value=f"Captured buffer {req.buffer_index}, pH {req.buffer_ph}",
                    status="success"
                )

            return result

        except HTTPException:
            raise
        except Exception as e:
            if current_user:
                await AuditService.log_action(
                    db=db,
                    user_id=current_user["id"],
                    action="calibration_capture",
                    entity_type="calibration",
                    status="failed",
                    error_message=str(e)
                )

            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Failed to capture buffer: {str(e)}"
            )

    @router.post("/finalize")
    async def finalize_calibration(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_dependency) if get_current_user_dependency else None
    ):
        """Finalize calibration and compute coefficients"""
        try:
            result = await service.finalize()

            # Check for error in result
            if "error" in result:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=result["error"]
                )

            # Log action if user is authenticated
            if current_user:
                await AuditService.log_action(
                    db=db,
                    user_id=current_user["id"],
                    action="calibration_complete",
                    entity_type="calibration",
                    new_value=f"Completed calibration, slope: {result.get('slope_average')}%",
                    status="success"
                )

            return result

        except HTTPException:
            raise
        except Exception as e:
            if current_user:
                await AuditService.log_action(
                    db=db,
                    user_id=current_user["id"],
                    action="calibration_complete",
                    entity_type="calibration",
                    status="failed",
                    error_message=str(e)
                )

            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Failed to finalize calibration: {str(e)}"
            )

    @router.post("/reset")
    async def reset_calibration(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_dependency) if get_current_user_dependency else None
    ):
        """Reset/cancel calibration"""
        try:
            # Reset calibration state
            await service.store.set_many({
                "calibration_active": False,
                "current_buffer_index": 0,
            })

            # Log action if user is authenticated
            if current_user:
                await AuditService.log_action(
                    db=db,
                    user_id=current_user["id"],
                    action="calibration_reset",
                    entity_type="calibration",
                    new_value="Reset calibration",
                    status="success"
                )

            return {"success": True, "message": "Calibration reset"}

        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Failed to reset calibration: {str(e)}"
            )

    @router.get("/info")
    async def get_calibration_info():
        """
        Get detailed calibration information including:
        - Calibration status
        - Last calibration timestamp
        - Formula used for pH calculation
        - Slope and offset values
        - Human-readable calibration age
        """
        try:
            info = await service.get_calibration_info()
            return info
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to get calibration info: {str(e)}"
            )

    @router.post("/cancel")
    async def cancel_calibration(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_dependency) if get_current_user_dependency else None
    ):
        """
        Cancel ongoing calibration without affecting previous calibration data.
        """
        try:
            result = await service.cancel()

            # Log action if user is authenticated
            if current_user:
                await AuditService.log_action(
                    db=db,
                    user_id=current_user["id"],
                    action="calibration_cancel",
                    entity_type="calibration",
                    new_value="Cancelled ongoing calibration",
                    status="success"
                )

            return result

        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Failed to cancel calibration: {str(e)}"
            )

    @router.get("/status")
    async def get_calibration_status():
        """Get current calibration status"""
        try:
            state = service.store.get_all()
            return {
                "calibration_active": state.get("calibration_active", False),
                "cal_mode": 5,
                "current_buffer_index": state.get("current_buffer_index", 0),
                "use_dummy_data": state.get("use_dummy_data", True),
            }
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to get status: {str(e)}"
            )

    return router