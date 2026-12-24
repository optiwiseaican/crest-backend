#!/usr/bin/env python3
import time
from collections import deque

# --- Initialize Hardware ---
import board
import busio
import adafruit_ads1x15.ads1115 as ADS
from adafruit_ads1x15.analog_in import AnalogIn

i2c = busio.I2C(board.SCL, board.SDA)
adc = ADS.ADS1115(i2c)

adc.gain = 1           # ±4.096V
adc.data_rate = 128    # 128 SPS

# Correct channel constant
chan0 = AnalogIn(adc, ADS.A0)

# --- Moving average buffer for raw ADC values ---
raw_buffer = deque(maxlen=100)

print("Reading ADS1115 channel 0 (raw → moving average → voltage)\n")

while True:
    # 1) Read raw ADC value for channel 0
    raw_value = chan0.value   # 16-bit ADC raw value
    raw_buffer.append(raw_value)

    # 2) Moving average of raw values
    mov_avg_raw = sum(raw_buffer) / len(raw_buffer)

    # 3) Convert moving-average raw → voltage
    voltage = (mov_avg_raw / 32767.0) * 4.096   # gain=1

    print(f"Raw: {raw_value:6d} | MovAvg Raw: {mov_avg_raw:8.1f} | Voltage: {voltage:1.4f} V")

    time.sleep(0.05)
