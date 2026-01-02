from fastapi import APIRouter, Depends
from ...infrastructure.json_store import JsonStore
from ...infrastructure.database import get_db
import aiosqlite
import time
from datetime import datetime


def format_last_calibration(timestamp_value) -> str:
    """Format last calibration timestamp to human readable format"""
    if not timestamp_value:
        return "Never"

    try:
        # Try parsing as ISO format string first
        if isinstance(timestamp_value, str):
            cal_dt = datetime.fromisoformat(timestamp_value.replace('Z', ''))
        # Try parsing as Unix timestamp
        elif isinstance(timestamp_value, (int, float)):
            cal_dt = datetime.fromtimestamp(timestamp_value)
        else:
            return "Unknown"

        now = datetime.now()
        diff = now - cal_dt

        if diff.days > 0:
            return f"{diff.days}d ago"
        elif diff.seconds >= 3600:
            hours = diff.seconds // 3600
            return f"{hours}h ago"
        elif diff.seconds >= 60:
            minutes = diff.seconds // 60
            return f"{minutes}m ago"
        else:
            return "Just now"
    except Exception as e:
        return "Unknown"


def get_router(store: JsonStore) -> APIRouter:
    router = APIRouter()

    @router.get("/health")
    async def health():
        return {
            "ok": True,
            "ts": time.time(),
            "calibration_active": store.data.get("calibration_active", False)
        }

    @router.get("/api/status")
    async def api_status(db: aiosqlite.Connection = Depends(get_db)):
        """Get system status including multi-sensor data"""
        data = store.get_all()

        # Get multi-sensor data (from cache, fast)
        sensors_data = await store.get_all_sensors()
        
        # Ensure all 4 sensors are in the response (even if not read yet)
        # Filter out PH-005 and only include PH-001 to PH-004
        filtered_sensors_data = {}
        for i in range(1, 5):
            sensor_id = f"PH-{str(i).zfill(3)}"
            if sensor_id in sensors_data:
                filtered_sensors_data[sensor_id] = sensors_data[sensor_id]
            else:
                # Initialize with 0 values if not yet read
                filtered_sensors_data[sensor_id] = {
                    "sensor_id": sensor_id,
                    "pH": "0.00",
                    "voltage_mv": 0.0,
                    "temp": "0.0",
                    "status": "OFFLINE",
                    "connection_status": "offline",
                    "data_source": "not_initialized",
                    "is_calibrated": False,
                    "calibration_active": False
                }

        # Count active sensors (connected) - from cache, no DB query needed
        active_sensors = sum(
            1 for sensor in filtered_sensors_data.values()
            if sensor.get("connection_status") == "connected"
        )

        # Get last calibration - using helper function (from cache)
        last_cal_timestamp = data.get("last_calibration_timestamp")
        last_calibration_text = format_last_calibration(last_cal_timestamp)

        # Execute all database queries in parallel for better performance
        import asyncio
        today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        
        # Run queries in parallel
        logs_task = db.execute(
            "SELECT COUNT(*) FROM all_logs WHERE date_time >= ?",
            (today_start,)
        )
        alerts_task = db.execute(
            "SELECT COUNT(*) FROM alerts WHERE is_active = TRUE AND acknowledged = FALSE"
        )
        sensors_task = db.execute(
            "SELECT COUNT(*) FROM sensors WHERE is_active = TRUE"
        )
        
        # Wait for all queries to complete
        logs_cursor, alerts_cursor, sensors_cursor = await asyncio.gather(
            logs_task, alerts_task, sensors_task
        )
        
        logs_today = (await logs_cursor.fetchone())[0]
        active_alerts = (await alerts_cursor.fetchone())[0]
        total_sensors = (await sensors_cursor.fetchone())[0]

        return {
            # Multi-sensor data (NEW) - only PH-001 to PH-004
            "sensors": filtered_sensors_data,
            "total_sensors": total_sensors,
            "active_sensors": active_sensors,

            # Global stats
            "logs_today": logs_today,
            "active_alerts": active_alerts,
            "last_calibration": last_calibration_text,

            # Device info
            "device": data.get("device", "EPT2006"),
            "bat": data.get("bat", "3.90"),
            "ts": data.get("ts", time.time()),

            # Legacy fields for backward compatibility
            "status": data.get("status", "RUN"),
            "pH": data.get("pH", "0.00"),
            "temp": data.get("temp", "0.0"),
            "voltage_mv": data.get("voltage_mv", 0.0),
            "calibration_active": data.get("calibration_active", False),
            "calibration_step": data.get("calibration_step"),
            "expected_buffer_ph": data.get("expected_buffer_ph"),
            "cal_mode": data.get("cal_mode", 5),
            "current_buffer_index": data.get("current_buffer_index", 0),
            "bufferValue": data.get("bufferValue", []),
            "phCalValue": data.get("phCalValue", []),
            "phCalCoeff": data.get("phCalCoeff", []),
            "buf_slope": data.get("buf_slope", []),
            "slope_total": data.get("slope_total", 0.0),
            "data_source": data.get("data_source", "dummy"),
            "is_calibrated": data.get("calibration_completed", False),
            "last_calibration_timestamp": last_cal_timestamp,
            "sensors_connected": data.get("sensors_connected", {"ph": False, "ec": False, "do": False}),
            "adc": data.get("adc", {}),
        }

    @router.get("/status")
    async def get_status(db: aiosqlite.Connection = Depends(get_db)):
        """Simple status endpoint (legacy compatibility)"""
        data = store.get_all()

        # Get multi-sensor data for accurate sensor count
        sensors_data = await store.get_all_sensors()
        active_sensors = sum(
            1 for sensor in sensors_data.values()
            if sensor.get("connection_status") == "connected"
        )

        return {
            "device_id": data.get("device", "EPT2006"),
            "status": data.get("status", "RUN"),
            "pH": data.get("pH", "0.00"),
            "temperature": data.get("temp", "0.0"),
            "battery": data.get("bat", "0.0"),
            "calibration_active": data.get("calibration_active", False),
            "active_sensors": active_sensors,  # NEW: Accurate count
            "sensors_connected": data.get("sensors_connected", {
                "ph": False, "ec": False, "do": False
            })
        }

    @router.get("/api/sensors/status")
    async def get_sensors_status(db: aiosqlite.Connection = Depends(get_db)):
        """Get detailed status for all sensors"""
        sensors_data = await store.get_all_sensors()

        # Get sensor info from database (only PH-001 to PH-004)
        cursor = await db.execute("""
            SELECT sensor_id, friendly_name, hardware_port, 
                   connection_status, last_seen_at
            FROM sensors
            WHERE is_active = TRUE
              AND sensor_id IN ('PH-001', 'PH-002', 'PH-003', 'PH-004')
            ORDER BY sensor_id
        """)
        db_sensors = await cursor.fetchall()

        result = []
        for row in db_sensors:
            sensor_id = row[0]
            sensor_runtime_data = sensors_data.get(sensor_id, {})

            result.append({
                "sensor_id": sensor_id,
                "friendly_name": row[1],
                "hardware_port": row[2],
                "connection_status": sensor_runtime_data.get("connection_status", row[3]),
                "last_seen_at": row[4],

                # Runtime data
                "pH": sensor_runtime_data.get("pH", "N/A"),
                "temp": sensor_runtime_data.get("temp", "N/A"),
                "voltage_mv": sensor_runtime_data.get("voltage_mv", 0.0),
                "status": sensor_runtime_data.get("status", "UNKNOWN"),
                "is_calibrated": sensor_runtime_data.get("is_calibrated", False),
                "calibration_active": sensor_runtime_data.get("calibration_active", False),
                "data_source": sensor_runtime_data.get("data_source", "unknown")
            })

        return {
            "sensors": result,
            "count": len(result)
        }

    return router
