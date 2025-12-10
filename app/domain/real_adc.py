"""
Real ADS1115 ADC Interface for pH Sensor and Temperature.
- A2: pH probe amplifier (CORRECTED from A0)
- A3: Temperature sensor
"""

from __future__ import annotations
import logging
import os
import sys
from typing import Optional, Dict, List

logger = logging.getLogger(__name__)

def _is_pi_like_linux() -> bool:
    """Heuristic: Only use hardware stack on Linux + I2C device present + ARM/ARM64."""
    if sys.platform != "linux":
        return False
    try:
        if not os.path.exists("/dev/i2c-1"):
            return False
        arch = os.uname().machine
        return arch.startswith("arm") or arch in ("aarch64", "arm64")
    except Exception:
        return False

REAL_ADC_AVAILABLE = False
_board = _busio = _ADS = _AnalogIn = None

if _is_pi_like_linux():
    try:
        import board as _board
        import busio as _busio
        import adafruit_ads1x15.ads1115 as _ADS
        from adafruit_ads1x15.analog_in import AnalogIn as _AnalogIn
        REAL_ADC_AVAILABLE = True
        logger.info("✅ ADS1115 libraries loaded successfully")
    except Exception as e:
        logger.warning("Hardware libs present but failed to load: %s", e)
        REAL_ADC_AVAILABLE = False
else:
    REAL_ADC_AVAILABLE = False
    logger.info("Running on non-Pi platform; real ADC disabled.")

class RealADCReader:
    """Interface to ADS1115 ADC for reading pH electrode voltage and temperature."""
    def __init__(self):
        self._initialized = False
        self.adc = None
        self.ph_channel = None   # A2 for pH probe (CORRECTED)
        self.temp_channel = None # A3 for temperature

        self._ema_ph_voltage = None
        self._ema_alpha = 0.1

        if not REAL_ADC_AVAILABLE:
            logger.warning("ADS1115 hardware not available on this platform.")
            return

        try:
            i2c = _busio.I2C(_board.SCL, _board.SDA)
            self.adc = _ADS.ADS1115(i2c)

            self.adc.gain = 1
            self.adc.data_rate = 16

            # ✅ CRITICAL FIX: Use A2 (pin 2) for pH, not A0
            self.ph_channel = _AnalogIn(self.adc, 2)    # A2 for pH
            self.temp_channel = _AnalogIn(self.adc, 3)  # A3 for temperature

            self._initialized = True
            logger.info("✅ ADS1115 initialized (pH=A2, Temp=A3, gain=1, data_rate=16)")
        except Exception as e:
            logger.error("❌ Failed to initialize ADS1115: %s", e)
            self._initialized = False

    def is_available(self) -> bool:
        return bool(self._initialized)

    def read_ph_voltage_mv(self) -> Optional[float]:
        """Read pH voltage with EMA smoothing"""
        if not (self._initialized and self.ph_channel):
            return None
        try:
            import time

            SAMPLES = 10
            total = 0.0
            for _ in range(SAMPLES):
                total += self.ph_channel.voltage
                time.sleep(0.005)

            avg_voltage = (total / SAMPLES) * 1000.0

            if self._ema_ph_voltage is None:
                self._ema_ph_voltage = avg_voltage
            else:
                self._ema_ph_voltage = (self._ema_alpha * avg_voltage +
                                       (1 - self._ema_alpha) * self._ema_ph_voltage)

            return self._ema_ph_voltage

        except Exception as e:
            logger.error("Error reading pH voltage: %s", e)
            return None

    def read_temperature_voltage_mv(self) -> Optional[float]:
        if not (self._initialized and self.temp_channel):
            return None
        try:
            return float(self.temp_channel.voltage) * 1000.0
        except Exception as e:
            logger.error("Error reading temperature voltage: %s", e)
            return None

    def read_temperature_celsius(self) -> Optional[float]:
        mv = self.read_temperature_voltage_mv()
        return None if mv is None else (mv / 10.0)

    def read_voltage_mv(self) -> Optional[float]:
        return self.read_ph_voltage_mv()

    def read_voltage_samples(self, n_samples: int = 10) -> List[float]:
        out: List[float] = []
        for _ in range(n_samples):
            v = self.read_ph_voltage_mv()
            if v is not None:
                out.append(v)
        return out

    def read_averaged_voltage_mv(self, n_samples: int = 10) -> Optional[float]:
        samples = self.read_voltage_samples(n_samples)
        if not samples:
            return None
        return sum(samples) / len(samples)

    def get_sensor_status(self) -> Dict[str, bool]:
        status = {
            "ph": False,
            "temperature": False,
            "adc_initialized": self._initialized,
        }
        if not self._initialized:
            return status
        try:
            if self.read_ph_voltage_mv() is not None:
                status["ph"] = True
        except Exception as e:
            logger.error("pH status check failed: %s", e)
        try:
            if self.read_temperature_voltage_mv() is not None:
                status["temperature"] = True
        except Exception as e:
            logger.error("Temp status check failed: %s", e)
        return status

_real_adc_instance: Optional[RealADCReader] = None

def get_real_adc() -> RealADCReader:
    global _real_adc_instance
    if _real_adc_instance is None:
        _real_adc_instance = RealADCReader()
    return _real_adc_instance

ADS1115_AVAILABLE = REAL_ADC_AVAILABLE