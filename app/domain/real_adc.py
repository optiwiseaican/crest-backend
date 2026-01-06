"""
Real ADS1115 ADC Interface for pH Sensor and Temperature.
- A2: pH probe amplifier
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
        logger.info(f"❌ Not on Linux (platform: {sys.platform})")
        return False
    try:
        if not os.path.exists("/dev/i2c-1"):
            logger.warning("❌ /dev/i2c-1 not found - I2C not enabled")
            return False
        arch = os.uname().machine
        is_arm = arch.startswith("arm") or arch in ("aarch64", "arm64")
        logger.info(f"✅ Platform: {sys.platform}, Arch: {arch}, Is ARM: {is_arm}")
        logger.info(f"✅ Python: {sys.executable}")
        logger.info(f"✅ Python version: {sys.version}")
        return is_arm
    except Exception as e:
        logger.error(f"❌ Platform check failed: {e}")
        return False

REAL_ADC_AVAILABLE = False
_board = _busio = _ADS = _AnalogIn = None

if _is_pi_like_linux():
    try:
        logger.info("=" * 60)
        logger.info("ATTEMPTING TO LOAD ADS1115 LIBRARIES")
        logger.info("=" * 60)

        logger.info("Step 1/4: Importing 'board' module...")
        import board as _board
        logger.info("✅ SUCCESS: board module imported")

        logger.info("Step 2/4: Importing 'busio' module...")
        import busio as _busio
        logger.info("✅ SUCCESS: busio module imported")

        logger.info("Step 3/4: Importing 'adafruit_ads1x15.ads1115'...")
        import adafruit_ads1x15.ads1115 as _ADS
        logger.info("✅ SUCCESS: ADS1115 module imported")

        logger.info("Step 4/4: Importing 'AnalogIn'...")
        from adafruit_ads1x15.analog_in import AnalogIn as _AnalogIn
        logger.info("✅ SUCCESS: AnalogIn imported")

        REAL_ADC_AVAILABLE = True
        logger.info("=" * 60)
        logger.info("✅✅✅ ALL LIBRARIES LOADED SUCCESSFULLY ✅✅✅")
        logger.info("=" * 60)
    except ImportError as e:
        logger.error("=" * 60)
        logger.error(f"❌ IMPORT ERROR: {e}")
        logger.error(f"   Python executable: {sys.executable}")
        logger.error(f"   Python path: {sys.path}")
        logger.error("=" * 60)
        logger.error("   SOLUTION: Run these commands:")
        logger.error("   sudo pip3 install --break-system-packages adafruit-blinka")
        logger.error("   sudo pip3 install --break-system-packages adafruit-circuitpython-ads1x15")
        logger.error("=" * 60)
        REAL_ADC_AVAILABLE = False
    except Exception as e:
        logger.error(f"❌ Unexpected error loading hardware libs: {e}", exc_info=True)
        REAL_ADC_AVAILABLE = False
else:
    REAL_ADC_AVAILABLE = False
    logger.info("Running on non-Pi platform; real ADC disabled.")

class RealADCReader:
    """Interface to ADS1115 ADC for reading pH electrode voltage and temperature.
    
    PERFORMANCE OPTIMIZATION: Uses lazy initialization to defer expensive I2C setup
    until first sensor read, reducing startup time by 1-2 seconds on Raspberry Pi.
    """
    def __init__(self):
        self._initialized = False
        self._initialization_attempted = False
        self.adc = None
        self.ph_channel = None
        self.temp_channel = None

        self._ema_ph_voltage = None
        self._ema_alpha = 0.1
        
        # Don't initialize hardware here - defer until first use
        if not REAL_ADC_AVAILABLE:
            logger.warning("ADS1115 hardware libraries not available")
    
    def _ensure_initialized(self):
        """Lazy initialization - only initialize hardware on first use"""
        if self._initialized or self._initialization_attempted:
            return
        
        self._initialization_attempted = True
        
        if not REAL_ADC_AVAILABLE:
            return

        try:
            logger.info("🔧 Lazy initializing I2C bus (first sensor read)...")
            i2c = _busio.I2C(_board.SCL, _board.SDA)
            logger.info("✅ I2C bus initialized")

            logger.info("🔧 Initializing ADS1115 chip...")
            self.adc = _ADS.ADS1115(i2c)
            self.adc.gain = 1
            self.adc.data_rate = 16
            logger.info("✅ ADS1115 chip initialized (gain=1, rate=16 SPS)")

            logger.info("🔧 Setting up pH channel (A2)...")
            self.ph_channel = _AnalogIn(self.adc, 2)
            logger.info("✅ pH channel (A2) ready")

            logger.info("🔧 Setting up temperature channel (A3)...")
            self.temp_channel = _AnalogIn(self.adc, 3)
            logger.info("✅ Temperature channel (A3) ready")

            self._initialized = True
            logger.info("=" * 60)
            logger.info("✅✅✅ ADS1115 FULLY INITIALIZED (LAZY) ✅✅✅")
            logger.info("       pH sensor: Channel A2")
            logger.info("       Temperature: Channel A3")
            logger.info("       Gain: ±4.096V, Data rate: 16 SPS")
            logger.info("=" * 60)
        except Exception as e:
            logger.error("=" * 60)
            logger.error(f"❌ FAILED TO INITIALIZE ADS1115: {e}")
            logger.error("=" * 60)
            logger.error("   Possible causes:")
            logger.error("   1. ADS1115 not connected to I2C")
            logger.error("   2. Wrong I2C address (should be 0x48)")
            logger.error("   3. I2C not enabled (run: sudo raspi-config)")
            logger.error("   4. Permissions issue (add user to i2c group)")
            logger.error("=" * 60)
            logger.error("   Run diagnostic: i2cdetect -y 1")
            logger.error("=" * 60)
            self._initialized = False

    def is_available(self) -> bool:
        return bool(self._initialized)

    def read_ph_voltage_mv(self) -> Optional[float]:
        """Read pH voltage with EMA smoothing"""
        self._ensure_initialized()  # Lazy init on first read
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
            logger.error(f"Error reading pH voltage: {e}")
            return None

    def read_temperature_voltage_mv(self) -> Optional[float]:
        self._ensure_initialized()  # Lazy init on first read
        if not (self._initialized and self.temp_channel):
            return None
        try:
            return float(self.temp_channel.voltage) * 1000.0
        except Exception as e:
            logger.error(f"Error reading temperature voltage: {e}")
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
            logger.error(f"pH status check failed: {e}")
        try:
            if self.read_temperature_voltage_mv() is not None:
                status["temperature"] = True
        except Exception as e:
            logger.error(f"Temp status check failed: {e}")
        return status

_real_adc_instance: Optional[RealADCReader] = None

def get_real_adc() -> RealADCReader:
    global _real_adc_instance
    if _real_adc_instance is None:
        _real_adc_instance = RealADCReader()
    return _real_adc_instance

ADS1115_AVAILABLE = REAL_ADC_AVAILABLE