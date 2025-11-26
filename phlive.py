#!/usr/bin/env python3
"""
ADS1115 Live 4-Channel Monitor with Moving Average
Continuously reads all 4 analog inputs with proper channel switching
and maintains a 100-sample moving average for Channel A0.
"""

import sys
import time
from datetime import datetime
from collections import deque  # Added for efficient moving average buffer

print("=" * 88)
print("ADS1115 4-Channel Live Monitor + A0 Moving Average")
print("=" * 88)

# Initialize hardware
try:
    import board
    import busio
    import adafruit_ads1x15.ads1115 as ADS
    from adafruit_ads1x15.analog_in import AnalogIn
    
    i2c = busio.I2C(board.SCL, board.SDA)
    adc = ADS.ADS1115(i2c)
    
    # Set gain for voltage range
    adc.gain = 1  # ±4.096V range
    
    # Set data rate (samples per second)
    adc.data_rate = 128  # 128 SPS = ~7.8ms per conversion
    
    print("✅ ADS1115 initialized at 0x48")
    print(f"   Gain: ±4.096V | Data Rate: {adc.data_rate} SPS")
    
except Exception as e:
    print(f"❌ Failed to initialize hardware: {e}")
    print("\nTroubleshooting:")
    print("1. Run: sudo i2cdetect -y 1")
    print("2. Check wiring (VDD→3.3V, GND→GND, SCL→GPIO3, SDA→GPIO2)")
    print("3. Enable I2C: sudo raspi-config → Interface → I2C")
    sys.exit(1)

# Create all 4 analog input channels
channels = {
    'A0': AnalogIn(adc, 0),
    'A1': AnalogIn(adc, 1),
    'A2': AnalogIn(adc, 2),
    'A3': AnalogIn(adc, 3)
}

# --- NEW: Initialize Moving Average Buffer for A0 ---
# deque is a list-like container with fast appends.
# maxlen=100 ensures it automatically discards the oldest value when a 101st is added.
a0_moving_buffer = deque(maxlen=100) 

print("\n📊 Starting 4-channel monitoring...")
print("   Press Ctrl+C to stop\n")
print("=" * 88)

def clear_lines(n):
    """Clear last n lines in terminal"""
    for _ in range(n):
        sys.stdout.write('\033[F')  # Move cursor up
        sys.stdout.write('\033[K')  # Clear line

def read_all_channels():
    """
    Read all 4 channels with proper switching delay
    
    Channel switching requires waiting for conversion to complete.
    For 128 SPS: ~7.8ms + 10% tolerance + 0.02ms wake = ~8.6ms
    """
    readings = {}
    
    for ch_name, channel in channels.items():
        # Read voltage (conversion happens automatically)
        voltage = channel.voltage
        voltage_mv = voltage * 1000.0
        
        # Store both voltage and raw ADC value
        readings[ch_name] = {
            'voltage': voltage,
            'voltage_mv': voltage_mv,
            'raw': channel.value  # 16-bit raw value (0-65535)
        }
        
        # Small delay for channel switching stability
        time.sleep(0.01)  # 10ms ensures clean switching
    
    return readings

# Display configuration
UPDATE_INTERVAL = 0.5  # Update display every 500ms
SAMPLE_COUNT = 5       # Average 5 samples per display update

try:
    iteration = 0
    first_display = True
    
    while True:
        # Collect multiple samples for averaging (display smoothing)
        all_samples = {ch: [] for ch in channels.keys()}
        
        for _ in range(SAMPLE_COUNT):
            readings = read_all_channels()
            
            # --- NEW: Update A0 Moving Average Buffer ---
            # We add the raw sample directly to the history buffer
            a0_moving_buffer.append(readings['A0']['voltage_mv'])
            
            for ch_name, data in readings.items():
                all_samples[ch_name].append(data['voltage_mv'])
        
        # Calculate display averages (the 5-sample short term avg)
        avg_readings = {}
        for ch_name, samples in all_samples.items():
            avg_readings[ch_name] = sum(samples) / len(samples)
            
        # --- NEW: Calculate A0 Moving Average ---
        if len(a0_moving_buffer) > 0:
            a0_mov_avg_val = sum(a0_moving_buffer) / len(a0_moving_buffer)
        else:
            a0_mov_avg_val = 0.0
        
        # Clear previous output (except first time)
        if not first_display:
            # Clears 11 lines: 3 header, 2 table header, 4 rows, 1 footer, 1 buffer status
            clear_lines(11) 
        else:
            first_display = False
        
        # Display header
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"{'=' * 88}")
        print(f"Timestamp: {timestamp} | Iteration: {iteration + 1}")
        print(f"{'=' * 88}")
        
        # Display all channels in table format - Added MovAvg Column
        # Width adjustments: Channel(8) V(10) mV(10) MovAvg(12) Bar(30)
        print(f"{'Channel':<8} {'Volts':<10} {'mV':<10} {'A0 MovAvg':<12} {'Bar Graph':<30}")
        print(f"{'-' * 88}")
        
        for ch_name in ['A0', 'A1', 'A2', 'A3']:
            v_mv = avg_readings[ch_name]
            v = v_mv / 1000.0
            
            # Format moving average string
            if ch_name == 'A0':
                # Show the calculated moving average
                mov_str = f"{a0_mov_avg_val:>9.2f}"
            else:
                # Placeholder for other channels
                mov_str = "        -"
            
            # Create simple bar graph (scaled to 4.096V max)
            bar_width = int((v / 4.096) * 30)
            bar_width = max(0, min(30, bar_width)) # clamp
            bar = '█' * bar_width + '░' * (30 - bar_width)
            
            print(f"{ch_name:<8} {v:>8.4f}   {v_mv:>8.2f}   {mov_str}   {bar}")
        
        print(f"{'=' * 88}")
        # Debug line to show buffer filling up
        print(f"A0 Buffer: {len(a0_moving_buffer)}/100 samples") 
        
        iteration += 1
        time.sleep(UPDATE_INTERVAL)
        
except KeyboardInterrupt:
    print("\n\n" + "=" * 88)
    print(f"✅ Monitoring stopped. Total iterations: {iteration}")
    print("=" * 88)
    
except Exception as e:
    print(f"\n❌ Error during monitoring: {e}")
    import traceback
    traceback.print_exc()
    sys.exit(1)