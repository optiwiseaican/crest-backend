#!/usr/bin/env python3
# MAX31865 RTD Temperature Sensor for Raspberry Pi
# Pin Configuration:
# SCL (SCLK) - GPIO 11 (Pin 23)
# SDO (MISO) - GPIO 9  (Pin 21)  
# SDI (MOSI) - GPIO 10 (Pin 19)
# CS         - GPIO 22 (Pin 15)

import time
import board
import busio
import digitalio
import adafruit_max31865

# Initialize SPI with custom pins
spi = busio.SPI(clock=board.D11, MOSI=board.D10, MISO=board.D9)

# Define CS pin on GPIO 22
cs = digitalio.DigitalInOut(board.D22)

# Create MAX31865 sensor object
# For PT100: rtd_nominal=100.0, ref_resistor=430.0
# For PT1000: rtd_nominal=1000.0, ref_resistor=4300.0
sensor = adafruit_max31865.MAX31865(
    spi, 
    cs,
    rtd_nominal=100.0,      # Change to 1000.0 for PT1000
    ref_resistor=430.0,     # Change to 4300.0 for PT1000
    wires=2                 # Change to 3 or 4 based on your RTD type
)

# Main loop to read temperature
while True:
    try:
        # Read temperature in Celsius
        temp = sensor.temperature
        
        # Read resistance in Ohms
        resistance = sensor.resistance
        
        # Print values
        print(f"Temperature: {temp:0.3f}°C")
        print(f"Resistance: {resistance:0.3f} Ohms")
        print("-" * 40)
        
        # Delay 1 second
        time.sleep(1.0)
        
    except Exception as e:
        print(f"Error reading sensor: {e}")
        time.sleep(1.0)
