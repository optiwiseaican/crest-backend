#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Thermal Printer Script - USB & UART Support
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
import serial
from pathlib import Path

# UPDATED: Prioritize USB port first (your working port)
POSSIBLE_PORTS = [
    '/dev/usb/lp0',  # USB printer (YOUR WORKING PORT) - needs permissions!
    '/dev/usb/lp1',  # USB printer alternate
    '/dev/ttyAMA1',  # UART fallback
    '/dev/serial0',  # Pi 3/4 UART alias
    '/dev/ttyAMA0',  # Pi 2/3
    '/dev/ttyS0',  # Alternative
]

PRINTER_BAUDRATE = 9600


def find_printer_port():
    """Auto-detect printer on available ports"""
    permission_error_found = False

    for port in POSSIBLE_PORTS:
        if Path(port).exists():
            try:
                # Check if it's a USB port
                is_usb = 'usb' in port.lower() or 'lp' in port.lower()
                print(f"🔌 Trying {port} ({'USB' if is_usb else 'UART'})...")

                if is_usb:
                    # USB printer connection (simpler settings)
                    test_printer = serial.Serial(
                        port=port,
                        baudrate=PRINTER_BAUDRATE,
                        timeout=2,
                        write_timeout=3
                    )
                else:
                    # UART connection (full settings)
                    test_printer = serial.Serial(
                        port=port,
                        baudrate=PRINTER_BAUDRATE,
                        parity=serial.PARITY_NONE,
                        stopbits=serial.STOPBITS_ONE,
                        bytesize=serial.EIGHTBITS,
                        timeout=1
                    )

                print(f"✅ Printer found on {port} ({'USB' if is_usb else 'UART'})")
                return test_printer, is_usb

            except serial.SerialException as e:
                error_msg = str(e)

                # Check for permission error
                if "Permission denied" in error_msg or "[Errno 13]" in error_msg:
                    permission_error_found = True
                    print(f"❌ Permission denied on {port}")
                    print(f"   💡 Fix: sudo chmod 666 {port}")
                    print(f"   💡 Or: sudo usermod -a -G lp $USER && newgrp lp")
                else:
                    print(f"❌ Failed on {port}: {e}")
                continue

            except Exception as e:
                print(f"❌ Unexpected error on {port}: {e}")
                continue

    # Show helpful message if permission errors were found
    if permission_error_found:
        print("\n⚠️  PERMISSION ISSUE DETECTED!")
        print("Run these commands to fix USB printer permissions:")
        print("  sudo usermod -a -G lp $USER")
        print("  sudo chmod 666 /dev/usb/lp0")
        print("  newgrp lp")
        print("")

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
    print_to_thermal(printer, f"Baud: {PRINTER_BAUDRATE}\n", is_usb)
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