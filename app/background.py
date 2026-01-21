import asyncio, math, time, logging, statistics
import aiosqlite
from .config import settings
from .infrastructure.json_store import JsonStore
from .services.calibration_service import CalibrationService
from .domain.adc import read_adc_counts, counts_to_volt
from .services.alert_service import AlertService
from .infrastructure.database import db_instance
from .domain.real_adc import get_real_adc, REAL_ADC_AVAILABLE
from .infrastructure.ws_manager import WSManager

logger = logging.getLogger(__name__)


class _BgHandle:
    def __init__(self, task: asyncio.Task):
        self.task = task


# Global connection state persistence
_sensor_connection_state = {
    "is_connected": True,  # Start optimistic (assume connected)
    "consecutive_failures": 0,
    "last_good_reading": None,
}

# State tracking for logging (only log when state changes)
_last_logged_states = {
    "temperature_error": None,  # Track last temperature error state
    "adc_availability": {},     # Track ADC availability per sensor
    "sensor_errors": {},        # Track sensor-specific errors
}


def _read_temperature() -> float:
    """Read temperature from MAX31865 RTD sensor (fallback to A3 LM35). Returns None on failure."""
    global _last_logged_states
    
    # 1. Try MAX31865
    try:
        from .domain.max31865_reader import get_max31865
        max31865 = get_max31865(rtd_type="PT100", wires=2)
        
        if max31865.is_available():
            temp_c = max31865.read_temperature()
            if temp_c is not None and 0 < temp_c < 100:
                # Success - clear error if any
                if _last_logged_states.get("max31865_error"):
                    logger.info(f"✅ MAX31865 temperature restored: {temp_c:.3f}°C")
                    _last_logged_states["max31865_error"] = None
                return temp_c
            else:
                error = f"MAX31865 returned invalid temp: {temp_c}"
                if _last_logged_states.get("max31865_error") != error:
                    logger.warning(f"⚠️ {error}")
                    _last_logged_states["max31865_error"] = error
        else:
            error = "MAX31865 not available"
            if _last_logged_states.get("max31865_error") != error:
                logger.warning(f"⚠️ {error}, trying LM35...")
                _last_logged_states["max31865_error"] = error

    except Exception as e:
        error = f"Error reading MAX31865: {e}"
        if _last_logged_states.get("max31865_error") != error:
            logger.error(f"❌ {error}")
            _last_logged_states["max31865_error"] = error

    # 2. Fallback to LM35
    try:
        adc = get_real_adc()
        if adc.is_available():
            temp_c = adc.read_temperature_celsius()
            if temp_c is not None:
                if _last_logged_states.get("lm35_error"):
                    logger.info(f"🔄 LM35 temperature restored: {temp_c:.1f}°C")
                    _last_logged_states["lm35_error"] = None
                return temp_c
    except Exception as e:
        error = f"Error reading LM35: {e}"
        if _last_logged_states.get("lm35_error") != error:
            logger.error(error)
            _last_logged_states["lm35_error"] = error

    # 3. Total Failure
    error = "Failed to read any temperature sensor"
    if _last_logged_states.get("temperature_final_error") != error:
        logger.error(f"Temperature read failed: {error}")
        _last_logged_states["temperature_final_error"] = error
    
    return None



