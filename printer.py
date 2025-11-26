#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import time
import datetime
import serial

PRINTER_PORT = '/dev/ttyAMA1'   # or '/dev/serial0' if you prefer
PRINTER_BAUDRATE = 9600

def print_to_thermal(text):
    """Send text or bytes to thermal printer"""
    if printer.is_open:
        try:
            printer.write(text.encode() if isinstance(text, str) else text)
            time.sleep(0.05)
        except Exception as e:
            print("Print error:", e)

def init_printer():
    """Initialize printer (ESC @)"""
    print_to_thermal(b'\x1B\x40')   # ESC @ reset
    time.sleep(0.1)

def print_separator():
    """Print line separator"""
    print_to_thermal("================================\n")

def print_report(project_name, sensor_name, value_ph, temperature_c, user_name):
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
    print_separator()
    for line in lines:
        print_to_thermal(line + "\n")
    print_separator()

    # Feed some paper
    print_to_thermal("\n\n\n")

# ----------------- MAIN -----------------

try:
    printer = serial.Serial(
        port=PRINTER_PORT,
        baudrate=PRINTER_BAUDRATE,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        bytesize=serial.EIGHTBITS,
        timeout=1
    )
    print("Printer initialized on", PRINTER_PORT)
except Exception as e:
    print("Failed to initialize printer:", e)
    exit(1)

# Init printer and print one sample report
init_printer()

project_name   = "AIR  PH"
sensor_name    = "PH"
value_ph       = 7.00
temperature_c  = 25
user_name      = "RAZA"

print_report(project_name, sensor_name, value_ph, temperature_c, user_name)

printer.close()
