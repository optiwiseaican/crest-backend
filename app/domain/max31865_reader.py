# /backend/app/domain/max31865_reader.py - NEW FILE
"""
MAX31865 RTD Temperature Sensor Reader
Supports PT100 and PT1000 RTD sensors via SPI interface

Pin Configuration:
- SCL (SCLK) - GPIO 11 (Pin 23)
- SDO (MISO) - GPIO 9  (Pin 21)
- SDI (MOSI) - GPIO 10 (Pin 19)
- CS         - GPIO 22 (Pin 15)
"""

import logging
import sys
import os
from typing import Optional

logger = logging.getLogger(__name__)


def _is_pi_like_linux() -> bool:
    """Check if running on Raspberry Pi"""
    if sys.platform != "linux":
        return False
    try:
        arch = os.uname().machine
        return arch.startswith("arm") or arch in ("aarch64", "arm64")
    except Exception:
        return False


# Gate hardware imports
MAX31865_AVAILABLE = False
_board = _busio = _digitalio = _adafruit_max31865 = None

if _is_pi_like_linux():
    try:
        import board as _board
        import busio as _busio
        import digitalio as _digitalio
        import adafruit_max31865 as _adafruit_max31865

        MAX31865_AVAILABLE = True
    except Exception as e:
        logger.warning(f"MAX31865 hardware libs failed to load: {e}")
        MAX31865_AVAILABLE = False
else:
    MAX31865_AVAILABLE = False
    logger.info("Running on non-Pi platform; MAX31865 disabled.")


class MAX31865Reader:
    """Interface to MAX31865 RTD Temperature Sensor"""

    def __init__(self,
                 rtd_type: str = "PT100",  # "PT100" or "PT1000"
                 wires: int = 2):  # 2, 3, or 4 wire
        self._initialized = False
        self.sensor = None

        if not MAX31865_AVAILABLE:
            logger.warning("MAX31865 hardware not available on this platform.")
            return

        try:
            # Initialize SPI with custom pins
            spi = _busio.SPI(clock=_board.D11, MOSI=_board.D10, MISO=_board.D9)

            # Define CS pin on GPIO 22
            cs = _digitalio.DigitalInOut(_board.D22)

            # Configure based on RTD type
            if rtd_type.upper() == "PT1000":
                rtd_nominal = 1000.0
                ref_resistor = 4300.0
            else:  # PT100
                rtd_nominal = 100.0
                ref_resistor = 430.0

            # Create MAX31865 sensor object
            self.sensor = _adafruit_max31865.MAX31865(
                spi,
                cs,
                rtd_nominal=rtd_nominal,
                ref_resistor=ref_resistor,
                wires=wires
            )

            self._initialized = True
            logger.info(f"✅ MAX31865 initialized ({rtd_type}, {wires}-wire, Ref={ref_resistor}Ω)")

        except Exception as e:
            logger.error(f"❌ Failed to initialize MAX31865: {e}")
            self._initialized = False

    def is_available(self) -> bool:
        """Check if sensor is initialized"""
        return bool(self._initialized)

    def read_temperature(self) -> Optional[float]:
        """Read temperature in Celsius"""
        if not (self._initialized and self.sensor):
            return None

        try:
            temp = self.sensor.temperature
            return float(temp)
        except Exception as e:
            logger.error(f"Error reading MAX31865 temperature: {e}")
            return None

    def read_resistance(self) -> Optional[float]:
        """Read resistance in Ohms"""
        if not (self._initialized and self.sensor):
            return None

        try:
            resistance = self.sensor.resistance
            return float(resistance)
        except Exception as e:
            logger.error(f"Error reading MAX31865 resistance: {e}")
            return None


# Global singleton
_max31865_instance: Optional[MAX31865Reader] = None


def get_max31865(rtd_type: str = "PT100", wires: int = 2) -> MAX31865Reader:
    """Get global MAX31865 instance"""
    global _max31865_instance
    if _max31865_instance is None:
        _max31865_instance = MAX31865Reader(rtd_type=rtd_type, wires=wires)
    return _max31865_instance