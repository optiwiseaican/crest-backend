"""
Real ADS1115 ADC Interface for pH Sensor and Temperature.
- A2: pH probe amplifier
- A3: Temperature sensor

This module is OS-aware:
- On Raspberry Pi/Linux with I²C available, it uses the real ADS1115.
- On other platforms (e.g., macOS), it loads without importing Pi-only libs
  and simply reports hardware unavailable (no crashes).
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
        # I2C device is the best quick check
        if not os.path.exists("/dev/i2c-1"):
            return False
        arch = os.uname().machine  # e.g., armv7l, aarch64
        return arch.startswith("arm") or arch in ("aarch64", "arm64")
    except Exception:
        return False

# Gate hardware imports strictly by OS/hardware availability
REAL_ADC_AVAILABLE = False
_board = _busio = _ADS = _AnalogIn = None

if _is_pi_like_linux():
    try:
        import board as _board
        import busio as _busio
        import adafruit_ads1x15.ads1115 as _ADS
        from adafruit_ads1x15.analog_in import AnalogIn as _AnalogIn
        REAL_ADC_AVAILABLE = True
    except Exception as e:
        logger.warning("Hardware libs present but failed to load: %s", e)
        REAL_ADC_AVAILABLE = False
else:
    # Intentionally do not import Pi-only libs on non-Pi platforms
    REAL_ADC_AVAILABLE = False
    logger.info("Running on non-Pi platform; real ADC disabled.")

class RealADCReader:
    """Interface to ADS1115 ADC for reading pH electrode voltage and temperature."""
    def __init__(self):
        self._initialized = False
        self.adc = None
        self.ph_channel = None   # A2 for pH probe
        self.temp_channel = None # A3 for temperature

        if not REAL_ADC_AVAILABLE:
            logger.warning("ADS1115 hardware not available on this platform.")
            return

        try:
            # Initialize I2C
            i2c = _busio.I2C(_board.SCL, _board.SDA)
            # ADS1115 default address 0x48
            self.adc = _ADS.ADS1115(i2c)
            # Gain = 1 => ±4.096 V
            self.adc.gain = 1

            # Use official constants if present
            ch_p2 = getattr(_ADS, "P2", 2)
            ch_p3 = getattr(_ADS, "P3", 3)

            self.ph_channel = _AnalogIn(self.adc, ch_p2)   # A2
            self.temp_channel = _AnalogIn(self.adc, ch_p3) # A3

            self._initialized = True
            logger.info("✅ ADS1115 initialized (pH=A2, Temp=A3)")
        except Exception as e:
            logger.error("❌ Failed to initialize ADS1115: %s", e)
            self._initialized = False

    def is_available(self) -> bool:
        return bool(self._initialized)

    def read_ph_voltage_mv(self) -> Optional[float]:
        if not (self._initialized and self.ph_channel):
            return None
        try:
            return float(self.ph_channel.voltage) * 1000.0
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
        # LM35: 10 mV / °C
        mv = self.read_temperature_voltage_mv()
        return None if mv is None else (mv / 10.0)

    # Backward compatibility
    def read_voltage_mv(self) -> Optional[float]:
        return self.read_ph_voltage_mv()

    def read_voltage_samples(self, n_samples: int = 100) -> List[float]:
        out: List[float] = []
        for _ in range(n_samples):
            v = self.read_ph_voltage_mv()
            if v is not None:
                out.append(v)
        return out

    def read_averaged_voltage_mv(self, n_samples: int = 100) -> Optional[float]:
        samples = self.read_voltage_samples(n_samples)
        if not samples:
            return None
        samples.sort()
        trim = len(samples) // 10
        if trim:
            samples = samples[trim:-trim]
        return sum(samples) / len(samples) if samples else None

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

# Global singleton
_real_adc_instance: Optional[RealADCReader] = None

def get_real_adc() -> RealADCReader:
    global _real_adc_instance
    if _real_adc_instance is None:
        _real_adc_instance = RealADCReader()
    return _real_adc_instance

# Backward-compat export
ADS1115_AVAILABLE = REAL_ADC_AVAILABLE
