"""Sensor registry endpoints (/api/sensors).

Permissions: reading needs `view_device_status`; scanning needs `reconnect_sensor`;
renaming, re-wiring and settings need `edit_sensor_settings` or `configure_device`.
"""
from typing import Optional

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ... import background
from ...deps import require_change_reason, require_permission
from ...infrastructure.database import get_db
from ...services.audit_service import AuditService
from ...services.sensor_manager import SensorError, SensorManager


class UpdateNameRequest(BaseModel):
    friendly_name: str = Field("", max_length=60)


class RemapRequest(BaseModel):
    new_port: str = Field(..., description="e.g. I2C-0x48-A1")


class UpdateDeviceIdRequest(BaseModel):
    device_id: str = Field(..., max_length=50)


class UpdateSensorSettingsRequest(BaseModel):
    batch_number: Optional[str] = Field(None, max_length=100)
    capture_timer: Optional[int] = None


def get_sensor_manager() -> SensorManager:
    return SensorManager()


def get_router(get_current_user_dependency=None) -> APIRouter:
    router = APIRouter(prefix="/api/sensors", tags=["sensors"])

    can_view = require_permission("view_device_status")
    can_scan = require_permission("reconnect_sensor")
    can_edit = require_permission("edit_sensor_settings", "configure_device")

    def _http(error: SensorError) -> HTTPException:
        return HTTPException(status_code=error.status_code, detail=str(error))

    @router.get("")
    async def get_all_sensors(
            db: aiosqlite.Connection = Depends(get_db),
            sensor_manager: SensorManager = Depends(get_sensor_manager),
            current_user: dict = Depends(can_view),
    ):
        return {"sensors": await sensor_manager.get_all_sensors(db)}

    @router.post("/scan")
    async def scan_sensors(
            db: aiosqlite.Connection = Depends(get_db),
            sensor_manager: SensorManager = Depends(get_sensor_manager),
            current_user: dict = Depends(can_scan),
    ):
        """Probe the ADC inputs and update which configured sensors respond."""
        detected = await sensor_manager.scan_hardware()
        sensors = await sensor_manager.apply_scan(db, detected)
        background.invalidate_caches()
        found = sum(1 for s in sensors if s["detected"])
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="sensor_scan", entity_type="sensor",
            new_value=f"Scan: {found}/{len(sensors)} sensors responding", status="success")
        return {
            "detected_count": found,
            "sensors": sensors,
            "unassigned_inputs": sensor_manager.unassigned_inputs(
                detected, await sensor_manager.get_all_sensors(db)),
        }

    @router.put("/{sensor_id}/name", dependencies=[Depends(require_change_reason)])
    async def update_sensor_name(
            sensor_id: str,
            request: UpdateNameRequest,
            db: aiosqlite.Connection = Depends(get_db),
            sensor_manager: SensorManager = Depends(get_sensor_manager),
            current_user: dict = Depends(can_edit),
    ):
        try:
            old_name = await sensor_manager.update_friendly_name(db, sensor_id, request.friendly_name)
        except SensorError as e:
            raise _http(e)
        background.invalidate_caches()
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="sensor_rename", entity_type="sensor",
            entity_id=sensor_id, old_value=old_name, new_value=request.friendly_name.strip(),
            status="success")
        return {"message": "Sensor name updated", "sensor_id": sensor_id}

    @router.post("/{sensor_id}/remap", dependencies=[Depends(require_change_reason)])
    async def remap_sensor_port(
            sensor_id: str,
            request: RemapRequest,
            db: aiosqlite.Connection = Depends(get_db),
            sensor_manager: SensorManager = Depends(get_sensor_manager),
            current_user: dict = Depends(can_edit),
    ):
        try:
            result = await sensor_manager.remap_sensor(
                db, sensor_id, request.new_port, "manual_remap", current_user["id"])
        except SensorError as e:
            raise _http(e)
        background.invalidate_caches()
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="sensor_remap", entity_type="sensor",
            entity_id=sensor_id, old_value=result["old_port"], new_value=result["new_port"],
            status="success")
        return {"message": "Sensor remapped successfully", **result}

    @router.put("/{sensor_id}/device-id", dependencies=[Depends(require_change_reason)])
    async def update_sensor_device_id(
            sensor_id: str,
            request: UpdateDeviceIdRequest,
            db: aiosqlite.Connection = Depends(get_db),
            sensor_manager: SensorManager = Depends(get_sensor_manager),
            current_user: dict = Depends(can_edit),
    ):
        device_id = request.device_id.strip()
        if not device_id:
            raise HTTPException(status_code=400, detail="Device ID cannot be empty")
        try:
            sensor = await sensor_manager.get_sensor(db, sensor_id)
        except SensorError as e:
            raise _http(e)
        await db.execute("UPDATE sensors SET device_id = ? WHERE sensor_id = ?", (device_id, sensor_id))
        await db.commit()
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="sensor_device_id_update", entity_type="sensor",
            entity_id=sensor_id, old_value=sensor.get("device_id"), new_value=device_id, status="success")
        return {"message": "Device ID updated successfully", "sensor_id": sensor_id, "device_id": device_id}

    @router.put("/{sensor_id}/settings", dependencies=[Depends(require_change_reason)])
    async def update_sensor_settings(
            sensor_id: str,
            request: UpdateSensorSettingsRequest,
            db: aiosqlite.Connection = Depends(get_db),
            sensor_manager: SensorManager = Depends(get_sensor_manager),
            current_user: dict = Depends(can_edit),
    ):
        try:
            sensor = await sensor_manager.get_sensor(db, sensor_id)
        except SensorError as e:
            raise _http(e)

        changes = {}
        if request.batch_number is not None:
            changes["batch_number"] = request.batch_number.strip() or None
        if request.capture_timer is not None:
            if not 1 <= request.capture_timer <= 300:
                raise HTTPException(status_code=400, detail="Capture timer must be between 1 and 300 seconds")
            changes["capture_timer"] = request.capture_timer
        if not changes:
            raise HTTPException(status_code=400, detail="No settings provided to update")

        # Column names come from the fixed keys above, never from the request.
        assignments = ", ".join(f"{column} = ?" for column in changes)
        await db.execute(f"UPDATE sensors SET {assignments} WHERE sensor_id = ?",
                         [*changes.values(), sensor_id])
        await db.commit()
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="sensor_settings_update", entity_type="sensor",
            entity_id=sensor_id,
            old_value=", ".join(f"{k}={sensor.get(k)}" for k in changes),
            new_value=", ".join(f"{k}={v}" for k, v in changes.items()),
            status="success")
        return {
            "message": "Sensor settings updated successfully",
            "sensor_id": sensor_id,
            "batch_number": changes.get("batch_number", sensor.get("batch_number")),
            "capture_timer": changes.get("capture_timer", sensor.get("capture_timer")),
        }

    @router.get("/{sensor_id}")
    async def get_sensor(
            sensor_id: str,
            db: aiosqlite.Connection = Depends(get_db),
            sensor_manager: SensorManager = Depends(get_sensor_manager),
            current_user: dict = Depends(can_view),
    ):
        try:
            return {"sensor": await sensor_manager.get_sensor(db, sensor_id)}
        except SensorError as e:
            raise _http(e)

    return router
