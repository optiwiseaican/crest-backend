"""MAX31865 RTD Temperature Sensor Reader"""
import logging
import sys
import os
from typing import Optional

logger = logging.getLogger(__name__)


def _is_pi_like_linux() -> bool:
    if sys.platform != "linux":
        return False
    try:
        arch = os.uname().machine
        return arch.startswith("arm") or arch in ("aarch64", "arm64")
    except Exception:
        return False


MAX31865_AVAILABLE = False
_board = _busio = _digitalio = _adafruit_max31865 = None

if _is_pi_like_linux():
    try:
        import board as _board
        import busio as _busio
        import digitalio as _digitalio
        import adafruit_max31865 as _adafruit_max31865

        MAX31865_AVAILABLE = True
        logger.info("✅ MAX31865 libraries loaded successfully")
    except Exception as e:
        logger.error(f"❌ MAX31865 libraries failed to load: {e}")
        MAX31865_AVAILABLE = False
else:
    MAX31865_AVAILABLE = False


class MAX31865Reader:
    def __init__(self, rtd_type: str = "PT100", wires: int = 2):
        self._initialized = False
        self.sensor = None

        if not MAX31865_AVAILABLE:
            logger.warning("MAX31865 hardware not available")
            return

        try:
            spi = _busio.SPI(clock=_board.D11, MOSI=_board.D10, MISO=_board.D9)
            cs = _digitalio.DigitalInOut(_board.D22)

            if rtd_type.upper() == "PT1000":
                rtd_nominal = 1000.0
                ref_resistor = 4300.0
            else:
                rtd_nominal = 100.0
                ref_resistor = 430.0

            self.sensor = _adafruit_max31865.MAX31865(
                spi, cs,
                rtd_nominal=rtd_nominal,
                ref_resistor=ref_resistor,
                wires=wires
            )

            self._initialized = True
            logger.info(f"✅ MAX31865 initialized ({rtd_type}, {wires}-wire)")

        except Exception as e:
            logger.error(f"❌ MAX31865 init failed: {e}")
            self._initialized = False

    def is_available(self) -> bool:
        return bool(self._initialized)

    def read_temperature(self) -> Optional[float]:
        if not (self._initialized and self.sensor):
            return None
        try:
            return float(self.sensor.temperature)
        except Exception as e:
            logger.error(f"Error reading MAX31865: {e}")
            return None


_max31865_instance: Optional[MAX31865Reader] = None


def get_max31865(rtd_type: str = "PT100", wires: int = 2) -> MAX31865Reader:
    global _max31865_instance
    if _max31865_instance is None:
        _max31865_instance = MAX31865Reader(rtd_type=rtd_type, wires=wires)
    return _max31865_instance