# backend/app/hardware/thermal_printer.py
"""
Thermal Printer Module - USB & UART Support
============================================

IMPORTANT - USB PERMISSION FIX:
If you get "Permission denied" error on /dev/usb/lp0, run these commands:

Quick Fix (temporary):
    sudo chmod 666 /dev/usb/lp0

Permanent Fix (recommended):
    sudo usermod -a -G lp $USER
    sudo tee /etc/udev/rules.d/99-thermal-printer.rules > /dev/null << 'EOF'
    KERNEL=="lp[0-9]*", SUBSYSTEM=="usb", MODE="0666", GROUP="lp"
    EOF
    sudo udevadm control --reload-rules
    sudo udevadm trigger

Then logout/login or run: newgrp lp

Verify:
    ls -la /dev/usb/lp0  # Should show: crw-rw-rw-
    groups               # Should include 'lp'
"""

import time
import datetime
import logging
from pathlib import Path
from typing import Optional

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
    Supports both USB and UART connections.
    """

    # UPDATED: Prioritize USB ports first (from your working command)
    POSSIBLE_PORTS = [
        '/dev/usb/lp0',  # USB printer (YOUR WORKING PORT)
        '/dev/usb/lp1',  # USB printer alternate
        '/dev/ttyAMA10',  # UART backup
        '/dev/ttyAMA1',  # Pi 4/5 UART
        '/dev/serial0',  # Pi 3/4 UART alias
        '/dev/ttyAMA0',  # Pi 2/3
        '/dev/ttyS0',  # Alternative
    ]

    BAUDRATE = 9600

    def __init__(self, port: Optional[str] = None):
        self.printer: Optional[serial.Serial] = None
        self.port = port
        self.is_usb = False  # Track if using USB connection

        if not SERIAL_AVAILABLE:
            logger.error("❌ Cannot initialize printer: pyserial not installed")
            return

        self._connect()

    def _connect(self):
        """Auto-detect and connect to printer (USB or UART)"""
        if not SERIAL_AVAILABLE:
            return

        ports_to_try = [self.port] if self.port else self.POSSIBLE_PORTS
        permission_error_found = False

        for port in ports_to_try:
            if not port:
                continue

            # Check if port exists
            if not Path(port).exists():
                logger.debug(f"Port {port} does not exist, skipping...")
                continue

            # Detect if USB port
            self.is_usb = 'usb' in port.lower() or 'lp' in port.lower()

            try:
                logger.info(f"🔌 Trying {port} ({'USB' if self.is_usb else 'UART'})...")

                if self.is_usb:
                    # USB printer connection (simpler settings)
                    self.printer = serial.Serial(
                        port=port,
                        baudrate=self.BAUDRATE,
                        timeout=2,
                        write_timeout=3
                    )
                else:
                    # UART connection (full settings)
                    self.printer = serial.Serial(
                        port=port,
                        baudrate=self.BAUDRATE,
                        parity=serial.PARITY_NONE,
                        stopbits=serial.STOPBITS_ONE,
                        bytesize=serial.EIGHTBITS,
                        timeout=1,
                        write_timeout=2
                    )

                logger.info(f"✅ Thermal printer connected on {port} ({'USB' if self.is_usb else 'UART'})")
                self._init_printer()
                return

            except serial.SerialException as e:
                error_msg = str(e)

                # Check for permission error
                if "Permission denied" in error_msg or "[Errno 13]" in error_msg:
                    permission_error_found = True
                    logger.warning(f"❌ Permission denied on {port}")
                    logger.warning(f"   💡 Fix: sudo chmod 666 {port}")
                    logger.warning(f"   💡 Or: sudo usermod -a -G lp $USER && newgrp lp")
                else:
                    logger.warning(f"Failed to connect on {port}: {e}")
                continue

            except Exception as e:
                logger.error(f"Unexpected error on {port}: {e}")
                continue

        # Show helpful message if permission errors were found
        if permission_error_found:
            logger.error("⚠️  USB PERMISSION ISSUE DETECTED!")
            logger.error("Run these commands to fix USB printer permissions:")
            logger.error("  sudo usermod -a -G lp $USER")
            logger.error("  sudo chmod 666 /dev/usb/lp0")
            logger.error("  newgrp lp")

        logger.error("❌ No thermal printer found on any port")
        self.printer = None

    def is_available(self) -> bool:
        """Check if printer is connected and ready"""
        try:
            return (
                    SERIAL_AVAILABLE and
                    self.printer is not None and
                    self.printer.is_open
            )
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

            self.printer.write(data)

            # USB printers need longer delays
            if self.is_usb:
                time.sleep(0.05)
            else:
                time.sleep(0.02)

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
        """Print pH log receipt"""
        if not self.is_available():
            logger.error("❌ Cannot print: Printer not available")
            return False

        try:
            logger.info(f"🖨️ Starting print for log ID: {log_id} on {'USB' if self.is_usb else 'UART'}")

            # Format data
            timestamp_str = timestamp.strftime("%d-%m-%y  %H.%M.%S")
            formatted_log_id = f"ID-{str(log_id).zfill(4)}"

            # Initialize printer
            self._write(b'\x1B\x40')  # ESC @ - Reset
            time.sleep(0.2)

            # Build receipt lines
            lines = [
                "=" * 32,
                f"Log ID      : {formatted_log_id}",
                f"Timestamp   : {timestamp_str}",
                f"Project     : {project_name}",
                f"Sensor      : {sensor_name}",
                f"pH Value    : {ph_value:.2f} pH",
                "",
                f"Temperature : {temperature:.1f}°C",
                f"User        : {user_name}",
                "",
                "    Powered by: NxGen pHp DT+",
                "=" * 32,
                "",
                "",
                "",
            ]

            # Write each line
            for i, line in enumerate(lines):
                success = self._write(line + '\n')
                if not success:
                    logger.error(f"Failed to write line {i + 1}")
                    return False
                logger.debug(f"Line {i + 1}/{len(lines)}: {line}")

            # Flush buffer
            try:
                self.printer.flush()
                logger.debug("✅ Buffer flushed")
            except Exception as e:
                logger.warning(f"Flush warning: {e}")

            # Extra feed for USB printers
            if self.is_usb:
                self._feed_lines(2)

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
            self._write(f"Port: {self.printer.port}\n")
            self._write(f"Type: {'USB' if self.is_usb else 'UART'}\n")
            self._write(f"Baud: {self.BAUDRATE}\n")
            self._write(f"Time: {current_time}\n")
            self._write("================================\n")
            self._write("If you can read this,\n")
            self._write("printer is working!\n")
            self._write("================================\n")
            self._feed_lines(3)

            self.printer.flush()
            logger.info("✅ Test receipt sent")
            return True

        except Exception as e:
            logger.error(f"Test print failed: {e}", exc_info=True)
            return False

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