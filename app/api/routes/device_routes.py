"""Device page endpoints (/api/devices): the configured sensors as "devices".

Permissions: reading needs `view_device_status`; connect/disconnect/scan needs
`reconnect_sensor`; changing a device ID needs `edit_sensor_settings` or `configure_device`.
"""
import asyncio
from typing import Optional

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ... import background
from ...config import settings
from ...deps import require_permission, require_change_reason
from ...domain.real_adc import get_real_adc, parse_adc_address
from ...infrastructure.database import get_db
from ...infrastructure.json_store import JsonStore
from ...services.audit_service import AuditService
from ...services.sensor_manager import (
    MAX_VALID_MV, MIN_VALID_MV, SensorError, SensorManager,
)

_CONNECTED = ("connected", "online")
_LOCAL_NOW_SQL = "STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')"


class DeviceIdRequest(BaseModel):
    device_id: str = Field(..., max_length=50)
    sensor_id: Optional[str] = None


def _probe_input_blocking(address: int, channel: int) -> bool:
    """True when this ADC input currently carries a plausible electrode voltage."""
    samples = get_real_adc().read_samples_mv(address, channel, 3)
    if not samples:
        return False
    return MIN_VALID_MV <= sum(samples) / len(samples) <= MAX_VALID_MV


def get_router(store: JsonStore, get_current_user_dependency=None) -> APIRouter:
    router = APIRouter(prefix="/api/devices", tags=["devices"])
    manager = SensorManager()

    can_view = require_permission("view_device_status")
    can_connect = require_permission("reconnect_sensor")
    can_edit = require_permission("edit_sensor_settings", "configure_device")

    async def _is_connected(sensor: dict) -> bool:
        live = await store.get_sensor_data(sensor["sensor_id"])
        return live.get("connection_status", sensor.get("connection_status")) in _CONNECTED

    async def _sensor_or_404(db, sensor_id: str) -> dict:
        try:
            return await manager.get_sensor(db, sensor_id)
        except SensorError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e))

    async def _history(db, sensor_id: str, action: str, user_id: int, port: Optional[str]) -> None:
        await db.execute("""
            INSERT INTO sensor_mapping_history (sensor_id, old_port, new_port, mapped_by, reason)
            VALUES (?, ?, ?, ?, ?)
        """, (sensor_id, port, port, user_id, action))

    @router.get("")
    async def get_devices(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        devices = []
        for sensor in await manager.get_all_sensors(db):
            sensor_id = sensor["sensor_id"]
            connected = await _is_connected(sensor)
            devices.append({
                "id": sensor["id"],  # stable database id
                "device_id": sensor_id,
                "serial_number": sensor.get("device_id"),
                "name": sensor.get("friendly_name") or f"pH Sensor {sensor_id}",
                "type": "pH Sensor",
                "connection_type": "I2C",
                "status": "Connected" if connected else "Disconnected",
                "last_connected": sensor.get("last_seen_at"),
                "firmware_version": None,
                "battery_level": None,
                "sensor_id": sensor_id,
                "hardware_port": sensor.get("hardware_port"),
            })
        return {"devices": devices}

    @router.get("/statistics")
    async def get_device_statistics(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        sensors = await manager.get_all_sensors(db)
        connected = 0
        for sensor in sensors:
            connected += 1 if await _is_connected(sensor) else 0
        return {"total_devices": len(sensors), "connected": connected,
                "disconnected": len(sensors) - connected}

    @router.post("/{sensor_id}/connect")
    async def connect_sensor(
            sensor_id: str,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_connect),
    ):
        """Check that this sensor's own ADC input responds and mark it connected."""
        sensor = await _sensor_or_404(db, sensor_id)
        address = parse_adc_address(sensor.get("adc_address"))
        channel = sensor.get("adc_channel")
        detected = False
        if address is not None and channel in (0, 1, 2, 3):
            detected = await asyncio.to_thread(_probe_input_blocking, address, channel)
        if not detected:
            raise HTTPException(
                status_code=400,
                detail=f"Sensor {sensor.get('friendly_name') or sensor_id} is not detected on "
                       f"{sensor.get('hardware_port') or 'its input'}. Please check physical connections.")

        await db.execute(f"""
            UPDATE sensors SET connection_status = 'connected', last_seen_at = {_LOCAL_NOW_SQL}
            WHERE sensor_id = ?
        """, (sensor_id,))
        await _history(db, sensor_id, "connected", current_user["id"], sensor.get("hardware_port"))
        await db.commit()
        background.invalidate_caches()
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="sensor_connect", entity_type="sensor",
            entity_id=sensor_id, new_value=f"Connected {sensor.get('friendly_name') or sensor_id}",
            status="success")
        return {"message": "Sensor connected successfully", "sensor_id": sensor_id, "status": "connected"}

    @router.post("/{sensor_id}/disconnect")
    async def disconnect_sensor(
            sensor_id: str,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_connect),
    ):
        sensor = await _sensor_or_404(db, sensor_id)
        await db.execute(
            "UPDATE sensors SET connection_status = 'disconnected' WHERE sensor_id = ?", (sensor_id,))
        await _history(db, sensor_id, "disconnected", current_user["id"], sensor.get("hardware_port"))
        await db.commit()
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="sensor_disconnect", entity_type="sensor",
            entity_id=sensor_id, new_value=f"Disconnected {sensor.get('friendly_name') or sensor_id}",
            status="success")
        return {"message": "Sensor disconnected successfully", "sensor_id": sensor_id,
                "status": "disconnected"}

    @router.get("/connection-history")
    async def get_connection_history(
            limit: int = Query(50, ge=1, le=500),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        cursor = await db.execute("""
            SELECT smh.id,
                   smh.sensor_id,
                   smh.sensor_id AS device_id,
                   COALESCE(s.friendly_name, 'pH Sensor ' || smh.sensor_id) AS sensor_name,
                   COALESCE(s.friendly_name, 'pH Sensor ' || smh.sensor_id) AS device_name,
                   smh.old_port,
                   smh.new_port,
                   COALESCE(smh.reason, 'updated') AS action,
                   'Success' AS status,
                   u.username AS performed_by,
                   smh.mapped_at AS timestamp,
                   NULL AS error_message
            FROM sensor_mapping_history smh
            LEFT JOIN sensors s ON smh.sensor_id = s.sensor_id
            LEFT JOIN users u ON smh.mapped_by = u.id
            ORDER BY smh.mapped_at DESC LIMIT ?
        """, (limit,))
        return {"history": [dict(row) for row in await cursor.fetchall()]}

    @router.post("/scan")
    async def scan_devices(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_connect),
    ):
        """Probe every sensor's own input and report which ones respond."""
        detected = await manager.scan_hardware()
        sensors = await manager.apply_scan(db, detected)
        background.invalidate_caches()
        connected = sum(1 for s in sensors if s["detected"])
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="sensor_scan", entity_type="sensor",
            new_value=f"Scanned pH sensors - {connected}/{len(sensors)} connected", status="success")
        return {
            "message": "Scan completed",
            "scanning": False,
            "detected_sensors": {
                "ph": connected > 0,
                "connected_count": connected,
                "total": len(sensors),
                "sensors": {s["sensor_id"]: s["detected"] for s in sensors},
            },
        }

    @router.get("/status")
    async def get_device_status(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        live = await store.get_all_sensors()
        per_sensor = {sid: live.get(sid, {}).get("connection_status") in _CONNECTED
                      for sid in settings.SENSOR_IDS}
        any_ph = any(per_sensor.values())
        adc_available = await asyncio.to_thread(get_real_adc().is_available)
        return {
            "hardware_detected": {"ph": any_ph, "ec": False, "do": False, "orp": False, "turbidity": False},
            "runtime_status": {"ph": any_ph, "ec": False, "do": False},
            "sensors": per_sensor,
            "adc_available": adc_available,
        }

    @router.put("/device-id", dependencies=[Depends(require_change_reason)])
    async def update_device_id(
            request: DeviceIdRequest,
            sensor_id: Optional[str] = Query(None, description="Sensor whose device ID is changed"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_edit),
    ):
        """Set the device ID of one sensor (never of all sensors at once)."""
        target = sensor_id or request.sensor_id
        if not target:
            raise HTTPException(status_code=400, detail="sensor_id is required")
        device_id = request.device_id.strip()
        if not device_id:
            raise HTTPException(status_code=400, detail="Device ID cannot be empty")
        sensor = await _sensor_or_404(db, target)
        await db.execute("UPDATE sensors SET device_id = ? WHERE sensor_id = ?", (device_id, target))
        await db.commit()
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="device_id_update", entity_type="sensor",
            entity_id=target, old_value=sensor.get("device_id"), new_value=device_id, status="success")
        return {"success": True, "message": "Device ID updated successfully",
                "sensor_id": target, "device_id": device_id}

    @router.get("/device-id")
    async def get_device_id(
            sensor_id: Optional[str] = Query(None),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        """Device ID of one sensor, or every sensor's when no sensor_id is given."""
        if sensor_id:
            sensor = await _sensor_or_404(db, sensor_id)
            return {"sensor_id": sensor_id, "device_id": sensor.get("device_id")}
        sensors = await manager.get_all_sensors(db)
        return {
            "device_id": sensors[0].get("device_id") if sensors else None,
            "device_ids": {s["sensor_id"]: s.get("device_id") for s in sensors},
        }

    return router
