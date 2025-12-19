from fastapi import APIRouter, Depends, HTTPException, status
from typing import Optional
import aiosqlite
from datetime import datetime

from ...infrastructure.database import get_db
from ...infrastructure.json_store import JsonStore
from ...services.auth_service import AuthService
from ...services.audit_service import AuditService


def _get_real_sensor_status() -> dict:
    """Get real sensor connection status from hardware"""
    try:
        from ...domain.real_adc import get_real_adc, REAL_ADC_AVAILABLE

        if not REAL_ADC_AVAILABLE:
            return {"ph": False, "ec": False, "do": False, "orp": False, "turbidity": False}

        adc = get_real_adc()
        sensor_status = adc.get_sensor_status()

        return {
            "ph": sensor_status.get("ph", False),
            "ec": False,  # Not implemented yet
            "do": False,  # Not implemented yet
            "orp": False,  # Not implemented yet
            "turbidity": False  # Not implemented yet
        }
    except Exception as e:
        return {"ph": False, "ec": False, "do": False, "orp": False, "turbidity": False}


def get_router(store: JsonStore, get_current_user_dependency) -> APIRouter:
    router = APIRouter(prefix="/api/devices", tags=["devices"])

    @router.get("")
    async def get_devices(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        cursor = await db.execute("""
                                  SELECT *
                                  FROM devices
                                  ORDER BY created_at DESC
                                  """)
        devices = await cursor.fetchall()

        # Get real sensor status from hardware
        real_sensors = _get_real_sensor_status()

        # Also check store for runtime status
        state = store.get_all()
        sensors_connected = state.get("sensors_connected", {"ph": False, "ec": False, "do": False})

        devices_list = []
        for device in devices:
            device_dict = dict(device)
            device_type = device_dict["type"].lower()

            # Update real-time status based on actual hardware detection
            if "ph" in device_type:
                is_connected = real_sensors.get("ph", False) or sensors_connected.get("ph", False)
                device_dict["status"] = "Connected" if is_connected else "Disconnected"
                if is_connected:
                    device_dict["last_connected"] = datetime.now().isoformat()
            elif "ec" in device_type or "conductivity" in device_type:
                is_connected = real_sensors.get("ec", False) or sensors_connected.get("ec", False)
                device_dict["status"] = "Connected" if is_connected else "Disconnected"
                if is_connected:
                    device_dict["last_connected"] = datetime.now().isoformat()
            elif "do" in device_type:
                is_connected = real_sensors.get("do", False) or sensors_connected.get("do", False)
                device_dict["status"] = "Connected" if is_connected else "Disconnected"
                if is_connected:
                    device_dict["last_connected"] = datetime.now().isoformat()
            elif "orp" in device_type or "redox" in device_type:
                is_connected = real_sensors.get("orp", False)
                device_dict["status"] = "Connected" if is_connected else "Disconnected"
                if is_connected:
                    device_dict["last_connected"] = datetime.now().isoformat()
            elif "turbidity" in device_type:
                is_connected = real_sensors.get("turbidity", False)
                device_dict["status"] = "Connected" if is_connected else "Disconnected"
                if is_connected:
                    device_dict["last_connected"] = datetime.now().isoformat()

            devices_list.append(device_dict)

        return {"devices": devices_list}

    @router.get("/statistics")
    async def get_device_statistics(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        # Get real sensor status
        real_sensors = _get_real_sensor_status()
        state = store.get_all()
        sensors_connected = state.get("sensors_connected", {"ph": False, "ec": False, "do": False})

        # Count actually connected sensors
        connected_count = sum([
            real_sensors.get("ph", False) or sensors_connected.get("ph", False),
            real_sensors.get("ec", False) or sensors_connected.get("ec", False),
            real_sensors.get("do", False) or sensors_connected.get("do", False),
            real_sensors.get("orp", False),
            real_sensors.get("turbidity", False),
        ])

        cursor = await db.execute("SELECT COUNT(*) as total FROM devices")
        total = (await cursor.fetchone())["total"]

        disconnected = total - connected_count

        return {
            "total_devices": total,
            "connected": connected_count,
            "disconnected": disconnected
        }

    @router.post("/{device_id}/connect")
    async def connect_device(
            device_id: str,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        cursor = await db.execute("SELECT * FROM devices WHERE device_id = ?", (device_id,))
        device = await cursor.fetchone()

        if not device:
            raise HTTPException(status_code=404, detail="Device not found")

        # Check if device is actually available
        real_sensors = _get_real_sensor_status()
        device_type = device["type"].lower()

        is_available = False
        if "ph" in device_type:
            is_available = real_sensors.get("ph", False)
        elif "ec" in device_type or "conductivity" in device_type:
            is_available = real_sensors.get("ec", False)
        elif "do" in device_type:
            is_available = real_sensors.get("do", False)
        elif "orp" in device_type or "redox" in device_type:
            is_available = real_sensors.get("orp", False)
        elif "turbidity" in device_type:
            is_available = real_sensors.get("turbidity", False)

        if not is_available:
            raise HTTPException(
                status_code=400,
                detail=f"Device {device['name']} is not detected on hardware. Please check physical connections."
            )

        await db.execute("""
                         UPDATE devices
                         SET status         = 'Connected',
                             last_connected = CURRENT_TIMESTAMP
                         WHERE device_id = ?
                         """, (device_id,))

        await db.execute("""
                         INSERT INTO device_connection_history (device_id, action, status, performed_by)
                         VALUES ((SELECT id FROM devices WHERE device_id = ?), 'Connected', 'Success', ?)
                         """, (device_id, current_user["id"]))

        await db.commit()

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="device_connect",
            entity_type="device",
            entity_id=device_id,
            new_value=f"Connected to {device['name']}",
            status="success"
        )

        return {"message": "Device connected successfully", "device_id": device_id, "status": "Connected"}

    @router.post("/{device_id}/disconnect")
    async def disconnect_device(
            device_id: str,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        cursor = await db.execute("SELECT * FROM devices WHERE device_id = ?", (device_id,))
        device = await cursor.fetchone()

        if not device:
            raise HTTPException(status_code=404, detail="Device not found")

        await db.execute("""
                         UPDATE devices
                         SET status = 'Disconnected'
                         WHERE device_id = ?
                         """, (device_id,))

        await db.execute("""
                         INSERT INTO device_connection_history (device_id, action, status, performed_by)
                         VALUES ((SELECT id FROM devices WHERE device_id = ?), 'Disconnected', 'Success', ?)
                         """, (device_id, current_user["id"]))

        await db.commit()

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="device_disconnect",
            entity_type="device",
            entity_id=device_id,
            new_value=f"Disconnected from {device['name']}",
            status="success"
        )

        return {"message": "Device disconnected successfully", "device_id": device_id, "status": "Disconnected"}

    @router.get("/connection-history")
    async def get_connection_history(
            limit: int = 50,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        cursor = await db.execute("""
                                  SELECT dch.id,
                                         d.device_id,
                                         d.name     as device_name,
                                         dch.action,
                                         dch.status,
                                         u.username as performed_by,
                                         dch.timestamp,
                                         dch.error_message
                                  FROM device_connection_history dch
                                           LEFT JOIN devices d ON dch.device_id = d.id
                                           LEFT JOIN users u ON dch.performed_by = u.id
                                  ORDER BY dch.timestamp DESC LIMIT ?
                                  """, (limit,))

        history = await cursor.fetchall()
        return {"history": [dict(h) for h in history]}

    @router.post("/scan")
    async def scan_devices(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        # Perform actual hardware scan
        real_sensors = _get_real_sensor_status()

        # Update device statuses in database based on scan
        cursor = await db.execute("SELECT * FROM devices")
        devices = await cursor.fetchall()

        for device in devices:
            device_type = device["type"].lower()
            is_connected = False

            if "ph" in device_type:
                is_connected = real_sensors.get("ph", False)
            elif "ec" in device_type or "conductivity" in device_type:
                is_connected = real_sensors.get("ec", False)
            elif "do" in device_type:
                is_connected = real_sensors.get("do", False)
            elif "orp" in device_type or "redox" in device_type:
                is_connected = real_sensors.get("orp", False)
            elif "turbidity" in device_type:
                is_connected = real_sensors.get("turbidity", False)

            new_status = "Connected" if is_connected else "Disconnected"

            # Only update if status changed
            if device["status"] != new_status:
                await db.execute("""
                                 UPDATE devices
                                 SET status         = ?,
                                     last_connected = CASE WHEN ? = 'Connected' THEN CURRENT_TIMESTAMP ELSE last_connected END
                                 WHERE id = ?
                                 """, (new_status, new_status, device["id"]))

                # Log the change
                await db.execute("""
                                 INSERT INTO device_connection_history (device_id, action, status, performed_by)
                                 VALUES (?, ?, 'Success', ?)
                                 """, (device["id"], new_status, current_user["id"]))

        await db.commit()

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="device_scan",
            entity_type="device",
            new_value=f"Scanned devices - Found: pH={real_sensors.get('ph', False)}, EC={real_sensors.get('ec', False)}, DO={real_sensors.get('do', False)}",
            status="success"
        )

        return {
            "message": "Scan completed",
            "scanning": False,
            "detected_sensors": real_sensors
        }

    @router.get("/status")
    async def get_device_status(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get real-time hardware sensor status"""
        real_sensors = _get_real_sensor_status()

        state = store.get_all()
        sensors_connected = state.get("sensors_connected", {"ph": False, "ec": False, "do": False})

        return {
            "hardware_detected": real_sensors,
            "runtime_status": sensors_connected,
            "adc_available": real_sensors.get("ph", False) or sensors_connected.get("ph", False)
        }

    @router.put("/device-id")
    async def update_device_id(
            request: dict,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Update device ID in json store"""
        device_id = request.get("device_id", "").strip()

        if not device_id:
            raise HTTPException(status_code=400, detail="Device ID cannot be empty")

        if len(device_id) > 50:
            raise HTTPException(status_code=400, detail="Device ID too long (max 50 characters)")

        # Get old device ID for audit
        old_state = store.get_all()
        old_device_id = old_state.get("device", "")

        # Update device ID in store
        await store.update_device_id(device_id)

        # Log audit trail
        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="device_id_update",
            entity_type="device",
            entity_id=device_id,
            old_value=old_device_id,
            new_value=device_id,
            status="success"
        )

        return {
            "success": True,
            "message": "Device ID updated successfully",
            "device_id": device_id
        }

    @router.get("/device-id")
    async def get_device_id(
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get current device ID from json store"""
        state = store.get_all()
        return {
            "device_id": state.get("device", "EPT2006")
        }

    return router