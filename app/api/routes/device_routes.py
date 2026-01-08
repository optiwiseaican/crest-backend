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
        """Get all sensors (mapped as devices for backward compatibility)"""
        # Get only PH sensors (PH-001 to PH-004) from sensors table
        cursor = await db.execute("""
            SELECT sensor_id, friendly_name, device_id, hardware_port, 
                   connection_status, last_seen_at, sensor_type
            FROM sensors
            WHERE sensor_id LIKE 'PH-%' AND is_active = TRUE
            ORDER BY sensor_id
            LIMIT 4
        """)
        sensors = await cursor.fetchall()

        # Get runtime sensor data from store
        sensors_data = await store.get_all_sensors()

        devices_list = []
        for sensor in sensors:
            sensor_id = sensor[0]
            friendly_name = sensor[1] or f"pH Sensor {sensor_id}"
            device_id = sensor[2] or f"EPT{2000 + int(sensor_id.split('-')[1])}"
            hardware_port = sensor[3]
            connection_status = sensor[4]
            last_seen_at = sensor[5]
            sensor_type = sensor[6] or "pH Sensor"

            # Get runtime connection status from store
            sensor_runtime = sensors_data.get(sensor_id, {})
            runtime_status = sensor_runtime.get("connection_status", connection_status)
            
            # Determine if connected (online or connected status)
            is_connected = runtime_status in ["online", "connected"]
            
            # Map sensor to device format for frontend compatibility
            device_dict = {
                "id": hash(sensor_id) % 2147483647,  # Convert sensor_id to int ID
                "device_id": sensor_id,  # Use sensor_id as device_id
                "name": friendly_name,
                "type": sensor_type,
                "connection_type": "I2C",  # PH sensors use I2C
                "status": "Connected" if is_connected else "Disconnected",
                "last_connected": last_seen_at if (last_seen_at and is_connected) else None,
                "firmware_version": None,
                "battery_level": None,
                "sensor_id": sensor_id,  # Include sensor_id for reference
                "hardware_port": hardware_port
            }

            devices_list.append(device_dict)

        return {"devices": devices_list}

    @router.get("/statistics")
    async def get_device_statistics(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get sensor statistics (mapped as device statistics)"""
        # Get only PH sensors (PH-001 to PH-004)
        cursor = await db.execute("""
            SELECT sensor_id, connection_status
            FROM sensors
            WHERE sensor_id LIKE 'PH-%' AND is_active = TRUE
            ORDER BY sensor_id
            LIMIT 4
        """)
        sensors = await cursor.fetchall()

        # Get runtime sensor data from store
        sensors_data = await store.get_all_sensors()

        total = len(sensors)
        connected_count = 0

        for sensor in sensors:
            sensor_id = sensor[0]
            db_status = sensor[1]
            
            # Check runtime status from store
            sensor_runtime = sensors_data.get(sensor_id, {})
            runtime_status = sensor_runtime.get("connection_status", db_status)
            
            if runtime_status in ["online", "connected"]:
                connected_count += 1

        disconnected = total - connected_count

        return {
            "total_devices": total,
            "connected": connected_count,
            "disconnected": disconnected
        }

    @router.post("/{sensor_id}/connect")
    async def connect_sensor(
            sensor_id: str,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Connect a sensor (update connection status)"""
        cursor = await db.execute("SELECT * FROM sensors WHERE sensor_id = ?", (sensor_id,))
        sensor = await cursor.fetchone()

        if not sensor:
            raise HTTPException(status_code=404, detail="Sensor not found")

        # Check if sensor is actually available
        real_sensors = _get_real_sensor_status()
        sensor_type = sensor["sensor_type"].lower()

        is_available = False
        if "ph" in sensor_type:
            is_available = real_sensors.get("ph", False)
        elif "ec" in sensor_type or "conductivity" in sensor_type:
            is_available = real_sensors.get("ec", False)
        elif "do" in sensor_type:
            is_available = real_sensors.get("do", False)
        elif "orp" in sensor_type or "redox" in sensor_type:
            is_available = real_sensors.get("orp", False)
        elif "turbidity" in sensor_type:
            is_available = real_sensors.get("turbidity", False)

        if not is_available:
            raise HTTPException(
                status_code=400,
                detail=f"Sensor {sensor['friendly_name'] or sensor_id} is not detected on hardware. Please check physical connections."
            )

        # Update sensor connection status
        await db.execute("""
            UPDATE sensors
            SET connection_status = 'connected',
                last_seen_at = CURRENT_TIMESTAMP
            WHERE sensor_id = ?
        """, (sensor_id,))

        # Log to sensor_mapping_history
        await db.execute("""
            INSERT INTO sensor_mapping_history (sensor_id, old_port, new_port, mapped_by, reason)
            VALUES (?, ?, ?, ?, ?)
        """, (sensor_id, sensor["hardware_port"], sensor["hardware_port"], current_user["id"], "Sensor connected"))

        await db.commit()

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="sensor_connect",
            entity_type="sensor",
            entity_id=sensor_id,
            new_value=f"Connected to {sensor['friendly_name'] or sensor_id}",
            status="success"
        )

        return {"message": "Sensor connected successfully", "sensor_id": sensor_id, "status": "connected"}

    @router.post("/{sensor_id}/disconnect")
    async def disconnect_sensor(
            sensor_id: str,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Disconnect a sensor (update connection status)"""
        cursor = await db.execute("SELECT * FROM sensors WHERE sensor_id = ?", (sensor_id,))
        sensor = await cursor.fetchone()

        if not sensor:
            raise HTTPException(status_code=404, detail="Sensor not found")

        # Update sensor connection status
        await db.execute("""
            UPDATE sensors
            SET connection_status = 'disconnected'
            WHERE sensor_id = ?
        """, (sensor_id,))

        # Log to sensor_mapping_history
        await db.execute("""
            INSERT INTO sensor_mapping_history (sensor_id, old_port, new_port, mapped_by, reason)
            VALUES (?, ?, ?, ?, ?)
        """, (sensor_id, sensor["hardware_port"], sensor["hardware_port"], current_user["id"], "Sensor disconnected"))

        await db.commit()

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="sensor_disconnect",
            entity_type="sensor",
            entity_id=sensor_id,
            new_value=f"Disconnected from {sensor['friendly_name'] or sensor_id}",
            status="success"
        )

        return {"message": "Sensor disconnected successfully", "sensor_id": sensor_id, "status": "disconnected"}

    @router.get("/connection-history")
    async def get_connection_history(
            limit: int = 50,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get sensor mapping/connection history"""
        cursor = await db.execute("""
            SELECT smh.id,
                   smh.sensor_id,
                   s.friendly_name as sensor_name,
                   smh.old_port,
                   smh.new_port,
                   smh.reason as action,
                   'Success' as status,
                   u.username as performed_by,
                   smh.mapped_at as timestamp,
                   NULL as error_message
            FROM sensor_mapping_history smh
            LEFT JOIN sensors s ON smh.sensor_id = s.sensor_id
            LEFT JOIN users u ON smh.mapped_by = u.id
            ORDER BY smh.mapped_at DESC LIMIT ?
        """, (limit,))

        history = await cursor.fetchall()
        return {"history": [dict(h) for h in history]}

    @router.post("/scan")
    async def scan_devices(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Scan for available sensors"""
        # Perform actual hardware scan
        real_sensors = _get_real_sensor_status()
        
        # Get runtime sensor data from store
        sensors_data = await store.get_all_sensors()

        # Update PH sensor statuses in database based on scan
        cursor = await db.execute("""
            SELECT sensor_id, connection_status
            FROM sensors
            WHERE sensor_id LIKE 'PH-%' AND is_active = TRUE
            ORDER BY sensor_id
            LIMIT 4
        """)
        sensors = await cursor.fetchall()

        ph_detected = real_sensors.get("ph", False)
        connected_count = 0

        for sensor in sensors:
            sensor_id = sensor[0]
            current_status = sensor[1]
            
            # Check runtime status from store
            sensor_runtime = sensors_data.get(sensor_id, {})
            runtime_status = sensor_runtime.get("connection_status", current_status)
            
            # Determine new status (online/connected if hardware detected or runtime shows connected)
            new_status = "online" if (ph_detected or runtime_status in ["online", "connected"]) else "offline"
            
            if current_status != new_status:
                await db.execute("""
                    UPDATE sensors
                    SET connection_status = ?,
                        last_seen_at = CASE WHEN ? = 'online' THEN CURRENT_TIMESTAMP ELSE last_seen_at END
                    WHERE sensor_id = ?
                """, (new_status, new_status, sensor_id))
                
                if new_status == "online":
                    connected_count += 1

        await db.commit()

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="sensor_scan",
            entity_type="sensor",
            new_value=f"Scanned PH sensors - Found: {connected_count}/4 connected",
            status="success"
        )

        return {
            "message": "Scan completed",
            "scanning": False,
            "detected_sensors": {"ph": ph_detected, "connected_count": connected_count}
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
        """Update device ID in json store and sensors table"""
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

        # Update device_id in all sensors
        await db.execute("""
            UPDATE sensors
            SET device_id = ?
            WHERE sensor_id LIKE 'PH-%'
        """, (device_id,))
        await db.commit()

        # Log audit trail
        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="device_id_update",
            entity_type="sensor",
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