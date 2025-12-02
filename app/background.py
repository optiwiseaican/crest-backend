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


# Global connection state persistence
_sensor_connection_state = {
    "is_connected": True,  # Start optimistic (assume connected)
    "consecutive_failures": 0,
    "last_good_reading": None,
}


# /backend/app/background.py - UPDATE TEMPERATURE READING
# /backend/app/background.py - REPLACE _read_temperature() function

def _read_temperature() -> float:
    """Read temperature from MAX31865 RTD sensor (fallback to A3 LM35)"""
    try:
        # ✅ TRY MAX31865 FIRST (PT100 RTD)
        from .domain.max31865_reader import get_max31865

        max31865 = get_max31865(rtd_type="PT100", wires=2)
        if max31865.is_available():
            temp_c = max31865.read_temperature()
            if temp_c is not None and 0 < temp_c < 100:  # Sanity check
                logger.info(f"✅ MAX31865 temperature: {temp_c:.3f}°C")  # ✅ Changed to INFO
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
        # ✅ FIXED: Expanded from 10-2000mV to 0-4100mV (your voltage is 2611.8mV)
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
                    "sensors_connected": {"ph": False, "ec": False, "do": False},
                    "data_source": "adc_error"
                })
                await asyncio.sleep(settings.TICK_INTERVAL_SEC)
                continue

            # ✅ Read voltage samples (reduced from 100 to 10 as EMA provides stability)
            ain0_samples = read_adc_counts(state, 0, 10)
            ain0_avg = sum(ain0_samples) / len(ain0_samples) if ain0_samples else 0
            volt = counts_to_volt(ain0_avg)
            voltage_mv = volt * 1000

            # Check connections with new persistence logic
            sensor_connected = _check_sensor_connected(voltage_mv, ain0_samples)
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

            # ---------------------------------------------------------
            # 1. HANDLE SENSOR ERROR / DISCONNECTED
            # ---------------------------------------------------------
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
                        "ain0_samples": ain0_samples[-10:],  # Store last 10 samples
                        "ain0_avg": int(round(ain0_avg)),
                        "volt": round(volt, 6),
                    },
                    "sensors_connected": sensors_connected
                })
                await asyncio.sleep(settings.TICK_INTERVAL_SEC)
                continue

            # ---------------------------------------------------------
            # 2. HANDLE CALIBRATION MODE
            # ---------------------------------------------------------
            if state.get("calibration_active", False):
                idx = state.get("current_buffer_index", 0)
                buffer_phs = state.get("bufferValue", [])
                total_buffers = len(buffer_phs)
                calibration_step = f"{idx + 1}/{total_buffers}"
                expected_buffer_ph = buffer_phs[idx] if idx < len(buffer_phs) else None

                await store.set_many({
                    "pH": "CAL",
                    "voltage_mv": round(voltage_mv, 2),
                    "temp": str(round(temperature, 1)),
                    "status": "CALIBRATING",
                    "calibration_step": calibration_step,
                    "expected_buffer_ph": expected_buffer_ph,
                    "data_source": data_source,
                    "ts": time.time(),
                    "sensors_connected": sensors_connected
                })
                await asyncio.sleep(settings.TICK_INTERVAL_SEC)
                continue

            # ---------------------------------------------------------
            # 3. NORMAL OPERATION (RUN)
            # ---------------------------------------------------------
            coeffs = state.get("phCalCoeff", [])
            is_calibrated = state.get("calibration_completed", False) and any(c != 0.0 for c in coeffs)

            ph_value = 0.0
            ph_display = "NOT_CAL"
            status = "NOT_CALIBRATED"

            if is_calibrated:
                ph_value = service.engine.voltage_to_ph(voltage_mv, coeffs)
                ph_display = f"{ph_value:.2f}"
                status = "RUN"

            await store.set_many({
                "pH": ph_display,
                "voltage_mv": round(voltage_mv, 2),
                "temp": str(round(temperature, 1)),
                "status": status,
                "data_source": data_source,
                "is_calibrated": is_calibrated,
                "last_calibration_timestamp": state.get("last_calibration_timestamp"),
                "ts": time.time(),
                "adc": {
                    "ain0_samples": ain0_samples[-10:],  # Store last 10 samples
                    "ain0_avg": int(round(ain0_avg)),
                    "volt": round(volt, 6),
                },
                "sensors_connected": sensors_connected
            })

            # ---------------------------------------------------------
            # 4. CHECK ALERTS
            # ---------------------------------------------------------
            try:
                db = await db_instance.get_connection()
                alert_service = AlertService(db)

                # Check Temperature (Always)
                await alert_service.check_thresholds('temperature', temperature, temperature)

                # Check pH (Only if calibrated)
                if is_calibrated:
                    await alert_service.check_thresholds('ph', ph_value, temperature)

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