import logging
from typing import List, Dict, Any

logger = logging.getLogger(__name__)

# Import real ADC reader
from .real_adc import get_real_adc, REAL_ADC_AVAILABLE


def read_adc_voltage_mv() -> float:
    """
    Read voltage from ADC in millivolts (EMA filtered, stable)

    Returns:
        Voltage in millivolts
    """
    if not REAL_ADC_AVAILABLE:
        logger.error("Real ADC module not available")
        raise RuntimeError("Real ADC hardware not available")

    adc = get_real_adc()
    if not adc.is_available():
        logger.error("Real ADC not available")
        raise RuntimeError("Real ADC hardware not initialized")

    # ✅ Now uses EMA-filtered reading from real_adc (matches phlive.py)
    voltage = adc.read_ph_voltage_mv()
    if voltage is None:
        logger.error("Real ADC read failed")
        raise RuntimeError("Failed to read from ADC")

    logger.debug(f"Real ADC reading (EMA filtered): {voltage:.2f} mV")
    return voltage


def read_adc_counts(state: Dict[str, Any], channel: int, n_samples: int = 10) -> List[float]:
    """
    Read ADC samples (simplified, reduced from 100 to 10 samples)

    Note: n_samples reduced as EMA filtering in real_adc provides stability
    """
    if not REAL_ADC_AVAILABLE:
        raise RuntimeError("Real ADC hardware not available")

    adc = get_real_adc()
    if not adc.is_available():
        raise RuntimeError("Real ADC hardware not initialized")

    # ✅ Read fewer samples (10 instead of 100) as EMA provides stability
    voltage_samples = adc.read_voltage_samples(n_samples)

    # No need to sort - EMA already provides stable values
    return voltage_samples


def counts_to_volt(avg_counts: float) -> float:
    """
    Convert ADC counts to voltage
    Input: avg_counts is in millivolts (mV)
    Output: voltage in volts (V)
    """
    return avg_counts / 1000.0