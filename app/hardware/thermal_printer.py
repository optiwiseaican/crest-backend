"""ESC/POS thermal printer (USB file device or UART).

USB printers (/dev/usb/lp*) are plain file devices; UART printers use pyserial.
Every public print method returns True only if every byte was written.

The methods block (device writes and short pauses), so async code must go through
`run_print(...)`, which runs the job in a worker thread with a time limit.

USB permission fix, if needed:  sudo usermod -a -G lp $USER   (then log in again)
"""
import asyncio
import datetime
import logging
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional

logger = logging.getLogger(__name__)

try:
    import serial
    SERIAL_AVAILABLE = True
except ImportError:
    serial = None
    SERIAL_AVAILABLE = False
    logger.warning("pyserial is not installed; UART printers are unavailable")

LINE_WIDTH = 32
PRINT_TIMEOUT_SECONDS = 15.0
REPROBE_INTERVAL_SECONDS = 5.0
_DEGREE = b"\xF8"  # degree sign in code pages 437/850


def _clean_text(text: str) -> bytes:
    """Printable bytes for the printer's code page: control characters (which could be
    read as ESC/POS commands) are dropped, unsupported characters become '?'."""
    safe = "".join(ch for ch in str(text) if ch == "\n" or (ch >= " " and ch != "\x7f"))
    return safe.encode("cp437", errors="replace")


