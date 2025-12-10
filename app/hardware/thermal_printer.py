# backend/app/hardware/thermal_printer.py
import time
import datetime
import serial
import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


class ThermalPrinter:
    """
    Thermal printer interface for pH sensor reports.
    Compatible with ESC/POS thermal printers.
    """

    # Try these ports in order
    POSSIBLE_PORTS = [
        '/dev/ttyAMA1',  # Pi 4/5 UART
        '/dev/serial0',  # Pi 3/4 UART alias
        '/dev/ttyAMA0',  # Pi 2/3
        '/dev/ttyS0',  # Alternative
    ]

    BAUDRATE = 9600

    def __init__(self, port: Optional[str] = None):
        self.printer: Optional[serial.Serial] = None
        self.port = port
        self._connect()

    # Add these methods to your ThermalPrinter class
    # Location: /backend/app/hardware/thermal_printer.py

    def print_bold(self):
        """Enable bold text"""
        if self.printer:
            self.printer.write(b'\x1B\x45\x01')  # ESC E 1

    def print_normal(self):
        """Disable bold text"""
        if self.printer:
            self.printer.write(b'\x1B\x45\x00')  # ESC E 0

    def print_center(self, text: str):
        """Print centered text"""
        if self.printer:
            self.printer.write(b'\x1B\x61\x01')  # ESC a 1 (center)
            self.print_text(text)
            self.printer.write(b'\x1B\x61\x00')  # ESC a 0 (left)

    def print_line(self):
        """Print separator line"""
        self.print_text("--------------------------------")

    def print_text(self, text: str):
        """Print text line"""
        if self.printer:
            self.printer.write(f"{text}\n".encode('utf-8'))

    def feed_lines(self, lines: int = 1):
        """Feed paper by lines"""
        if self.printer:
            for _ in range(lines):
                self.printer.write(b'\n')

    def _connect(self):
        """Auto-detect and connect to printer"""
        ports_to_try = [self.port] if self.port else self.POSSIBLE_PORTS

        for port in ports_to_try:
            if not port:
                continue

            # Check if port exists
            if not Path(port).exists():
                logger.debug(f"Port {port} does not exist, skipping...")
                continue

            try:
                self.printer = serial.Serial(
                    port=port,
                    baudrate=self.BAUDRATE,
                    parity=serial.PARITY_NONE,
                    stopbits=serial.STOPBITS_ONE,
                    bytesize=serial.EIGHTBITS,
                    timeout=1,
                    write_timeout=2
                )
                logger.info(f"✅ Thermal printer connected on {port}")
                self._init_printer()
                return
            except Exception as e:
                logger.warning(f"Failed to connect on {port}: {e}")
                continue

        logger.error("❌ No thermal printer found on any port")
        self.printer = None

    def is_available(self) -> bool:
        """Check if printer is connected and ready"""
        return self.printer is not None and self.printer.is_open

    def _write(self, data):
        """Write data to printer with error handling"""
        if not self.is_available():
            logger.error("Printer not available")
            return False

        try:
            if isinstance(data, str):
                data = data.encode('utf-8')
            self.printer.write(data)
            time.sleep(0.05)
            return True
        except Exception as e:
            logger.error(f"Print error: {e}")
            return False

    def _init_printer(self):
        """Initialize printer with ESC/POS commands"""
        if not self.is_available():
            return

        # ESC @ - Reset printer
        self._write(b'\x1B\x40')
        time.sleep(0.2)

    def _set_align(self, align='left'):
        """Set text alignment: left, center, right"""
        align_codes = {
            'left': b'\x1B\x61\x00',
            'center': b'\x1B\x61\x01',
            'right': b'\x1B\x61\x02',
        }
        self._write(align_codes.get(align, align_codes['left']))

    def _feed_lines(self, lines=3):
        """Feed paper (advance by n lines)"""
        for _ in range(lines):
            self._write(b'\n')

    # In thermal_printer.py, update print_ph_log_receipt:

    def print_ph_log_receipt(
            self,
            timestamp: datetime,
            project_name: str,
            log_id: int,
            sensor_name: str,
            ph_value: float,
            temperature: float,
            user_name: str,
    ) -> bool:
        """Print pH log receipt"""
        if not self.is_available():
            logger.error("❌ Cannot print: Printer not available")
            return False

        try:
            logger.info(f"🖨️ Starting print for log ID: {log_id}")

            # Format data
            timestamp_str = timestamp.strftime("%d-%m-%y  %H.%M.%S")
            formatted_log_id = f"ID-{str(log_id).zfill(4)}"

            # ESC/POS Commands
            ESC = b'\x1b'
            INIT = ESC + b'\x40'  # Initialize printer
            ALIGN_CENTER = ESC + b'\x61\x01'
            ALIGN_LEFT = ESC + b'\x61\x00'
            BOLD_ON = ESC + b'\x45\x01'
            BOLD_OFF = ESC + b'\x45\x00'
            CUT = b'\x1d\x56\x00'  # Cut paper

            # Initialize printer
            self.printer.write(INIT)
            logger.debug("✅ Printer initialized")

            # Build receipt
            lines = [
                ("=" * 32).encode('utf-8'),
                f"Log ID      : {formatted_log_id}".encode('utf-8'),
                f"Timestamp   : {timestamp_str}".encode('utf-8'),
                f"Project     : {project_name}".encode('utf-8'),
                f"Sensor      : {sensor_name}".encode('utf-8'),
                f"pH Value    : {ph_value:.2f} pH".encode('utf-8'),
                b"",
                f"Temperature : {temperature:.1f}°C".encode('utf-8'),
                f"User        : {user_name}".encode('utf-8'),
                b"",
                b"    Powered by: NxGen pHp DT+",
                ("=" * 32).encode('utf-8'),
                b"",
                b"",
                b"",
                b"",
            ]

            # Write each line
            for i, line in enumerate(lines):
                self.printer.write(line + b'\n')
                logger.debug(f"Line {i + 1}/{len(lines)}: {line.decode('utf-8', errors='ignore')}")

            # Cut paper (if supported)
            try:
                self.printer.write(CUT)
                logger.debug("✅ Cut command sent")
            except:
                logger.debug("⚠️ Cut command not supported")

            # Flush buffer to force printing
            self.printer.flush()
            logger.info(f"✅ Receipt printed successfully for log ID: {log_id}")

            return True

        except Exception as e:
            logger.error(f"❌ Print failed for log ID {log_id}: {e}", exc_info=True)
            return False

    def print_test_receipt(self) -> bool:
        """Print a test receipt to verify printer"""
        if not self.is_available():
            logger.error("Printer not available for test")
            return False

        self._write("================================\n")
        self._write("     PRINTER TEST\n")
        self._write("================================\n")
        self._write(f"Port: {self.printer.port}\n")
        self._write(f"Time: {datetime.datetime.now()}\n")
        self._write("================================\n")
        self._write("If you can read this,\n")
        self._write("printer is working!\n")
        self._write("================================\n")
        self._feed_lines(3)
        return True

    def close(self):
        """Close printer connection"""
        if self.printer and self.printer.is_open:
            try:
                self.printer.close()
                logger.info("Printer connection closed")
            except Exception as e:
                logger.error(f"Error closing printer: {e}")


# Singleton instance
_printer_instance: Optional[ThermalPrinter] = None


def get_printer() -> ThermalPrinter:
    """Get global printer instance"""
    global _printer_instance
    if _printer_instance is None:
        _printer_instance = ThermalPrinter()
    return _printer_instance