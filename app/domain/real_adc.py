"""ADS1115 access for the pH electrodes (and the optional LM35 thermometer).

Every read names the chip (I2C address) and the input (channel 0-3), so each
sensor row's `adc_address` / `adc_channel` decides what is measured. All public
methods block on I2C: call them through `asyncio.to_thread` from async code.
"""
import logging
import os
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

from ..config import settings

logger = logging.getLogger(__name__)

# The only addresses an ADS1115 can have (ADDR pin to GND, VDD, SDA, SCL).
VALID_ADC_ADDRESSES = (0x48, 0x49, 0x4A, 0x4B)
VALID_ADC_CHANNELS = (0, 1, 2, 3)

# 128 samples/s = ~8 ms per conversion, so a few samples per sensor fit in one tick.
ADC_DATA_RATE = 128
ADC_GAIN = 1  # +/-4.096 V full scale
SAMPLES_PER_READ = 4
EMA_ALPHA = 0.3
INIT_RETRY_SECONDS = 10.0


def parse_adc_address(value) -> Optional[int]:
    """'0x48' / '72' / 72 -> 72, or None when it is not a valid ADS1115 address."""
    try:
        addr = value if isinstance(value, int) else int(str(value).strip(), 0)
    except (TypeError, ValueError):
        return None
    return addr if addr in VALID_ADC_ADDRESSES else None


def format_adc_address(address: int) -> str:
    return f"0x{address:02X}"


def hardware_port_name(address: int, channel: int) -> str:
    return f"I2C-{format_adc_address(address)}-A{channel}"


def parse_hardware_port(port: str) -> Optional[Tuple[int, int]]:
    """'I2C-0x48-A2' -> (0x48, 2), or None if malformed/invalid."""
    try:
        prefix, addr_text, chan_text = str(port).strip().split("-")
        if prefix.upper() != "I2C" or not chan_text.upper().startswith("A"):
            return None
        address = parse_adc_address(addr_text)
        channel = int(chan_text[1:])
    except (ValueError, AttributeError):
        return None
    if address is None or channel not in VALID_ADC_CHANNELS:
        return None
    return address, channel


def default_wiring() -> Dict[str, Tuple[int, int]]:
    """sensor_id -> (address, channel) from settings.SENSOR_DEFAULT_WIRING."""
    wiring: Dict[str, Tuple[int, int]] = {}
    for index, sensor_id in enumerate(settings.SENSOR_IDS):
        address, channel = VALID_ADC_ADDRESSES[0], index % 4
        if index < len(settings.SENSOR_DEFAULT_WIRING):
            try:
                addr_text, chan_text = settings.SENSOR_DEFAULT_WIRING[index].split(":")
                parsed = parse_adc_address(addr_text)
                if parsed is not None and int(chan_text) in VALID_ADC_CHANNELS:
                    address, channel = parsed, int(chan_text)
                else:
                    logger.error("Invalid SENSOR_DEFAULT_WIRING entry %r, using %s",
                                 settings.SENSOR_DEFAULT_WIRING[index], hardware_port_name(address, channel))
            except ValueError:
                logger.error("Malformed SENSOR_DEFAULT_WIRING entry %r", settings.SENSOR_DEFAULT_WIRING[index])
        wiring[sensor_id] = (address, channel)
    return wiring


def _is_pi_like_linux() -> bool:
    if sys.platform != "linux":
        return False
    try:
        arch = os.uname().machine
    except Exception:
        return False
    return arch.startswith("arm") or arch in ("aarch64", "arm64")


REAL_ADC_AVAILABLE = False
_board = _busio = _ADS = _AnalogIn = None

if _is_pi_like_linux():
    try:
        import board as _board
        import busio as _busio
        import adafruit_ads1x15.ads1115 as _ADS
        from adafruit_ads1x15.analog_in import AnalogIn as _AnalogIn

        REAL_ADC_AVAILABLE = True
        logger.info("ADS1115 libraries loaded")
    except Exception as e:  # ImportError, or NotImplementedError from Blinka on an unknown board
        logger.error("ADS1115 libraries could not be loaded (%s). "
                     "Install adafruit-blinka and adafruit-circuitpython-ads1x15.", e)
else:
    logger.info("Not running on a Raspberry Pi; the real ADC is disabled.")


