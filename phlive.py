#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import time
import board
import busio
import adafruit_ads1x15.ads1115 as ADS
from adafruit_ads1x15.analog_in import AnalogIn
import sys

print("=" * 60)
print("ADS1115 Single-Channel Live Monitor (A0)")
print("=" * 60)

# Initialize I2C + ADC
i2c = busio.I2C(board.SCL, board.SDA)
adc = ADS.ADS1115(i2c)

adc.gain = 1          # ±4.096V
adc.data_rate =     16 # stable conversion

chan = AnalogIn(adc, 0)   # A0

SAMPLES = 10
alpha = 0.1  # EMA coefficient (0.05 smoother, 0.2 more responsive)

filtered_v = None

print("Press Ctrl+C to stop.\n")

try:
    while True:

        # Short-term averaging
        total = 0.0
        for _ in range(SAMPLES):
            total += chan.voltage
            time.sleep(0.005)

        avg_v = total / SAMPLES
        raw = chan.value

        # EMA smoothing
        if filtered_v is None:
            filtered_v = avg_v
        else:
            filtered_v = alpha * avg_v + (1 - alpha) * filtered_v

        # Print in same place (2 decimal places)
        sys.stdout.write(
            "\rraw: {:6d}   avg: {:.2f} V   smooth: {:.2f} V".format(
                raw, avg_v, filtered_v
            )
        )
        sys.stdout.flush()

        time.sleep(0.1)

except KeyboardInterrupt:
    print("\nStopped by user.")
