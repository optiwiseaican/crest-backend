import asyncio, math, time, random, logging
from .config import settings
from .infrastructure.json_store import JsonStore
from .services.calibration_service import CalibrationService
from .domain.adc import read_adc_counts, counts_to_volt

logger = logging.getLogger(__name__)


class _BgHandle:
    def __init__(self, task: asyncio.Task):
        self.task = task


def _check_real_sensor_available(use_dummy: bool) -> bool:
    if use_dummy:
        return False

    try:
        from .domain.real_adc import get_real_adc, REAL_ADC_AVAILABLE
        if not REAL_ADC_AVAILABLE:
            return False
        adc = get_real_adc()
        return adc.is_available()
    except:
        return False


def _read_temperature(use_dummy: bool) -> float:
    """Read temperature from A3 sensor"""
    if use_dummy:
        return 25.0
    
    try:
        from .domain.real_adc import get_real_adc
        adc = get_real_adc()
        if adc.is_available():
            temp_c = adc.read_temperature_celsius()
            if temp_c is not None:
                return temp_c
    except Exception as e:
        logger.error(f"Error reading temperature: {e}")
    return 25.0  # Fallback


"""
Updated background.py with alert checking integration
Add this import and code to your existing background.py
"""

# Add this import at the top
from .services.alert_service import AlertService
from .infrastructure.database import db_instance

# Update the _tick function to include alert checking

async def _tick(store: JsonStore, service: CalibrationService):
    while True:
        try:
            state = store.get_all()
            use_dummy = state.get("use_dummy_data", True)

            real_sensor_available = _check_real_sensor_available(use_dummy)

            if use_dummy:
                data_source = "dummy"
                sensor_connected = True
            else:
                if real_sensor_available:
                    data_source = "real_sensor"
                    sensor_connected = True
                else:
                    data_source = "fallback_dummy"
                    sensor_connected = False

            ain0_samples = read_adc_counts(state, 0, 100, use_dummy=use_dummy)
            ain0_avg = sum(ain0_samples) / len(ain0_samples) if ain0_samples else 0
            volt = counts_to_volt(ain0_avg)
            voltage_mv = volt * 1000

            # Read temperature from sensor
            temperature = _read_temperature(use_dummy)

            sensors_connected = {
                "ph": sensor_connected,
                "ec": False,
                "do": False
            }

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

                    # ============================================
                    # ✅ NEW: CHECK ALERT THRESHOLDS
                    # ============================================
                    try:
                        # Get database connection
                        db = await db_instance.get_connection()
                        alert_service = AlertService(db)

                        # Check pH threshold
                        await alert_service.check_thresholds('ph', ph_value, temperature)

                        # Check temperature threshold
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