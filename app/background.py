import asyncio
import time
import logging
from datetime import datetime
from typing import Dict

from .config import settings
from .infrastructure.json_store import JsonStore
from .services.calibration_service import CalibrationService
from .services.sensor_manager import SensorManager
from .services.alert_service import AlertService
from .infrastructure.database import db_instance
from .domain.calibration_engine import CalibrationEngine

logger = logging.getLogger(__name__)


class _BgHandle:
    def __init__(self, task: asyncio.Task):
        self.task = task


def _read_temperature() -> float:
    """Read temperature from MAX31865 RTD sensor (fallback to A3 LM35)"""
    try:
        from .domain.max31865_reader import get_max31865

        max31865 = get_max31865(rtd_type="PT100", wires=2)
        if max31865.is_available():
            temp_c = max31865.read_temperature()
            if temp_c is not None and 0 < temp_c < 100:
                logger.info(f"✅ MAX31865 temperature: {temp_c:.3f}°C")
                return temp_c
            else:
                logger.warning(f"⚠️ MAX31865 returned invalid temp: {temp_c}")
        else:
            logger.warning("⚠️ MAX31865 not available, trying LM35...")

    except Exception as e:
        logger.error(f"❌ Error reading MAX31865: {e}")

    # Fallback to A3 LM35
    try:
        from .domain.real_adc import get_real_adc
        adc = get_real_adc()
        if adc.is_available():
            temp_c = adc.read_temperature_celsius()
            if temp_c is not None:
                logger.info(f"🔄 LM35 temperature: {temp_c:.1f}°C")
                return temp_c
    except Exception as e:
        logger.error(f"Error reading LM35: {e}")

    return 25.0  # Default fallback


async def _tick_multi_sensor(store: JsonStore, sensor_manager: SensorManager):
    """Background loop for multi-sensor reading"""

    engine = CalibrationEngine()

    while True:
        try:
            db = await db_instance.get_connection()

            # 1. Scan hardware for connected sensors
            detected_sensors = await sensor_manager.scan_hardware()

            # 2. Match/create sensors in database
            active_sensors = []
            for detected in detected_sensors:
                sensor = await sensor_manager.match_or_create_sensor(detected, db)
                active_sensors.append(sensor)

            # 3. Read data from each sensor
            sensors_data = {}

            for sensor in active_sensors:
                try:
                    sensor_id = sensor["sensor_id"]
                    hardware_port = sensor["hardware_port"]
                    adc_addr = int(sensor["adc_address"], 16)
                    adc_chan = sensor["adc_channel"]

                    # Read voltage from specific hardware port
                    voltage_mv = sensor_manager._read_voltage(adc_addr, adc_chan)

                    # Read temperature (shared across all sensors)
                    temperature = _read_temperature()

                    # Get sensor-specific calibration
                    cursor = await db.execute("""
                        SELECT phCalCoeff, slope_total, timestamp
                        FROM calibrations
                        WHERE sensor_id = ?
                        ORDER BY timestamp DESC
                        LIMIT 1
                    """, (sensor_id,))
                    cal_row = await cursor.fetchone()

                    # Check if sensor is in calibration mode
                    state = store.get_all()
                    calibration_active = state.get("calibration_active", False)
                    active_sensor_id = state.get("active_sensor_id")

                    is_calibrating = calibration_active and active_sensor_id == sensor_id

                    # Calculate pH if calibrated
                    if cal_row and not is_calibrating:
                        coeffs_str = cal_row["phCalCoeff"]
                        if coeffs_str:
                            import json
                            coeffs = json.loads(coeffs_str) if isinstance(coeffs_str, str) else coeffs_str

                            if coeffs and any(c != 0.0 for c in coeffs):
                                ph_value = engine.voltage_to_ph(voltage_mv, coeffs)
                                ph_display = f"{ph_value:.2f}"
                                status = "RUN"
                                is_calibrated = True
                            else:
                                ph_value = 0.0
                                ph_display = "NOT_CAL"
                                status = "NOT_CALIBRATED"
                                is_calibrated = False
                        else:
                            ph_value = 0.0
                            ph_display = "NOT_CAL"
                            status = "NOT_CALIBRATED"
                            is_calibrated = False
                    elif is_calibrating:
                        ph_display = "CAL"
                        status = "CALIBRATING"
                        is_calibrated = False
                        ph_value = 0.0
                    else:
                        ph_value = 0.0
                        ph_display = "NOT_CAL"
                        status = "NOT_CALIBRATED"
                        is_calibrated = False

                    # Store sensor data
                    sensors_data[sensor_id] = {
                        "sensor_id": sensor_id,
                        "friendly_name": sensor["friendly_name"],
                        "hardware_port": hardware_port,
                        "pH": ph_display,
                        "voltage_mv": round(voltage_mv, 2),
                        "temp": str(round(temperature, 1)),
                        "status": status,
                        "is_calibrated": is_calibrated,
                        "connection_status": "connected",
                        "last_seen": datetime.now().isoformat(),
                        "calibration_active": is_calibrating
                    }

                    # Check alerts if calibrated
                    if is_calibrated and not is_calibrating:
                        try:
                            alert_service = AlertService(db)
                            await alert_service.check_thresholds('ph', ph_value, temperature)
                        except Exception as e:
                            logger.error(f"Error checking alerts for {sensor_id}: {e}")

                except Exception as e:
                    logger.error(f"Error reading sensor {sensor.get('sensor_id', 'unknown')}: {e}")
                    sensors_data[sensor.get('sensor_id', 'unknown')] = {
                        "sensor_id": sensor.get('sensor_id'),
                        "connection_status": "error",
                        "error": str(e)
                    }

            # 4. Update JSON store with all sensors
            await store.set_field("sensors", sensors_data)
            await store.set_field("ts", time.time())

            await db.close()

        except Exception as e:
            logger.error(f"Multi-sensor tick error: {e}", exc_info=True)

        await asyncio.sleep(settings.TICK_INTERVAL_SEC)


def start_background_task(store: JsonStore, service: CalibrationService) -> _BgHandle:
    sensor_manager = SensorManager()
    task = asyncio.create_task(_tick_multi_sensor(store, sensor_manager))
    return _BgHandle(task)


async def stop_background_task(handle: _BgHandle):
    handle.task.cancel()
    try:
        await handle.task
    except asyncio.CancelledError:
        pass