def _check_sensor_connected(voltage_mv: float, voltage_samples: list) -> bool:
    """
    Check if pH sensor is actually connected and responding.

    Uses connection state persistence to avoid flapping between
    connected/disconnected on single bad readings.

    Strategy:
    - Require 3 consecutive failures before marking as disconnected
    - Accept wide voltage range (0-4096mV for gain=1, ±4.096V)
    - Once connected, stay connected unless persistent failures
    """
    global _sensor_connection_state

    try:
        # Check 1: ADC gave us data
        if voltage_samples is None or len(voltage_samples) < 3:
            _sensor_connection_state["consecutive_failures"] += 1
            logger.debug(f"Sensor check: Not enough samples ({len(voltage_samples) if voltage_samples else 0})")
        # Check 2: Voltage in valid ADC range (0-4096mV for gain=1, ±4.096V)
        elif voltage_mv < 0.0 or voltage_mv > 4100.0:
            _sensor_connection_state["consecutive_failures"] += 1
            logger.debug(f"Sensor check: Voltage out of ADC range: {voltage_mv:.2f}mV")
        # Check 3: Voltage not stuck at exactly 0 (likely disconnected)
        elif voltage_mv < 0.5:
            _sensor_connection_state["consecutive_failures"] += 1
            logger.debug(f"Sensor check: Voltage too low: {voltage_mv:.2f}mV")
        else:
            # ✅ All checks passed - sensor is working
            _sensor_connection_state["consecutive_failures"] = 0
            _sensor_connection_state["last_good_reading"] = voltage_mv
            _sensor_connection_state["is_connected"] = True
            return True

        # ⚠️ Check failed - but don't immediately disconnect
        # Require 3 consecutive failures before marking disconnected
        if _sensor_connection_state["consecutive_failures"] >= 3:
            if _sensor_connection_state["is_connected"]:
                logger.warning(
                    f"Sensor marked disconnected after 3 failures. Last good: {_sensor_connection_state['last_good_reading']:.2f}mV, Current: {voltage_mv:.2f}mV")
            _sensor_connection_state["is_connected"] = False
            return False
        else:
            # Still within tolerance - keep previous state
            logger.debug(
                f"Sensor check failed ({_sensor_connection_state['consecutive_failures']}/3), maintaining connected state")
            return _sensor_connection_state["is_connected"]

    except Exception as e:
        logger.error(f"Error checking sensor connection: {e}")
        _sensor_connection_state["consecutive_failures"] += 1
        if _sensor_connection_state["consecutive_failures"] >= 3:
            _sensor_connection_state["is_connected"] = False
            return False
        return _sensor_connection_state["is_connected"]


