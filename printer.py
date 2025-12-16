#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Thermal Printer Script - USB & UART Support
============================================

USB printers (/dev/usb/lp*) are accessed as FILE devices, not serial ports.
UART printers (/dev/ttyAMA*, /dev/serial0) use PySerial.
"""

import time
import datetime
import serial
from pathlib import Path

# Prioritize USB port first
POSSIBLE_PORTS = [
    '/dev/usb/lp0',  # USB printer (FILE device)
    '/dev/usb/lp1',  # USB printer alternate
    '/dev/ttyAMA1',  # UART (serial)
    '/dev/serial0',  # Pi 3/4 UART alias
    '/dev/ttyAMA0',  # Pi 2/3
    '/dev/ttyS0',  # Alternative
]

PRINTER_BAUDRATE = 9600


class PrinterConnection:
    """Unified printer connection handler for USB and UART"""

    def __init__(self, port, is_usb=False):
        self.port = port
        self.is_usb = is_usb
        self.serial_conn = None
        self.file_handle = None

        if is_usb:
            # USB: Open as file
            self.file_handle = open(port, 'wb')
        else:
            # UART: Use PySerial
            self.serial_conn = serial.Serial(
                port=port,
                baudrate=PRINTER_BAUDRATE,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                bytesize=serial.EIGHTBITS,
                timeout=1
            )

    def write(self, data):
        """Write data to printer"""
        if isinstance(data, str):
            data = data.encode('utf-8')

        if self.is_usb:
            self.file_handle.write(data)
            self.file_handle.flush()
        else:
            self.serial_conn.write(data)

    def flush(self):
        """Flush output buffer"""
        if self.is_usb:
            self.file_handle.flush()
        else:
            self.serial_conn.flush()

    def close(self):
        """Close connection"""
        if self.is_usb and self.file_handle:
            self.file_handle.close()
        elif self.serial_conn:
            self.serial_conn.close()

    @property
    def is_open(self):
        """Check if connection is open"""
        if self.is_usb:
            return self.file_handle is not None and not self.file_handle.closed
        else:
            return self.serial_conn is not None and self.serial_conn.is_open


def find_printer_port():
    """Auto-detect printer on available ports"""
    for port in POSSIBLE_PORTS:
        if not Path(port).exists():
            continue

        # Detect if USB port
        is_usb = 'usb' in port.lower() or 'lp' in port.lower()

        try:
            print(f"🔌 Trying {port} ({'USB' if is_usb else 'UART'})...")

            # Try to open connection
            printer = PrinterConnection(port, is_usb)

            print(f"✅ Printer found on {port} ({'USB' if is_usb else 'UART'})")
            return printer, is_usb

        except PermissionError:
            print(f"❌ Permission denied on {port}")
            print(f"   💡 Fix: sudo chmod 666 {port}")
            continue
        except Exception as e:
            print(f"❌ Failed on {port}: {e}")
            continue

    print("❌ No printer found on any port")
    return None, False


def print_to_thermal(printer, text, is_usb=False):
    """Send text or bytes to thermal printer"""
    if printer and printer.is_open:
        try:
            printer.write(text.encode() if isinstance(text, str) else text)
            # USB printers need longer delays
            time.sleep(0.05 if is_usb else 0.02)
        except Exception as e:
            print("Print error:", e)


def init_printer(printer, is_usb=False):
    """Initialize printer (ESC @)"""
    print_to_thermal(printer, b'\x1B\x40', is_usb)  # ESC @ reset
    time.sleep(0.3 if is_usb else 0.1)


def print_separator(printer, is_usb=False):
    """Print line separator"""
    print_to_thermal(printer, "================================\n", is_usb)


def print_report(printer, project_name, sensor_name, value_ph, temperature_c, user_name, is_usb=False):
    """Print formatted PH report"""
    # Build timestamp like: 26-11-25  12.55.23
    now = datetime.datetime.now()
    ts = now.strftime("%d-%m-%y  %H.%M.%S")

    lines = [
        f"Timestamp : {ts}",
        f"project name : {project_name}",
        f"Sensor name  : {sensor_name}",
        f"value : {value_ph:.2f} PH",
        "",
        f"Temperature : {temperature_c} C",
        f"user :  {user_name}",
        "",
        "     Powered by : NxGen pHp DT +",
    ]

    # Header
    print_separator(printer, is_usb)
    for line in lines:
        print_to_thermal(printer, line + "\n", is_usb)
    print_separator(printer, is_usb)

    # Feed some paper (extra feed for USB)
    print_to_thermal(printer, "\n\n\n" if not is_usb else "\n\n\n\n\n", is_usb)


def print_test_receipt(printer, is_usb=False):
    """Print a test receipt"""
    init_printer(printer, is_usb)

    current_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    print_to_thermal(printer, "================================\n", is_usb)
    print_to_thermal(printer, "     PRINTER TEST\n", is_usb)
    print_to_thermal(printer, "================================\n", is_usb)
    print_to_thermal(printer, f"Port: {printer.port}\n", is_usb)
    print_to_thermal(printer, f"Type: {'USB' if is_usb else 'UART'}\n", is_usb)
    print_to_thermal(printer, f"Time: {current_time}\n", is_usb)
    print_to_thermal(printer, "================================\n", is_usb)
    print_to_thermal(printer, "If you can read this,\n", is_usb)
    print_to_thermal(printer, "printer is working!\n", is_usb)
    print_to_thermal(printer, "================================\n", is_usb)
    print_to_thermal(printer, "\n\n\n", is_usb)

    printer.flush()
    print("✅ Test receipt sent")


# ----------------- MAIN -----------------

if __name__ == "__main__":
    # Auto-detect printer
    printer, is_usb = find_printer_port()

    if not printer:
        print("❌ Cannot continue without printer")
        exit(1)

    print(f"🖨️ Using printer on {printer.port} ({'USB' if is_usb else 'UART'})")

    # Print test receipt
    print("\n📄 Printing test receipt...")
    print_test_receipt(printer, is_usb)

    time.sleep(1)

    # Print sample PH report
    print("\n📄 Printing sample PH report...")
    init_printer(printer, is_usb)

    project_name = "AIR  PH"
    sensor_name = "PH"
    value_ph = 7.00
    temperature_c = 25
    user_name = "RAZA"

    print_report(printer, project_name, sensor_name, value_ph, temperature_c, user_name, is_usb)

    print("✅ Printing complete!")
    printer.close()