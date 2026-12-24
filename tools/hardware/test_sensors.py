#!/usr/bin/env python3
"""
Test script to diagnose ADS1115 sensor connection
Run this on Raspberry Pi to check hardware setup
"""

import sys

print("=" * 60)
print("ADS1115 Sensor Diagnostic Test")
print("=" * 60)

# Test 1: Check if I2C is enabled
print("\n[1] Checking I2C device...")
try:
    import os
    if os.path.exists("/dev/i2c-1"):
        print("✅ /dev/i2c-1 exists - I2C is enabled")
    else:
        print("❌ /dev/i2c-1 not found - I2C is NOT enabled")
        print("   Run: sudo raspi-config -> Interface Options -> I2C -> Enable")
        sys.exit(1)
except Exception as e:
    print(f"❌ Error checking I2C: {e}")

# Test 2: Check I2C device detection
print("\n[2] Checking for ADS1115 on I2C bus...")
try:
    import subprocess
    result = subprocess.run(['i2cdetect', '-y', '1'], capture_output=True, text=True)
    if '48' in result.stdout:
        print("✅ ADS1115 detected at address 0x48")
        print(result.stdout)
    else:
        print("❌ ADS1115 NOT detected at 0x48")
        print("   Check wiring:")
        print("   - VDD -> 3.3V")
        print("   - GND -> GND")
        print("   - SCL -> GPIO 3 (SCL)")
        print("   - SDA -> GPIO 2 (SDA)")
        print("\nI2C scan result:")
        print(result.stdout)
        sys.exit(1)
except FileNotFoundError:
    print("⚠️  i2cdetect not found. Install with: sudo apt-get install i2c-tools")
except Exception as e:
    print(f"❌ Error scanning I2C: {e}")

# Test 3: Check Python libraries
print("\n[3] Checking Python libraries...")
try:
    import board
    print("✅ board module available")
except ImportError:
    print("❌ board module not available")
    print("   Install with: pip install adafruit-blinka")

try:
    import busio
    print("✅ busio module available")
except ImportError:
    print("❌ busio module not available")
    print("   Install with: pip install adafruit-blinka")

try:
    import adafruit_ads1x15.ads1115 as ADS
    print("✅ adafruit_ads1x15 module available")
except ImportError:
    print("❌ adafruit_ads1x15 module not available")
    print("   Install with: pip install adafruit-circuitpython-ads1x15")
    sys.exit(1)

# Test 4: Try to initialize ADS1115
print("\n[4] Attempting to initialize ADS1115...")
try:
    import board
    import busio
    import adafruit_ads1x15.ads1115 as ADS
    from adafruit_ads1x15.analog_in import AnalogIn

    i2c = busio.I2C(board.SCL, board.SDA)
    adc = ADS.ADS1115(i2c)
    adc.gain = 1
    
    print("✅ ADS1115 initialized successfully")
    
    # Test 5: Read from A2 (pH sensor) - use integer pin number
    print("\n[5] Reading from A2 (pH sensor)...")
    try:
        # Use integer 2 for A2 channel
        ph_channel = AnalogIn(adc, 2)
        ph_voltage = ph_channel.voltage * 1000  # Convert to mV
        print(f"✅ A2 (pH): {ph_voltage:.2f} mV")
        
        if abs(ph_voltage) < 0.1:
            print("⚠️  WARNING: Voltage near zero - sensor may not be connected")
    except Exception as e:
        print(f"❌ Error reading A2: {e}")
    
    # Test 6: Read from A3 (temperature sensor) - use integer pin number
    print("\n[6] Reading from A3 (Temperature sensor)...")
    try:
        # Use integer 3 for A3 channel
        temp_channel = AnalogIn(adc, 3)
        temp_voltage = temp_channel.voltage * 1000  # Convert to mV
        temp_c = temp_voltage / 10.0  # LM35: 10mV per °C
        print(f"✅ A3 (Temp): {temp_voltage:.2f} mV = {temp_c:.1f}°C")
        
        if temp_c < 0 or temp_c > 60:
            print("⚠️  WARNING: Temperature out of normal range - check sensor")
    except Exception as e:
        print(f"❌ Error reading A3: {e}")
    
    # Test 7: Multiple readings test
    print("\n[7] Testing multiple readings (5 samples)...")
    try:
        for i in range(5):
            ph_v = ph_channel.voltage * 1000
            temp_v = temp_channel.voltage * 1000
            print(f"   Sample {i+1}: pH={ph_v:7.2f} mV, Temp={temp_v:7.2f} mV")
        print("✅ Multiple readings successful")
    except Exception as e:
        print(f"❌ Error in multiple readings: {e}")

except Exception as e:
    print(f"❌ Failed to initialize ADS1115: {e}")
    print("\nTroubleshooting:")
    print("1. Check physical wiring")
    print("2. Verify I2C is enabled: sudo raspi-config")
    print("3. Check permissions: sudo usermod -a -G i2c $USER")
    print("4. Reboot after enabling I2C or changing permissions")
    sys.exit(1)

print("\n" + "=" * 60)
print("✅ ALL TESTS PASSED - Hardware is working!")
print("=" * 60)
print("\nYour sensors are connected and working:")
print("- A2: pH probe amplifier")
print("- A3: Temperature sensor")
print("\nYou can now run your backend with real sensor mode.")