from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
import aiosqlite

from ...infrastructure.database import get_db
from ...infrastructure.json_store import JsonStore
from ...services.auth_service import AuthService
from ...services.audit_service import AuditService


class SensorModeRequest(BaseModel):
    use_dummy_data: bool


def get_router(store: JsonStore, get_current_user_dependency) -> APIRouter:
    """
    Sensor mode control routes.
    Allows switching between dummy/simulated data and real sensor hardware.
    All endpoints require authentication.
    """
    router = APIRouter(prefix="/api/sensor", tags=["sensor"])

    @router.get("/mode")
    async def get_sensor_mode(
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """
        Get current sensor mode

        Returns:
        - use_dummy_data: bool - Whether dummy data mode is active
        - data_source: str - Current data source ('dummy', 'real_sensor', 'fallback_dummy')
        """
        # Get the actual current mode from store
        use_dummy = store.data.get("use_dummy_data", True)
        data_source = store.data.get("data_source", "dummy")

        return {
            "use_dummy_data": use_dummy,
            "data_source": data_source
        }

    @router.post("/mode")
    async def set_sensor_mode(
            request: SensorModeRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """
        Set sensor mode (dummy data or real sensor)

        Requires authentication. All role levels can change sensor mode.

        Request body:
        - use_dummy_data: bool - True for dummy/simulated data, False for real sensor

        Returns:
        - message: str - Success message
        - use_dummy_data: bool - New mode
        - data_source: str - New data source
        """
        try:
            # Get current mode for audit log
            old_mode = store.data.get("use_dummy_data", True)
            old_source = store.data.get("data_source", "dummy")

            # Determine new data_source based on the mode
            if request.use_dummy_data:
                new_data_source = "dummy"
            else:
                # Check if sensor is actually connected
                sensors = store.data.get("sensors_connected", {})
                if sensors.get("ph", False):
                    new_data_source = "real_sensor"
                else:
                    new_data_source = "fallback_dummy"

            # CRITICAL: Update both fields atomically using set_many
            await store.set_many({
                "use_dummy_data": request.use_dummy_data,
                "data_source": new_data_source
            })

            # Log the change
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="settings_change",
                entity_type="sensor",
                old_value=f"use_dummy_data={old_mode}, data_source={old_source}",
                new_value=f"use_dummy_data={request.use_dummy_data}, data_source={new_data_source}",
                status="success"
            )

            return {
                "message": f"Sensor mode updated to {'dummy' if request.use_dummy_data else 'real sensor'}",
                "use_dummy_data": request.use_dummy_data,
                "data_source": new_data_source
            }

        except Exception as e:
            # Log error
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="settings_change",
                entity_type="sensor",
                status="failed",
                error_message=str(e)
            )

            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to set sensor mode: {str(e)}"
            )

    return router