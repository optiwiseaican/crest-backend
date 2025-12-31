import asyncio, math, time, logging, statistics
from .config import settings
from .infrastructure.json_store import JsonStore
from .services.calibration_service import CalibrationService
from .domain.adc import read_adc_counts, counts_to_volt
from .services.alert_service import AlertService
from .infrastructure.database import db_instance
from .domain.real_adc import get_real_adc, REAL_ADC_AVAILABLE
from .services.dummy_sensor_service import get_dummy_sensor_service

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


def _read_temperature() -> float:
    """Read temperature from MAX31865 RTD sensor (fallback to A3 LM35)"""
    try:
        # ✅ TRY MAX31865 FIRST (PT100 RTD)
        from .domain.max31865_reader import get_max31865

        max31865 = get_max31865(rtd_type="PT100", wires=2)
        if max31865.is_available():
            temp_c = max31865.read_temperature()
            if temp_c is not None and 0 < temp_c < 100:  # Sanity check
                logger.info(f"✅ MAX31865 temperature: {temp_c:.3f}°C")
                return temp_c
            else:
                logger.warning(f"⚠️ MAX31865 returned invalid temp: {temp_c}")
        else:
            logger.warning("⚠️ MAX31865 not available, trying LM35...")

    except Exception as e:
        logger.error(f"❌ Error reading MAX31865: {e}")

    # FALLBACK TO A3 LM35 SENSOR
    try:
        adc = get_real_adc()
        if adc.is_available():
            temp_c = adc.read_temperature_celsius()
            if temp_c is not None:
                logger.info(f"🔄 LM35 temperature: {temp_c:.1f}°C")
                return temp_c
    except Exception as e:
        logger.error(f"Error reading LM35: {e}")

    raise RuntimeError("Failed to read any temperature sensor")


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