class RealADCReader:
    """Thread-safe reader for any number of ADS1115 chips on the I2C bus."""

    def __init__(self):
        self._lock = threading.Lock()  # one I2C transaction at a time
        self._i2c = None
        self._chips: Dict[int, object] = {}
        self._inputs: Dict[Tuple[int, int], object] = {}
        self._ema: Dict[Tuple[int, int], float] = {}
        self._last_init_attempt = 0.0
        self._chip_retry_at: Dict[int, float] = {}

    # -- initialisation ----------------------------------------------------

    def _ensure_bus(self) -> bool:
        """Open the I2C bus if needed. Retries after a cool-down instead of giving up forever."""
        if self._i2c is not None:
            return True
        if not REAL_ADC_AVAILABLE:
            return False
        now = time.monotonic()
        if now - self._last_init_attempt < INIT_RETRY_SECONDS and self._last_init_attempt:
            return False
        self._last_init_attempt = now
        try:
            self._i2c = _busio.I2C(_board.SCL, _board.SDA)
            logger.info("I2C bus initialised")
            return True
        except Exception as e:
            logger.error("I2C bus init failed: %s (is I2C enabled? try `i2cdetect -y 1`)", e)
            self._i2c = None
            return False

    def _chip(self, address: int):
        chip = self._chips.get(address)
        if chip is not None:
            return chip
        now = time.monotonic()
        if now < self._chip_retry_at.get(address, 0.0):
            return None
        try:
            chip = _ADS.ADS1115(self._i2c, address=address)
            chip.gain = ADC_GAIN
            chip.data_rate = ADC_DATA_RATE
            self._chips[address] = chip
            logger.info("ADS1115 ready at %s", format_adc_address(address))
            return chip
        except Exception as e:
            self._chip_retry_at[address] = now + INIT_RETRY_SECONDS
            logger.warning("No ADS1115 at %s: %s", format_adc_address(address), e)
            return None

    def _input(self, address: int, channel: int):
        key = (address, channel)
        analog_in = self._inputs.get(key)
        if analog_in is None:
            chip = self._chip(address)
            if chip is None:
                return None
            analog_in = _AnalogIn(chip, channel)
            self._inputs[key] = analog_in
        return analog_in

    def is_available(self) -> bool:
        """True when the I2C bus is usable. Attempts (re)initialisation if it is not yet open."""
        with self._lock:
            return self._ensure_bus()

    def is_chip_present(self, address: int) -> bool:
        if address not in VALID_ADC_ADDRESSES:
            return False
        with self._lock:
            return self._ensure_bus() and self._chip(address) is not None

    # -- reading -----------------------------------------------------------

    def read_samples_mv(self, address: int, channel: int, n_samples: int = SAMPLES_PER_READ) -> List[float]:
        """Raw voltage samples in millivolts from one input. Empty list if the chip is missing."""
        if address not in VALID_ADC_ADDRESSES or channel not in VALID_ADC_CHANNELS:
            raise ValueError(f"Invalid ADC input {address!r}/{channel!r}")
        with self._lock:
            if not self._ensure_bus():
                return []
            analog_in = self._input(address, channel)
            if analog_in is None:
                return []
            try:
                return [float(analog_in.voltage) * 1000.0 for _ in range(max(1, n_samples))]
            except Exception as e:
                # Drop the cached objects so the next read re-probes the chip.
                logger.error("ADC read failed at %s: %s", hardware_port_name(address, channel), e)
                self._inputs.pop((address, channel), None)
                self._chips.pop(address, None)
                self._chip_retry_at[address] = time.monotonic() + 1.0
                return []

    def read_filtered_mv(self, address: int, channel: int,
                         n_samples: int = SAMPLES_PER_READ) -> Tuple[Optional[float], List[float]]:
        """(smoothed mV, raw samples). The smoothing state is kept per input."""
        samples = self.read_samples_mv(address, channel, n_samples)
        if not samples:
            return None, samples
        average = sum(samples) / len(samples)
        key = (address, channel)
        previous = self._ema.get(key)
        value = average if previous is None else EMA_ALPHA * average + (1 - EMA_ALPHA) * previous
        self._ema[key] = value
        return value, samples

    def reset_filter(self, address: int, channel: int) -> None:
        self._ema.pop((address, channel), None)

    def read_lm35_celsius(self, reserved_inputs=()) -> Optional[float]:
        """LM35 fallback thermometer (10 mV/°C), or None if not fitted / input used by a pH sensor."""
        channel = settings.LM35_ADC_CHANNEL
        address = parse_adc_address(settings.LM35_ADC_ADDRESS)
        if address is None or channel not in VALID_ADC_CHANNELS:
            return None
        if (address, channel) in set(reserved_inputs):
            return None
        samples = self.read_samples_mv(address, channel, 2)
        if not samples:
            return None
        celsius = (sum(samples) / len(samples)) / 10.0
        # A floating input reads rubbish; only accept a plausible liquid/room temperature.
        return celsius if 0.0 < celsius < 100.0 else None


_real_adc_instance: Optional[RealADCReader] = None


def get_real_adc() -> RealADCReader:
    global _real_adc_instance
    if _real_adc_instance is None:
        _real_adc_instance = RealADCReader()
    return _real_adc_instance
