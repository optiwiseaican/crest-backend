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


class UpdateDeviceIdRequest(BaseModel):
    device_id: str


class UpdateSensorSettingsRequest(BaseModel):
    batch_number: Optional[str] = None
    capture_timer: Optional[int] = None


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

    @router.put("/{sensor_id}/device-id")
    async def update_sensor_device_id(
            sensor_id: str,
            request: UpdateDeviceIdRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Update device ID for a specific sensor"""
        if not request.device_id or not request.device_id.strip():
            raise HTTPException(status_code=400, detail="Device ID cannot be empty")

        # Get old device_id for audit
        cursor = await db.execute("SELECT device_id FROM sensors WHERE sensor_id = ?", (sensor_id,))
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"Sensor {sensor_id} not found")
        
        old_device_id = row[0] if row else None

        # Update device_id in database
        await db.execute("""
            UPDATE sensors SET device_id = ? WHERE sensor_id = ?
        """, (request.device_id.strip(), sensor_id))
        await db.commit()

        # Log audit trail
        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="sensor_device_id_update",
            entity_type="sensor",
            entity_id=sensor_id,
            old_value=old_device_id,
            new_value=request.device_id.strip(),
            status="success"
        )

        return {
            "message": "Device ID updated successfully",
            "sensor_id": sensor_id,
            "device_id": request.device_id.strip()
        }

    @router.put("/{sensor_id}/settings")
    async def update_sensor_settings(
            sensor_id: str,
            request: UpdateSensorSettingsRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Update sensor settings (batch_number, capture_timer) for a specific sensor"""
        # Check if sensor exists
        cursor = await db.execute("SELECT sensor_id FROM sensors WHERE sensor_id = ?", (sensor_id,))
        if not await cursor.fetchone():
            raise HTTPException(status_code=404, detail=f"Sensor {sensor_id} not found")
        
        # Build update query dynamically based on provided fields
        updates = []
        params = []
        
        if request.batch_number is not None:
            updates.append("batch_number = ?")
            params.append(request.batch_number.strip() if request.batch_number.strip() else None)
        
        if request.capture_timer is not None:
            if request.capture_timer < 1 or request.capture_timer > 300:
                raise HTTPException(status_code=400, detail="Capture timer must be between 1 and 300 seconds")
            updates.append("capture_timer = ?")
            params.append(request.capture_timer)
        
        if not updates:
            raise HTTPException(status_code=400, detail="No settings provided to update")
        
        params.append(sensor_id)
        
        # Update settings in database
        await db.execute(f"""
            UPDATE sensors 
            SET {', '.join(updates)}
            WHERE sensor_id = ?
        """, params)
        await db.commit()
        
        # Log audit trail
        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="sensor_settings_update",
            entity_type="sensor",
            entity_id=sensor_id,
            new_value=f"batch_number={request.batch_number}, capture_timer={request.capture_timer}",
            status="success"
        )
        
        return {
            "message": "Sensor settings updated successfully",
            "sensor_id": sensor_id,
            "batch_number": request.batch_number,
            "capture_timer": request.capture_timer
        }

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