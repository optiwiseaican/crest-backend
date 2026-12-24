import time
import math
import board
import busio
import adafruit_ads1x15.ads1115 as ADS
from adafruit_ads1x15.analog_in import AnalogIn
from collections import deque

# ============================================================================
# CONFIGURATION
# ============================================================================

VOLTAGE_REF = 4.95
R_FIXED = 10000.0
BETA = 3950.0
T0 = 298.15
R0 = 10000.0

# Deadband filter settings
PRE_FILTER_SIZE = 10        # Moving average window
DEADBAND_THRESHOLD = 0.15   # Only update if change > 0.15°C

# ============================================================================
# SETUP
# ============================================================================

i2c = busio.I2C(board.SCL, board.SDA)
ads = ADS.ADS1115(i2c)
ads.gain = 1
chan = AnalogIn(ads, 3)

# ============================================================================
# FILTER STATE
# ============================================================================

temp_buffer = deque(maxlen=PRE_FILTER_SIZE)
last_output_temp = None
update_count = 0
reject_count = 0

# ============================================================================
# FUNCTIONS
# ============================================================================

def calculate_temperature(voltage):
    """Calculate temperature from voltage"""
    voltage = round(voltage, 2)
    if voltage <= 0 or voltage >= VOLTAGE_REF:
        return None
    r_thermistor = (R_FIXED * voltage) / (VOLTAGE_REF - voltage)
    temp_k = 1.0 / (1.0 / T0 + (1.0 / BETA) * math.log(r_thermistor / R0))
    return temp_k - 273.15

def read_temperature_deadband():
    """Read temperature with deadband filter"""
    global last_output_temp, update_count, reject_count
    
    # Read and calculate temperature
    voltage = chan.voltage
    instant_temp = calculate_temperature(voltage)
    
    if instant_temp is None:
        return None
    
    # Pre-filter with moving average
    temp_buffer.append(instant_temp)
    raw_temp = sum(temp_buffer) / len(temp_buffer)
    
    # Apply deadband filter
    if last_output_temp is None:
        # First reading - initialize
        last_output_temp = raw_temp
        update_count += 1
        return raw_temp
    
    # Check if change exceeds deadband
    change = abs(raw_temp - last_output_temp)
    
    if change >= DEADBAND_THRESHOLD:
        # Update output
        last_output_temp = raw_temp
        update_count += 1
        status = "UPDATED"
    else:
        # Keep previous value
        reject_count += 1
        status = "STABLE "
    
    # Print status
    total = update_count + reject_count
    update_rate = (update_count / total) * 100 if total > 0 else 0
    
    print(f"Raw: {raw_temp:.2f}°C | Filtered: {last_output_temp:.2f}°C | "
          f"Change: {change:.3f}°C | {status} | Updates: {update_count}/{total} ({update_rate:.1f}%)")
    
    return last_output_temp

# ============================================================================
# MAIN LOOP
# ============================================================================

print("\n" + "="*70)
print("DEADBAND FILTER - Temperature Monitor")
print("="*70)
print(f"Deadband Threshold: ±{DEADBAND_THRESHOLD}°C")
print(f"Pre-filter Window: {PRE_FILTER_SIZE} samples")
print("Output updates only when change exceeds threshold.")
print("="*70 + "\n")

try:
    while True:
        temp = read_temperature_deadband()
        
        if temp is not None:
            pass  # Output already printed in function
        
        time.sleep(0.5)

except KeyboardInterrupt:
    print("\n\n" + "="*70)
    print("SUMMARY")
    print("="*70)
    total = update_count + reject_count
    if total > 0:
        print(f"Total Samples:  {total}")
        print(f"Updates:        {update_count} ({(update_count/total)*100:.1f}%)")
        print(f"Rejected:       {reject_count} ({(reject_count/total)*100:.1f}%)")
    print("="*70)
    print("\nStopped.")