async def _tick(store: JsonStore, service: CalibrationService, db: aiosqlite.Connection, ws_manager: WSManager):
    """Main background loop - reads all sensors and updates store"""
    while True:
        try:
            state = store.get_all()

            # Read global temperature once
            try:
                temperature = _read_temperature()
                if temperature is None:
                    temperature = 25.0  # Default fallback if all sensors failed
            except Exception as e:
                # _read_temperature handles its own logging, but catch unexpected errors
                logger.error(f"Unexpected error reading temperature: {e}")
                temperature = 25.0

            # Get all active sensors from database (should always be 4)
            cursor = await db.execute("""
                SELECT sensor_id, hardware_port, adc_address, adc_channel
                FROM sensors
                WHERE is_active = TRUE
                ORDER BY sensor_id
            """)
            registered_sensors = await cursor.fetchall()
            
            # Fetch all calibrations in one query (optimization: 1 query instead of 5)
            sensor_ids = [row[0] for row in registered_sensors]
            calibrations_map = {}
            if sensor_ids:
                cursor = await db.execute("""
                    SELECT sensor_id, phCalCoeff, slope_total
                    FROM calibrations
                    WHERE sensor_id IN ({}) AND status = 'completed'
                    ORDER BY sensor_id, timestamp DESC
                """.format(','.join(['?'] * len(sensor_ids))), sensor_ids)
                
                # Group by sensor_id, keeping only the most recent for each
                seen_sensors = set()
                for row in await cursor.fetchall():
                    sensor_id = row[0]
                    if sensor_id not in seen_sensors:
                        calibrations_map[sensor_id] = row
                        seen_sensors.add(sensor_id)

            # Read each sensor
            global _last_logged_states
            for sensor_row in registered_sensors:
                sensor_id = sensor_row[0]
                hardware_port = sensor_row[1]
                adc_address_hex = sensor_row[2]  # e.g., "0x48"
                adc_channel = sensor_row[3]  # e.g., 0, 1, 2, 3

                try:
                    # Parse ADC address
                    adc_address = int(adc_address_hex, 16) if adc_address_hex else 0x48

                    # Read voltage from specific ADC and channel
                    adc = get_real_adc()
                    if not adc.is_available():
                        # Only log if state changed from available to unavailable
                        if _last_logged_states["adc_availability"].get(sensor_id) != False:
                            logger.error(f"ADC not available for sensor {sensor_id}")
                            _last_logged_states["adc_availability"][sensor_id] = False
                        
                        await store.update_sensor_data(sensor_id, {
                            "pH": "0.00",
                            "voltage_mv": 0.0,
                            "temp": str(round(temperature, 1)),
                            "status": "OFFLINE",
                            "connection_status": "offline",
                            "data_source": "adc_error"
                        })
                        continue
                    
                    # Log if ADC became available again
                    if _last_logged_states["adc_availability"].get(sensor_id) == False:
                        logger.info(f"✅ ADC restored for sensor {sensor_id}")
                        _last_logged_states["adc_availability"][sensor_id] = True

                    # Read voltage samples from specific channel
                    ain_samples = read_adc_counts(state, adc_channel, 10)
                    ain_avg = sum(ain_samples) / len(ain_samples) if ain_samples else 0
                    volt = counts_to_volt(ain_avg)
                    voltage_mv = volt * 1000

                    # Check if sensor is connected
                    sensor_connected = _check_sensor_connected(voltage_mv, ain_samples)
                    data_source = "real_sensor" if sensor_connected else "sensor_disconnected"

                    # Get sensor calibration from pre-fetched map (optimization)
                    phCalCoeff = []
                    is_calibrated = False
                    cal_row = calibrations_map.get(sensor_id)
                    
                    if cal_row and cal_row[1]:  # cal_row[1] is phCalCoeff
                        import json
                        try:
                            phCalCoeff = json.loads(cal_row[1])
                            is_calibrated = any(c != 0.0 for c in phCalCoeff)
                        except:
                            phCalCoeff = []
                            is_calibrated = False

                    # Check if this sensor is being calibrated
                    active_sensor_id = await store.get_active_calibration_sensor()
                    calibration_active = (active_sensor_id == sensor_id)

                    # Calculate pH or set status
                    if not sensor_connected:
                        # Sensor disconnected - return 0 values
                        await store.update_sensor_data(sensor_id, {
                            "pH": "0.00",
                            "voltage_mv": 0.0,
                            "temp": str(round(temperature, 1)),
                            "status": "OFFLINE",
                            "connection_status": "offline",
                            "data_source": "sensor_disconnected",
                            "is_calibrated": is_calibrated,
                            "calibration_active": calibration_active
                        })

                    elif calibration_active:
                        # In calibration mode
                        idx = state.get("current_buffer_index", 0)
                        buffer_phs = state.get("bufferValue", [])
                        total_buffers = len(buffer_phs)
                        calibration_step = f"{idx + 1}/{total_buffers}"
                        expected_buffer_ph = buffer_phs[idx] if idx < len(buffer_phs) else None

                        await store.update_sensor_data(sensor_id, {
                            "pH": "CAL",
                            "voltage_mv": round(voltage_mv, 2),
                            "temp": str(round(temperature, 1)),
                            "status": "CALIBRATING",
                            "connection_status": "online",
                            "calibration_active": True,
                            "calibration_step": calibration_step,
                            "expected_buffer_ph": expected_buffer_ph,
                            "data_source": data_source,
                            "is_calibrated": is_calibrated,
                            "phCalCoeff": phCalCoeff
                        })

                    elif is_calibrated:
                        # Normal operation with calibration
                        ph_value = service.engine.voltage_to_ph(voltage_mv, phCalCoeff)
                        ph_display = f"{ph_value:.2f}"
                        
                        # Clear error state if sensor recovered
                        if _last_logged_states["sensor_errors"].get(sensor_id) is not None:
                            logger.info(f"✅ Sensor {sensor_id} recovered and reading normally")
                            _last_logged_states["sensor_errors"][sensor_id] = None

                        await store.update_sensor_data(sensor_id, {
                            "pH": ph_display,
                            "voltage_mv": round(voltage_mv, 2),
                            "temp": str(round(temperature, 1)),
                            "status": "RUN",
                            "connection_status": "connected",
                            "data_source": data_source,
                            "is_calibrated": True,
                            "calibration_active": False,
                            "phCalCoeff": phCalCoeff
                        })

                        # Check alerts for calibrated sensor
                        try:
                            alert_service = AlertService(db)
                            await alert_service.check_thresholds('ph', ph_value, temperature, sensor_id=sensor_id)
                            
                            # Auto-resolve alerts if pH returned to normal
                            resolved_ids = await alert_service.auto_resolve_alerts('ph', ph_value, sensor_id=sensor_id)
                            
                            # Broadcast alert resolution events
                            if resolved_ids:
                                for alert_id in resolved_ids:
                                    alert_data = await alert_service.get_alert_by_id(alert_id)
                                    if alert_data:
                                        await ws_manager.broadcast_alert(alert_data, "alert_resolved")
                                        logger.info(f"Broadcasted alert_resolved for alert {alert_id}")
                        except Exception as e:
                            logger.error(f"Error checking alerts for sensor {sensor_id}: {e}")

                    else:
                        # Not calibrated
                        # Clear error state if sensor recovered
                        if _last_logged_states["sensor_errors"].get(sensor_id) is not None:
                            logger.info(f"✅ Sensor {sensor_id} recovered (not calibrated)")
                            _last_logged_states["sensor_errors"][sensor_id] = None
                        
                        await store.update_sensor_data(sensor_id, {
                            "pH": "NOT_CAL",
                            "voltage_mv": round(voltage_mv, 2),
                            "temp": str(round(temperature, 1)),
                            "status": "NOT_CALIBRATED",
                            "connection_status": "online",
                            "data_source": data_source,
                            "is_calibrated": False,
                            "calibration_active": False,
                            "phCalCoeff": []
                        })

                except Exception as e:
                    error_msg = f"Error reading sensor {sensor_id}: {e}"
                    # Only log if this is a new error or different error
                    if _last_logged_states["sensor_errors"].get(sensor_id) != error_msg:
                        logger.error(error_msg)
                        _last_logged_states["sensor_errors"][sensor_id] = error_msg
                    
                    await store.update_sensor_data(sensor_id, {
                        "pH": "0.00",
                        "voltage_mv": 0.0,
                        "temp": str(round(temperature, 1)),
                        "status": "OFFLINE",
                        "connection_status": "offline",
                        "data_source": "error"
                    })

            # Check temperature alerts (global)
            try:
                alert_service = AlertService(db)
                await alert_service.check_thresholds('temperature', temperature, temperature)
                
                # Auto-resolve temperature alerts if returned to normal
                resolved_ids = await alert_service.auto_resolve_alerts('temperature', temperature)
                
                # Broadcast alert resolution events
                if resolved_ids:
                    for alert_id in resolved_ids:
                        alert_data = await alert_service.get_alert_by_id(alert_id)
                        if alert_data:
                            await ws_manager.broadcast_alert(alert_data, "alert_resolved")
                            logger.info(f"Broadcasted alert_resolved for temperature alert {alert_id}")
            except Exception as e:
                logger.error(f"Error checking temperature alerts: {e}")

        except Exception as e:
            logger.error(f"Error in background tick: {e}", exc_info=True)

        await asyncio.sleep(settings.TICK_INTERVAL_SEC)