class ThermalPrinter:
    POSSIBLE_PORTS = [
        "/dev/usb/lp0",   # USB printer (file device)
        "/dev/usb/lp1",
        "/dev/serial0",   # Pi 3/4 UART alias
        "/dev/ttyAMA1",   # Pi 4/5 UART
        "/dev/ttyAMA0",   # Pi 2/3
        "/dev/ttyS0",
    ]
    BAUDRATE = 9600

    def __init__(self, port: Optional[str] = None):
        self.printer = None        # serial.Serial for UART
        self.file_handle = None    # file object for USB
        self.port: Optional[str] = None
        self.is_usb = False
        self.specified_port = port
        self._lock = threading.Lock()   # one print job at a time
        self._last_probe = 0.0
        self._connect()

    # -- connection --------------------------------------------------------

    def _connect(self) -> bool:
        self._last_probe = time.monotonic()
        for port in ([self.specified_port] if self.specified_port else self.POSSIBLE_PORTS):
            if not port or not Path(port).exists():
                continue
            is_usb = "usb" in port.lower() or "/lp" in port.lower()
            try:
                if is_usb:
                    self.file_handle = open(port, "wb", buffering=0)
                else:
                    if not SERIAL_AVAILABLE:
                        continue
                    self.printer = serial.Serial(
                        port=port, baudrate=self.BAUDRATE, parity=serial.PARITY_NONE,
                        stopbits=serial.STOPBITS_ONE, bytesize=serial.EIGHTBITS,
                        timeout=1, write_timeout=2)
                self.port, self.is_usb = port, is_usb
                logger.info("Thermal printer connected on %s (%s)", port, "USB" if is_usb else "UART")
                self._raw(b"\x1B\x40")  # ESC @ : reset
                return True
            except PermissionError:
                logger.warning("Permission denied on %s (add the service user to the 'lp' group)", port)
            except Exception as e:
                logger.warning("Failed to open printer on %s: %s", port, e)
        return False

    def _disconnect(self) -> None:
        for handle in (self.file_handle, self.printer):
            try:
                if handle is not None:
                    handle.close()
            except Exception:
                pass
        self.file_handle = self.printer = None
        self.port = None

    def is_available(self) -> bool:
        try:
            if self.is_usb:
                return self.file_handle is not None and not self.file_handle.closed
            return self.printer is not None and self.printer.is_open
        except Exception:
            return False

    def ensure_connected(self) -> bool:
        """Available now, or re-probe the ports (at most every few seconds) so a printer
        that was plugged in after start-up can be used without restarting."""
        if self.is_available():
            return True
        if time.monotonic() - self._last_probe < REPROBE_INTERVAL_SECONDS:
            return False
        self._disconnect()
        return self._connect()

    def close(self) -> None:
        self._disconnect()

    # -- low-level writes --------------------------------------------------

    def _raw(self, data: bytes) -> bool:
        if not self.is_available():
            return False
        try:
            if self.is_usb:
                self.file_handle.write(data)
            else:
                self.printer.write(data)
                self.printer.flush()
            time.sleep(0.05 if self.is_usb else 0.02)  # slow printers drop bytes otherwise
            return True
        except Exception as e:
            logger.error("Printer write failed: %s", e)
            self._disconnect()  # force a re-probe on the next job
            return False

    def _text(self, text: str) -> bool:
        return self._raw(_clean_text(text))

    def _job(self, steps: List[Callable[[], bool]]) -> bool:
        """Run the steps in order; stop and report failure at the first one that fails."""
        if not self._lock.acquire(timeout=PRINT_TIMEOUT_SECONDS):
            logger.error("Printer is busy with another job")
            return False
        try:
            if not self.ensure_connected():
                return False
            return all(step() for step in steps)
        finally:
            self._lock.release()

    # -- receipts ----------------------------------------------------------

    def print_ph_log_receipt(self, timestamp: datetime.datetime, project_name: str, log_id: int,
                             sensor_name: str, ph_value: float, temperature: float, user_name: str,
                             temperature_is_fallback: bool = False) -> bool:
        temp_note = " (not measured)" if temperature_is_fallback else ""
        ok = self._job([
            lambda: self._raw(b"\x1B\x40"),          # reset
            lambda: self._raw(b"\x1B\x74\x02"),      # code page 850
            lambda: self._text("=" * LINE_WIDTH + "\n"),
            lambda: self._text(f"Log ID    : ID-{str(log_id).zfill(3)}\n"),
            lambda: self._text(f"Timestamp : {timestamp.strftime('%d-%m-%y  %H.%M.%S')}\n"),
            lambda: self._text(f"Project   : {str(project_name)[:20]}\n"),
            lambda: self._text(f"Sensor    : {str(sensor_name)[:20]}\n"),
            lambda: self._text(f"pH Value  : {ph_value:.2f} pH\n\n"),
            lambda: self._text(f"Temp      : {temperature:.1f}"),
            lambda: self._raw(_DEGREE + b"C"),
            lambda: self._text(f"{temp_note}\n"),
            lambda: self._text(f"User      : {str(user_name)[:20]}\n\n"),
            lambda: self._text("  Powered by: NxGen pHp DT+\n"),
            lambda: self._text("=" * LINE_WIDTH + "\n\n\n\n"),
        ])
        if not ok:
            logger.error("Receipt for log %s was not printed", log_id)
        return ok

    def print_calibration_report(self, device_id: str, sensor_id: Optional[str], mode: str,
                                 timestamp: str, temperature: Optional[float],
                                 slope_average: Optional[float], status: str,
                                 points: List[dict]) -> bool:
        steps: List[Callable[[], bool]] = [
            lambda: self._raw(b"\x1B\x40"),
            lambda: self._raw(b"\x1B\x74\x02"),
            lambda: self._raw(b"\x1B\x45\x01"),      # bold on
            lambda: self._text("CALIBRATION REPORT\n"),
            lambda: self._raw(b"\x1B\x45\x00"),      # bold off
            lambda: self._text("=" * LINE_WIDTH + "\n"),
            lambda: self._text(f"Device: {device_id}\n"),
        ]
        if sensor_id:
            steps.append(lambda: self._text(f"Sensor: {sensor_id}\n"))
        steps += [
            lambda: self._text(f"Mode: {str(mode).replace('_', '-').upper()}\n"),
            lambda: self._text(f"Date: {str(timestamp)[:16]}\n"),
        ]
        if temperature is not None:
            steps += [
                lambda: self._text(f"Temperature: {temperature:.1f}"),
                lambda: self._raw(_DEGREE + b"C\n"),
            ]
        else:
            steps.append(lambda: self._text("Temperature: not measured\n"))
        slope_text = f"{slope_average:.1f}%" if slope_average is not None else "n/a"
        steps += [
            lambda: self._text(f"Slope: {slope_text}\n"),
            lambda: self._text(f"Status: {status}\n"),
            lambda: self._text("-" * LINE_WIDTH + "\n"),
            lambda: self._raw(b"\x1B\x45\x01"),
            lambda: self._text("CALIBRATION POINTS:\n"),
            lambda: self._raw(b"\x1B\x45\x00"),
        ]
        for point in points:
            line = (f"\nStep {int(point.get('step', 0)) + 1}: {point.get('buffer_name', '')}\n"
                    f"  Voltage: {float(point.get('captured_voltage') or 0.0):.2f} mV\n"
                    f"  Time: {str(point.get('datetime') or '')[11:19]}\n")
            steps.append(lambda line=line: self._text(line))
        steps += [
            lambda: self._text("=" * LINE_WIDTH + "\n"),
            lambda: self._raw(b"\x1B\x61\x01"),      # centre
            lambda: self._text("Thank you!\n"),
            lambda: self._raw(b"\x1B\x61\x00"),      # left
            lambda: self._text("\n\n\n"),
        ]
        return self._job(steps)


_printer_instance: Optional[ThermalPrinter] = None


def get_printer() -> ThermalPrinter:
    global _printer_instance
    if _printer_instance is None:
        _printer_instance = ThermalPrinter()
    return _printer_instance


async def run_print(job: Callable[..., bool], *args, **kwargs) -> bool:
    """Run a blocking print method off the event loop. False if it failed or timed out
    (e.g. paper out on a USB printer, where the write never returns)."""
    try:
        return bool(await asyncio.wait_for(
            asyncio.to_thread(job, *args, **kwargs), timeout=PRINT_TIMEOUT_SECONDS))
    except asyncio.TimeoutError:
        logger.error("Print job timed out after %.0f s", PRINT_TIMEOUT_SECONDS)
        return False
    except Exception as e:
        logger.error("Print job failed: %s", e)
        return False
