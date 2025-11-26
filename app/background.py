import asyncio, math, time, logging, statistics
from .config import settings
from .infrastructure.json_store import JsonStore
from .services.calibration_service import CalibrationService
from .domain.adc import read_adc_counts, counts_to_volt
from .services.alert_service import AlertService
from .infrastructure.database import db_instance
from .domain.real_adc import get_real_adc

logger = logging.getLogger(__name__)


class _BgHandle:
    def __init__(self, task: asyncio.Task):
        self.task = task


def _read_temperature() -> float:
    """Read temperature from A3 sensor"""
    try:
        adc = get_real_adc()
        if adc.is_available():
            temp_c = adc.read_temperature_celsius()
            if temp_c is not None:
                return temp_c
    except Exception as e:
        logger.error(f"Error reading temperature: {e}")

    raise RuntimeError("Failed to read temperature sensor")


def _check_sensor_connected(voltage_mv: float, voltage_samples: list) -> bool:
    """
    Check if pH sensor is actually connected and responding.

    A connected sensor should:
    1. Have voltage in reasonable range (10-2000mV for pH 0-14)
    2. Have stable readings (not wildly fluctuating)
    3. Not be stuck at 0 or max value
    """
    try:
        # Check 1: Voltage in valid range
        if voltage_mv < 10.0 or voltage_mv > 2000.0:
            logger.warning(f"pH sensor voltage out of range: {voltage_mv:.2f}mV")
            return False

        # Check 2: Have enough samples
        if len(voltage_samples) < 5:
            logger.warning(f"Not enough voltage samples: {len(voltage_samples)}")
            return False

        # Check 3: Check voltage stability (standard deviation)
        if len(voltage_samples) > 1:
            std_dev = statistics.stdev(voltage_samples[-20:])  # Check last 20 samples
            # If voltage varies more than 200mV, sensor might be disconnected or unstable
            if std_dev > 200:
                logger.warning(f"pH sensor voltage too unstable: std_dev={std_dev:.1f}mV")
                return False

        # Check 4: Voltage not stuck at exactly 0
        if voltage_mv < 1.0:
            logger.warning(f"pH sensor voltage near zero: {voltage_mv:.2f}mV")
            return False

        return True

    except Exception as e:
        logger.error(f"Error checking sensor connection: {e}")
        return False


async def _tick(store: JsonStore, service: CalibrationService):
    while True:
        try:
            state = store.get_all()

            adc = get_real_adc()
            if not adc.is_available():
                # ADC chip not initialized
                logger.error("ADC not available")
                await store.set_many({
                    "pH": "ERR",
                    "status": "ADC_ERROR",
                    "sensors_connected": {
                        "ph": False,
                        "ec": False,
                        "do": False
                    },
                    "data_source": "adc_error"
                })
                await asyncio.sleep(settings.TICK_INTERVAL_SEC)
                continue

            # Read voltage samples
            ain0_samples = read_adc_counts(state, 0, 100)
            ain0_avg = sum(ain0_samples) / len(ain0_samples) if ain0_samples else 0
            volt = counts_to_volt(ain0_avg)
            voltage_mv = volt * 1000

            # ✅ Check if pH sensor is actually connected
            sensor_connected = _check_sensor_connected(voltage_mv, ain0_samples)

            if not sensor_connected:
                logger.warning(f"pH sensor disconnected or malfunctioning (voltage: {voltage_mv:.2f}mV)")

            data_source = "real_sensor" if sensor_connected else "sensor_disconnected"

            try:
                temperature = _read_temperature()
            except Exception as e:
                logger.error(f"Temperature read failed: {e}")
                temperature = 25.0  # Default fallback

            sensors_connected = {
                "ph": sensor_connected,
                "ec": False,
                "do": False
            }

            # If sensor disconnected, set error state
            if not sensor_connected:
                await store.set_many({
                    "pH": "ERR",
                    "voltage_mv": round(voltage_mv, 2),
                    "temp": str(round(temperature, 1)),
                    "bat": "3.90",
                    "status": "SENSOR_ERROR",
                    "data_source": data_source,
                    "ts": time.time(),
                    "adc": {
                        "ain0_samples": ain0_samples[-20:],
                        "ain0_avg": int(round(ain0_avg)),
                        "volt": round(volt, 6),
                    },
                    "sensors_connected": sensors_connected
                })
                await asyncio.sleep(settings.TICK_INTERVAL_SEC)
                continue

            # ✅ Sensor is connected - proceed with normal operation
            if state.get("calibration_active", False):
                # CALIBRATION MODE
                idx = state.get("current_buffer_index", 0)
                buffer_phs = state.get("bufferValue", [])
                total_buffers = len(buffer_phs)
                calibration_step = f"{idx + 1}/{total_buffers}" if idx < total_buffers else f"{total_buffers}/{total_buffers}"
                expected_buffer_ph = buffer_phs[idx] if idx < len(buffer_phs) else None

                await store.set_many({
                    "pH": "CAL",
                    "voltage_mv": round(voltage_mv, 2),
                    "temp": str(round(temperature, 1)),
                    "bat": "3.90",
                    "status": "CALIBRATING",
                    "calibration_step": calibration_step,
                    "expected_buffer_ph": expected_buffer_ph,
                    "data_source": data_source,
                    "ts": time.time(),
                    "adc": {
                        "ain0_samples": ain0_samples[-20:],
                        "ain0_avg": int(round(ain0_avg)),
                        "volt": round(volt, 6),
                    },
                    "sensors_connected": sensors_connected
                })
            else:
                # NORMAL MODE
                coeffs = state.get("phCalCoeff", [])
                is_calibrated = state.get("calibration_completed", False) and any(c != 0.0 for c in coeffs)
                last_cal_time = state.get("last_calibration_timestamp", None)

                if not is_calibrated:
                    # NOT CALIBRATED
                    await store.set_many({
                        "pH": "NOT_CAL",
                        "voltage_mv": round(voltage_mv, 2),
                        "temp": str(round(temperature, 1)),
                        "bat": "3.90",
                        "status": "NOT_CALIBRATED",
                        "data_source": data_source,
                        "is_calibrated": False,
                        "last_calibration_timestamp": last_cal_time,
                        "ts": time.time(),
                        "adc": {
                            "ain0_samples": ain0_samples[-20:],
                            "ain0_avg": int(round(ain0_avg)),
                            "volt": round(volt, 6),
                        },
                        "sensors_connected": sensors_connected
                    })
                else:
                    # CALIBRATED - Calculate pH
                    ph_value = service.engine.voltage_to_ph(voltage_mv, coeffs)

                    await store.set_many({
                        "pH": f"{ph_value:.2f}",
                        "voltage_mv": round(voltage_mv, 2),
                        "temp": str(round(temperature, 1)),
                        "bat": "3.90",
                        "status": "RUN",
                        "data_source": data_source,
                        "is_calibrated": True,
                        "last_calibration_timestamp": last_cal_time,
                        "ts": time.time(),
                        "adc": {
                            "ain0_samples": ain0_samples[-20:],
                            "ain0_avg": int(round(ain0_avg)),
                            "volt": round(volt, 6),
                        },
                        "sensors_connected": sensors_connected
                    })

                    # Check alert thresholds
                    try:
                        db = await db_instance.get_connection()
                        alert_service = AlertService(db)

                        await alert_service.check_thresholds('ph', ph_value, temperature)
                        await alert_service.check_thresholds('temperature', temperature, temperature)

                        await db.close()
                    except Exception as e:
                        logger.error(f"Error checking alert thresholds: {e}")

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