async def _tick(store: JsonStore, service: CalibrationService):
    """Main background loop - reads all sensors and updates store"""
    while True:
        try:
            state = store.get_all()

            # Get database connection for sensor lookup
            db = await db_instance.get_connection()

            # Read global temperature once
            try:
                temperature = _read_temperature()
            except Exception as e:
                logger.error(f"Temperature read failed: {e}")
                temperature = 25.0  # Default fallback

            # Get all active sensors from database
            cursor = await db.execute("""
                SELECT sensor_id, hardware_port, adc_address, adc_channel
                FROM sensors
                WHERE is_active = TRUE
                ORDER BY sensor_id
            """)
            registered_sensors = await cursor.fetchall()

            # Check if we should use dummy sensors
            dummy_service = get_dummy_sensor_service()
            use_dummy = dummy_service.should_use_dummy_mode(
                len(registered_sensors),
                force_dummy=settings.FORCE_DUMMY_MODE
            )

            if use_dummy:
                # Generate dummy sensor data
                await _update_dummy_sensors(store, dummy_service, db)
                await db.close()
                await asyncio.sleep(settings.TICK_INTERVAL_SEC)
                continue

            if not registered_sensors:
                logger.debug("No sensors registered in database")
                await db.close()
                await asyncio.sleep(settings.TICK_INTERVAL_SEC)
                continue

            # Read each sensor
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
                        logger.error(f"ADC not available for sensor {sensor_id}")
                        await store.update_sensor_data(sensor_id, {
                            "status": "ADC_ERROR",
                            "connection_status": "disconnected",
                            "data_source": "adc_error"
                        })
                        continue

                    # Read voltage samples from specific channel
                    ain_samples = read_adc_counts(state, adc_channel, 10)
                    ain_avg = sum(ain_samples) / len(ain_samples) if ain_samples else 0
                    volt = counts_to_volt(ain_avg)
                    voltage_mv = volt * 1000

                    # Check if sensor is connected
                    sensor_connected = _check_sensor_connected(voltage_mv, ain_samples)
                    data_source = "real_sensor" if sensor_connected else "sensor_disconnected"

                    # Get sensor calibration from database
                    cursor = await db.execute("""
                        SELECT phCalCoeff, slope_total
                        FROM calibrations
                        WHERE sensor_id = ? AND status = 'completed'
                        ORDER BY timestamp DESC
                        LIMIT 1
                    """, (sensor_id,))
                    cal_row = await cursor.fetchone()

                    phCalCoeff = []
                    is_calibrated = False

                    if cal_row and cal_row[0]:
                        import json
                        try:
                            phCalCoeff = json.loads(cal_row[0])
                            is_calibrated = any(c != 0.0 for c in phCalCoeff)
                        except:
                            phCalCoeff = []
                            is_calibrated = False

                    # Check if this sensor is being calibrated
                    active_sensor_id = await store.get_active_calibration_sensor()
                    calibration_active = (active_sensor_id == sensor_id)

                    # Calculate pH or set status
                    if not sensor_connected:
                        # Sensor disconnected
                        await store.update_sensor_data(sensor_id, {
                            "pH": "ERR",
                            "voltage_mv": round(voltage_mv, 2),
                            "temp": str(round(temperature, 1)),
                            "status": "SENSOR_ERROR",
                            "connection_status": "disconnected",
                            "data_source": data_source,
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
                            "connection_status": "connected",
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
                            await alert_service.check_thresholds('ph', ph_value, temperature)
                        except Exception as e:
                            logger.error(f"Error checking alerts for sensor {sensor_id}: {e}")

                    else:
                        # Not calibrated
                        await store.update_sensor_data(sensor_id, {
                            "pH": "NOT_CAL",
                            "voltage_mv": round(voltage_mv, 2),
                            "temp": str(round(temperature, 1)),
                            "status": "NOT_CALIBRATED",
                            "connection_status": "connected",
                            "data_source": data_source,
                            "is_calibrated": False,
                            "calibration_active": False,
                            "phCalCoeff": []
                        })

                except Exception as e:
                    logger.error(f"Error reading sensor {sensor_id}: {e}")
                    await store.update_sensor_data(sensor_id, {
                        "status": "ERROR",
                        "connection_status": "error",
                        "data_source": "error"
                    })

            # Check temperature alerts (global)
            try:
                alert_service = AlertService(db)
                await alert_service.check_thresholds('temperature', temperature, temperature)
            except Exception as e:
                logger.error(f"Error checking temperature alerts: {e}")

            await db.close()

        except Exception as e:
            logger.error(f"Error in background tick: {e}", exc_info=True)

        await asyncio.sleep(settings.TICK_INTERVAL_SEC)


def start_background_task(store: JsonStore, service: CalibrationService) -> _BgHandle:
    task = asyncio.create_task(_tick(store, service))
    return _BgHandle(task)


async def stop_background_task(handle: _BgHandle):
    handle.task.cancel()
    try:
        await handle.task
    except asyncio.CancelledError:
        pass


async def _update_dummy_sensors(store: JsonStore, dummy_service, db):
    """Update dummy sensor data in store - each sensor has separate data"""
    try:
        # Get existing dummy sensors or create new ones
        existing_sensors = await store.get_all_sensors()
        
        # Filter to only dummy sensors
        dummy_sensor_ids = [sid for sid in existing_sensors.keys() 
                          if existing_sensors[sid].get('data_source') == 'dummy_sensor']
        
        # If no dummy sensors exist, create them
        if not dummy_sensor_ids:
            dummy_sensor_ids = dummy_service.generate_dummy_sensor_ids(count=settings.DUMMY_SENSOR_COUNT)
            
            # Create dummy sensors in database if they don't exist
            for sensor_id in dummy_sensor_ids:
                cursor = await db.execute("""
                    SELECT sensor_id FROM sensors WHERE sensor_id = ?
                """, (sensor_id,))
                if not await cursor.fetchone():
                    # Calculate hardware port based on sensor index
                    sensor_index = int(sensor_id.split("-")[1]) - 1
                    adc_index = sensor_index % 5
                    channel = sensor_index % 4
                    adc_address = f'0x{48 + adc_index:X}'
                    hardware_port = f'I2C-{adc_address}-A{channel}'
                    
                    # Generate unique device_id for each sensor
                    sensor_index = int(sensor_id.split("-")[1])
                    device_id = f"EPT{2000 + sensor_index}"
                    
                    # Create sensor in database with unique device_id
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
                        device_id,  # Unique device_id per sensor
                        hardware_port,
                        adc_address,
                        channel,
                        'connected',
                        True
                    ))
            await db.commit()
            logger.info(f"✅ Created {len(dummy_sensor_ids)} dummy sensors in database")
        
        # Generate/update dummy sensor data - EACH SENSOR HAS SEPARATE DATA
        for sensor_id in dummy_sensor_ids:
            sensor_data = dummy_service.generate_sensor_data(sensor_id)
            
            # Update in store with sensor-specific data
            await store.update_sensor_data(sensor_id, {
                "pH": sensor_data['pH'],
                "temp": sensor_data['temp'],
                "voltage_mv": sensor_data['voltage_mv'],
                "status": sensor_data['status'],
                "connection_status": sensor_data['connection_status'],
                "is_calibrated": sensor_data['is_calibrated'],
                "calibration_active": sensor_data['calibration_active'],
                "phCalCoeff": sensor_data['phCalCoeff'],
                "data_source": sensor_data['data_source'],
            })
        
        # Update global temperature (use average of dummy sensor temps)
        if dummy_sensor_ids:
            temps = [float(dummy_service.generate_sensor_data(sid)['temp']) 
                    for sid in dummy_sensor_ids]
            avg_temp = sum(temps) / len(temps) if temps else 25.0
            await store.set_field("temp", f"{avg_temp:.1f}")
        
        logger.debug(f"Updated {len(dummy_sensor_ids)} dummy sensors with separate data")
        
    except Exception as e:
        logger.error(f"Error updating dummy sensors: {e}", exc_info=True)