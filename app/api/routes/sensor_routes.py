from fastapi import APIRouter, Depends, HTTPException, status, Query
from pydantic import BaseModel
from typing import Optional
import aiosqlite

from ...infrastructure.database import get_db
from ...services.sensor_manager import SensorManager
from ...services.auth_service import AuthService
from ...services.audit_service import AuditService


class UpdateNameRequest(BaseModel):
    friendly_name: str


class RemapRequest(BaseModel):
    new_port: str


def get_sensor_manager():
    """Dependency to get SensorManager instance"""
    return SensorManager()


def get_router(get_current_user_dependency) -> APIRouter:
    router = APIRouter(prefix="/api/sensors", tags=["sensors"])

    @router.get("")
    async def get_all_sensors(
            db: aiosqlite.Connection = Depends(get_db),
            sensor_manager: SensorManager = Depends(get_sensor_manager),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get all registered sensors"""
        sensors = await sensor_manager.get_all_sensors(db)
        return {"sensors": sensors}

    @router.post("/scan")
    async def scan_sensors(
            db: aiosqlite.Connection = Depends(get_db),
            sensor_manager: SensorManager = Depends(get_sensor_manager),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Scan hardware and detect all connected sensors"""
        detected = await sensor_manager.scan_hardware()

        matched_sensors = []
        for detected_sensor in detected:
            sensor = await sensor_manager.match_or_create_sensor(detected_sensor, db)
            matched_sensors.append(sensor)

        # Log audit trail
        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="sensor_scan",
            entity_type="sensor",
            new_value=f"Scanned and detected {len(detected)} sensors",
            status="success"
        )

        return {
            "detected_count": len(detected),
            "sensors": matched_sensors
        }

    @router.put("/{sensor_id}/name")
    async def update_sensor_name(
            sensor_id: str,
            request: UpdateNameRequest,
            db: aiosqlite.Connection = Depends(get_db),
            sensor_manager: SensorManager = Depends(get_sensor_manager),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Update sensor friendly name"""
        await sensor_manager.update_friendly_name(db, sensor_id, request.friendly_name)

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="sensor_rename",
            entity_type="sensor",
            entity_id=sensor_id,
            new_value=request.friendly_name,
            status="success"
        )

        return {"message": "Sensor name updated", "sensor_id": sensor_id}

    @router.post("/{sensor_id}/remap")
    async def remap_sensor_port(
            sensor_id: str,
            request: RemapRequest,
            db: aiosqlite.Connection = Depends(get_db),
            sensor_manager: SensorManager = Depends(get_sensor_manager),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Manually remap sensor to different hardware port"""
        await sensor_manager.remap_sensor(
            db, sensor_id, request.new_port, "manual_remap", current_user["id"]
        )

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="sensor_remap",
            entity_type="sensor",
            entity_id=sensor_id,
            new_value=f"Remapped to {request.new_port}",
            status="success"
        )

        return {"message": "Sensor remapped successfully"}

    @router.get("/{sensor_id}")
    async def get_sensor(
            sensor_id: str,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get specific sensor details"""
        cursor = await db.execute(
            "SELECT * FROM sensors WHERE sensor_id = ?",
            (sensor_id,)
        )
        sensor = await cursor.fetchone()

        if not sensor:
            raise HTTPException(status_code=404, detail="Sensor not found")

        return {"sensor": dict(sensor)}

    return router