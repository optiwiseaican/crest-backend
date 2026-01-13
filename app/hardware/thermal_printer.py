# backend/app/hardware/thermal_printer.py
"""
Thermal Printer Module - USB & UART Support
============================================

USB printers (/dev/usb/lp*) are accessed as FILE devices, not serial ports.
UART printers (/dev/ttyAMA*, /dev/serial0) use PySerial.

USB PERMISSION FIX (if needed):
    sudo chmod 666 /dev/usb/lp0
    sudo usermod -a -G lp $USER
    newgrp lp
"""

import time
import datetime
import logging
from pathlib import Path
from typing import Optional, Union

logger = logging.getLogger(__name__)

# Check if pyserial is available
try:
    import serial

    SERIAL_AVAILABLE = True
except ImportError:
    SERIAL_AVAILABLE = False
    logger.error("❌ pyserial not installed - run: pip install pyserial")


class ThermalPrinter:
    """
    Thermal printer interface for pH sensor reports.
    Compatible with ESC/POS thermal printers.
    Supports both USB (file device) and UART (serial) connections.
    """

    POSSIBLE_PORTS = [
        '/dev/usb/lp0',  # USB printer (FILE device)
        '/dev/usb/lp1',  # USB printer alternate
        '/dev/serial0',  # Pi 3/4 UART alias (most common)
        '/dev/ttyAMA1',  # Pi 4/5 UART
        '/dev/ttyAMA0',  # Pi 2/3
        '/dev/ttyS0',  # Alternative
    ]

    BAUDRATE = 9600

    def __init__(self, port: Optional[str] = None):
        self.printer: Optional[Union[serial.Serial, object]] = None
        self.file_handle = None  # For USB printers
        self.port = None
        self.is_usb = False
        self.specified_port = port

        self._connect()

    def _connect(self):
        """Auto-detect and connect to printer (USB file or UART serial)"""
        ports_to_try = [self.specified_port] if self.specified_port else self.POSSIBLE_PORTS

        for port in ports_to_try:
            if not port:
                continue

            if not Path(port).exists():
                logger.debug(f"Port {port} does not exist, skipping...")
                continue

            # Detect if USB port
            self.is_usb = 'usb' in port.lower() or 'lp' in port.lower()

            try:
                logger.info(f"🔌 Trying {port} ({'USB' if self.is_usb else 'UART'})...")

                if self.is_usb:
                    # USB printer: Open as file device
                    self.file_handle = open(port, 'wb')
                    self.port = port
                    logger.info(f"✅ USB printer connected on {port}")
                else:
                    # UART: Use PySerial
                    if not SERIAL_AVAILABLE:
                        logger.warning("PySerial not available for UART connection")
                        continue

                    self.printer = serial.Serial(
                        port=port,
                        baudrate=self.BAUDRATE,
                        parity=serial.PARITY_NONE,
                        stopbits=serial.STOPBITS_ONE,
                        bytesize=serial.EIGHTBITS,
                        timeout=1,
                        write_timeout=2
                    )
                    self.port = port
                    logger.info(f"✅ UART printer connected on {port}")

                self._init_printer()
                return

            except PermissionError as e:
                logger.warning(f"❌ Permission denied on {port}")
                logger.warning(f"   💡 Fix: sudo chmod 666 {port}")
                continue
            except Exception as e:
                logger.warning(f"Failed to connect on {port}: {e}")
                continue

        logger.error("❌ No thermal printer found on any port")

    def is_available(self) -> bool:
        """Check if printer is connected and ready"""
        try:
            if self.is_usb:
                return self.file_handle is not None and not self.file_handle.closed
            else:
                return SERIAL_AVAILABLE and self.printer is not None and self.printer.is_open
        except:
            return False

    def _write(self, data):
        """Write data to printer with error handling"""
        if not self.is_available():
            logger.error("Printer not available")
            return False

        try:
            if isinstance(data, str):
                data = data.encode('utf-8')

            if self.is_usb:
                self.file_handle.write(data)
                self.file_handle.flush()
            else:
                self.printer.write(data)

            # USB printers need longer delays
            time.sleep(0.05 if self.is_usb else 0.02)

            return True
        except Exception as e:
            logger.error(f"Print error: {e}")
            return False

    def _init_printer(self):
        """Initialize printer with ESC/POS commands"""
        if not self.is_available():
            return

        try:
            # ESC @ - Reset printer
            self._write(b'\x1B\x40')
            time.sleep(0.3 if self.is_usb else 0.2)
            logger.debug(f"✅ Printer initialized ({'USB' if self.is_usb else 'UART'})")
        except Exception as e:
            logger.error(f"Printer init failed: {e}")

    def _feed_lines(self, lines=3):
        """Feed paper (advance by n lines)"""
        for _ in range(lines):
            self._write(b'\n')

    def print_bold(self, text: str) -> bool:
        """Print text in bold"""
        try:
            # ESC E 1 - Enable bold
            self._write(b'\x1B\x45\x01')
            self._write(text)
            # ESC E 0 - Disable bold
            self._write(b'\x1B\x45\x00')
            return True
        except Exception as e:
            logger.error(f"Bold print failed: {e}")
            return False

    def print_underline(self, text: str) -> bool:
        """Print text with underline"""
        try:
            # ESC - 1 - Enable underline
            self._write(b'\x1B\x2D\x01')
            self._write(text)
            # ESC - 0 - Disable underline
            self._write(b'\x1B\x2D\x00')
            return True
        except Exception as e:
            logger.error(f"Underline print failed: {e}")
            return False

    def print_centered(self, text: str) -> bool:
        """Print text centered"""
        try:
            # ESC a 1 - Center alignment
            self._write(b'\x1B\x61\x01')
            self._write(text + '\n')
            # ESC a 0 - Left alignment
            self._write(b'\x1B\x61\x00')
            return True
        except Exception as e:
            logger.error(f"Centered print failed: {e}")
            return False

    def print_large(self, text: str) -> bool:
        """Print text in large size (double width and height)"""
        try:
            # GS ! 0x33 - Double width and double height
            self._write(b'\x1D\x21\x33')
            self._write(text + '\n')
            # GS ! 0 - Normal size
            self._write(b'\x1D\x21\x00')
            return True
        except Exception as e:
            logger.error(f"Large print failed: {e}")
            return False

    def print_separator_line(self, char: str = '=', length: int = 32) -> bool:
        """Print a separator line"""
        try:
            self._write((char * length) + '\n')
            return True
        except Exception as e:
            logger.error(f"Separator print failed: {e}")
            return False

    def print_ph_log_receipt(
            self,
            timestamp: datetime.datetime,
            project_name: str,
            log_id: int,
            sensor_name: str,
            ph_value: float,
            temperature: float,
            user_name: str,
    ) -> bool:
        """Print pH log receipt with fixed degree symbol encoding"""
        if not self.is_available():
            logger.error("❌ Cannot print: Printer not available")
            return False

        try:
            logger.info(f"🖨️ Starting print for log ID: {log_id} on {'USB' if self.is_usb else 'UART'}")

            # Format data
            timestamp_str = timestamp.strftime("%d-%m-%y  %H.%M.%S")
            formatted_log_id = f"ID-{str(log_id).zfill(3)}"

            # Initialize printer
            self._write(b'\x1B\x40')  # ESC @ - Reset
            time.sleep(0.1)

            # ESC t n - Select character code table
            # n=2 is usually PC850 (Multilingual), which supports the degree symbol
            self._write(b'\x1B\x74\x02')
            time.sleep(0.1)

            # Build receipt header/body with proper alignment
            self._write("=" * 32 + "\n")
            self._write(f"Log ID    : {formatted_log_id}\n")
            self._write(f"Timestamp : {timestamp_str}\n")
            
            # Truncate project name if too long (max 20 chars)
            project_display = project_name[:20] if len(project_name) > 20 else project_name
            self._write(f"Project   : {project_display}\n")
            
            # Truncate sensor name if too long (max 20 chars)
            sensor_display = sensor_name[:20] if len(sensor_name) > 20 else sensor_name
            self._write(f"Sensor    : {sensor_display}\n")
            
            self._write(f"pH Value  : {ph_value:.2f} pH\n")
            self._write("\n")

            # TEMPERATURE LINE FIX:
            # We send the string up to the symbol, then the raw byte \xF8 (degree), then 'C'
            self._write(f"Temp      : {temperature:.1f}".encode('ascii'))
            self._write(b'\xF8')  # Raw byte for degree symbol in PC437/PC850
            self._write(b'C\n')

            # Truncate user name if too long (max 20 chars)
            user_display = user_name[:20] if len(user_name) > 20 else user_name
            self._write(f"User      : {user_display}\n")
            self._write("\n")
            self._write("  Powered by: NxGen pHp DT+\n")
            self._write("=" * 32 + "\n")

            # Final paper feed
            self._feed_lines(3)

            if self.is_usb:
                self.file_handle.flush()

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

        try:
            logger.info(f"🖨️ Printing test receipt on {'USB' if self.is_usb else 'UART'}...")

            # Initialize
            self._write(b'\x1B\x40')
            time.sleep(0.2)

            current_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            # Print test
            self._write("================================\n")
            self._write("     PRINTER TEST\n")
            self._write("================================\n")
            self._write(f"Port: {self.port}\n")
            self._write(f"Type: {'USB' if self.is_usb else 'UART'}\n")
            if not self.is_usb:
                self._write(f"Baud: {self.BAUDRATE}\n")
            self._write(f"Time: {current_time}\n")
            self._write("================================\n")
            self._write("If you can read this,\n")
            self._write("printer is working!\n")
            self._write("================================\n")
            self._feed_lines(3)

            logger.info("✅ Test receipt sent")
            return True

        except Exception as e:
            logger.error(f"Test print failed: {e}", exc_info=True)
            return False

    def close(self):
        """Close printer connection"""
        try:
            if self.is_usb and self.file_handle:
                self.file_handle.close()
                logger.info("USB printer connection closed")
            elif self.printer and hasattr(self.printer, 'is_open') and self.printer.is_open:
                self.printer.close()
                logger.info("UART printer connection closed")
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