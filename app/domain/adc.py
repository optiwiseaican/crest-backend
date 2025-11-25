import logging
from typing import List, Dict, Any

logger = logging.getLogger(__name__)

# Import real ADC reader
from .real_adc import get_real_adc, REAL_ADC_AVAILABLE


def read_adc_voltage_mv() -> float:
    """
    Read voltage from ADC in millivolts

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

    voltage = adc.read_averaged_voltage_mv(n_samples=100)
    if voltage is None:
        logger.error("Real ADC read failed")
        raise RuntimeError("Failed to read from ADC")

    logger.debug(f"Real ADC reading: {voltage:.2f} mV")
    return voltage


def read_adc_counts(state: Dict[str, Any], channel: int, n_samples: int = 100) -> List[int]:
    """Read ADC samples"""
    if not REAL_ADC_AVAILABLE:
        raise RuntimeError("Real ADC hardware not available")

    adc = get_real_adc()
    if not adc.is_available():
        raise RuntimeError("Real ADC hardware not initialized")

    voltage_samples = adc.read_voltage_samples(n_samples)
    samples = [int(v) for v in voltage_samples]

    if samples:
        samples.sort()

    return samples


def counts_to_volt(avg_counts: float) -> float:
    """
    Convert ADC counts to voltage
    Input: avg_counts is in millivolts (mV)
    Output: voltage in volts (V)
    """
    return avg_counts / 1000.0