import random
from typing import List, Dict, Any, Optional
import logging

logger = logging.getLogger(__name__)

# Import real ADC reader
try:
    from .real_adc import get_real_adc, REAL_ADC_AVAILABLE

    REAL_ADC_AVAILABLE = True
except ImportError:
    REAL_ADC_AVAILABLE = False
    logger.warning("Real ADC module not available")


def read_adc_voltage_mv(use_dummy: bool = True) -> float:
    """
    Read voltage from ADC in millivolts

    Args:
        use_dummy: If True, use dummy data. If False, read from real ADS1115

    Returns:
        Voltage in millivolts
    """
    if not use_dummy and REAL_ADC_AVAILABLE:
        # Try to read from real sensor
        adc = get_real_adc()
        if adc.is_available():
            voltage = adc.read_averaged_voltage_mv(n_samples=100)
            if voltage is not None:
                logger.debug(f"Real ADC reading: {voltage:.2f} mV")
                return voltage
            else:
                logger.warning("Real ADC read failed, falling back to dummy")
        else:
            logger.warning("Real ADC not available, using dummy")

    # Fallback to dummy data
    # Generate random voltage in typical pH electrode range (-200 to +200 mV)
    return random.uniform(-200.0, 200.0)


def read_adc_counts(state: Dict[str, Any], channel: int, n_samples: int = 100, use_dummy: bool = True) -> List[int]:
    samples: List[int] = []

    if state.get("calibration_active", False):
        # During calibration, read REAL values (no fake stabilization)
        if use_dummy:
            # Dummy mode: generate realistic varying samples around a stable base
            # For pH readings, generate voltages between -200 and +200 mV
            base = random.randint(-150, 150)  # Base voltage
            for _ in range(n_samples):
                # Add small noise (±5 mV) for realistic readings
                samples.append(base + random.randint(-5, 5))
        else:
            # Real sensor mode: read actual samples
            if REAL_ADC_AVAILABLE:
                adc = get_real_adc()
                if adc.is_available():
                    voltage_samples = adc.read_voltage_samples(n_samples)
                    # ✅ FIXED: read_voltage_samples already returns mV, don't convert
                    samples = [int(v) for v in voltage_samples]  # Already in mV
                else:
                    logger.warning("Sensor not available, using dummy")
                    base = random.randint(-150, 150)
                    for _ in range(n_samples):
                        samples.append(base + random.randint(-5, 5))
            else:
                base = random.randint(-150, 150)
                for _ in range(n_samples):
                    samples.append(base + random.randint(-5, 5))
    else:
        # Normal operation mode
        if use_dummy:
            base = random.randint(-20, 20)
            for _ in range(n_samples):
                samples.append(base + random.randint(-10, 10))
        else:
            if REAL_ADC_AVAILABLE:
                adc = get_real_adc()
                if adc.is_available():
                    voltage_samples = adc.read_voltage_samples(n_samples)
                    # ✅ FIXED: read_voltage_samples already returns mV, don't convert
                    samples = [int(v) for v in voltage_samples]  # Already in mV
                else:
                    logger.warning("Sensor not available, using dummy")
                    base = random.randint(-20, 20)
                    for _ in range(n_samples):
                        samples.append(base + random.randint(-10, 10))
            else:
                base = random.randint(-20, 20)
                for _ in range(n_samples):
                    samples.append(base + random.randint(-10, 10))

    if samples:
        samples.sort()

    return samples


def counts_to_volt(avg_counts: float) -> float:
    """
    Convert ADC counts to voltage

    ✅ FIXED: Now properly converts mV counts to volts
    - Input: avg_counts is in millivolts (mV)
    - Output: voltage in volts (V)
    """
    # Since our counts are already in mV, just convert to V
    return avg_counts / 1000.0  # mV to V