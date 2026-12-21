"""MAX31865 RTD temperature sensor reader (SPI). Blocking: call via asyncio.to_thread."""
import logging
import os
import sys
import threading
import time
from typing import Optional

logger = logging.getLogger(__name__)

INIT_RETRY_SECONDS = 30.0


def _is_pi_like_linux() -> bool:
    if sys.platform != "linux":
        return False
    try:
        arch = os.uname().machine
    except Exception:
        return False
    return arch.startswith("arm") or arch in ("aarch64", "arm64")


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
        logger.error("MAX31865 libraries failed to load: %s", e)


class MAX31865Reader:
    def __init__(self, rtd_type: str = "PT100", wires: int = 2):
        self._rtd_type = rtd_type
        self._wires = wires
        self._lock = threading.Lock()  # one SPI transaction at a time
        self._last_init_attempt = 0.0
        self.sensor = None

    def _ensure_initialized(self) -> bool:
        """Lazy init, retried after a cool-down so a late-connected probe is picked up."""
        if self.sensor is not None:
            return True
        if not MAX31865_AVAILABLE:
            return False
        now = time.monotonic()
        if self._last_init_attempt and now - self._last_init_attempt < INIT_RETRY_SECONDS:
            return False
        self._last_init_attempt = now
        try:
            spi = _busio.SPI(clock=_board.D11, MOSI=_board.D10, MISO=_board.D9)
            cs = _digitalio.DigitalInOut(_board.D22)
            pt1000 = self._rtd_type.upper() == "PT1000"
            self.sensor = _adafruit_max31865.MAX31865(
                spi, cs,
                rtd_nominal=1000.0 if pt1000 else 100.0,
                ref_resistor=4300.0 if pt1000 else 430.0,
                wires=self._wires,
            )
            logger.info("MAX31865 initialised (%s, %s-wire)", self._rtd_type, self._wires)
            return True
        except Exception as e:
            logger.error("MAX31865 init failed: %s", e)
            self.sensor = None
            return False

    def is_available(self) -> bool:
        with self._lock:
            return self._ensure_initialized()

    def read_temperature(self) -> Optional[float]:
        with self._lock:
            if not self._ensure_initialized():
                return None
            try:
                return float(self.sensor.temperature)
            except Exception as e:
                logger.error("Error reading MAX31865: %s", e)
                return None


_max31865_instance: Optional[MAX31865Reader] = None


def get_max31865(rtd_type: str = "PT100", wires: int = 2) -> MAX31865Reader:
    global _max31865_instance
    if _max31865_instance is None:
        _max31865_instance = MAX31865Reader(rtd_type=rtd_type, wires=wires)
    return _max31865_instance