async def start_background_task(store: JsonStore, service: CalibrationService, ws_manager: WSManager) -> _BgHandle:
    """Start background task with persistent database connection and WebSocket manager"""
    # Get persistent database connection for background task
    db = await db_instance.get_connection()
    
    # Ensure 4 sensors exist once at startup (not every tick)
    await ensure_four_sensors_exist(db)
    
    async def _tick_with_cleanup():
        try:
            await _tick(store, service, db, ws_manager)
        finally:
            # Return connection to pool when task stops
            await db_instance.return_connection(db)
    
    task = asyncio.create_task(_tick_with_cleanup())
    return _BgHandle(task)


async def stop_background_task(handle: _BgHandle):
    handle.task.cancel()
    try:
        await handle.task
    except asyncio.CancelledError:
        pass


async def ensure_four_sensors_exist(db):
    """Ensure 4 PH sensors (PH-001 to PH-004) always exist in database"""
    try:
        # Check existing sensors
        cursor = await db.execute("""
            SELECT sensor_id FROM sensors WHERE sensor_id LIKE 'PH-%'
            ORDER BY sensor_id
        """)
        existing_sensors = [row[0] for row in await cursor.fetchall()]
        
        # Create missing sensors (PH-001 to PH-004)
        for i in range(1, 5):
            sensor_id = f"PH-{str(i).zfill(3)}"
            
            if sensor_id not in existing_sensors:
                # Calculate hardware port based on sensor index
                sensor_index = i - 1
                adc_index = sensor_index % 5
                channel = sensor_index % 4
                adc_address = f'0x{48 + adc_index:X}'
                hardware_port = f'I2C-{adc_address}-A{channel}'
                device_id = f"EPT{2000 + i}"
                
                # Create sensor in database
                await db.execute("""
                    INSERT INTO sensors (
                        sensor_id, sensor_type, friendly_name, device_id,
                        hardware_port, adc_address, adc_channel,
                        connection_status, is_active
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    sensor_id,
                    'ph',
                    None,
                    device_id,
                    hardware_port,
                    adc_address,
                    channel,
                    'offline',
                    True
                ))
                logger.info(f"✅ Created sensor {sensor_id} in database")
        
        # Deactivate PH-005 if it exists (we only support 4 sensors now)
        if "PH-005" in existing_sensors:
            await db.execute("""
                UPDATE sensors 
                SET is_active = FALSE, connection_status = 'offline'
                WHERE sensor_id = 'PH-005'
            """)
            logger.info("✅ Deactivated PH-005 sensor (only 4 sensors supported)")
        
        await db.commit()
        
    except Exception as e:
        logger.error(f"Error ensuring 4 sensors exist: {e}", exc_info=True)