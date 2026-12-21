import time
import board
import busio
import adafruit_ads1x15.ads1115 as ADS
from adafruit_ads1x15.analog_in import AnalogIn

# ============================================================================
# pH CALIBRATION SCRIPT
# ============================================================================
# This script will calibrate your pH sensor using 4 buffer solutions:
# pH 1.68, pH 4.01, pH 7.01, pH 10.01
# ============================================================================

print("\n" + "╔" + "═" * 78 + "╗")
print("║" + " " * 25 + "pH SENSOR CALIBRATION" + " " * 32 + "║")
print("╠" + "═" * 78 + "╣")
print("║                                                                              ║")
print("║  Required Buffer Solutions:                                                 ║")
print("║    1. pH 1.68 (Strongly Acidic)                                             ║")
print("║    2. pH 4.01 (Acidic)                                                      ║")
print("║    3. pH 7.01 (Neutral)                                                     ║")
print("║    4. pH 10.01 (Alkaline)                                                   ║")
print("║                                                                              ║")
print("║  Instructions:                                                              ║")
print("║    • Rinse sensor with distilled water between solutions                    ║")
print("║    • Wait 30-60 seconds in each solution for stable reading                 ║")
print("║    • Keep sensor submerged during measurement                               ║")
print("║    • Use fresh buffer solutions for best accuracy                           ║")
print("║                                                                              ║")
print("╚" + "═" * 78 + "╝\n")

# ============================================================================
# SETUP
# ============================================================================

i2c = busio.I2C(board.SCL, board.SDA)
ads = ADS.ADS1115(i2c)
ads.gain = 1  # ±4.096V range

# pH sensor on channel A2
ph_chan = AnalogIn(ads, 2)

# Calibration parameters
SAMPLES_PER_BUFFER = 30  # Number of samples to take at each pH
SAMPLE_INTERVAL = 0.5    # Seconds between samples

# Buffer solution pH values
buffer_ph_values = [1.68, 4.01, 7.01, 10.01]
buffer_voltages = []

# ============================================================================
# CALIBRATION FUNCTION
# ============================================================================

def read_voltage_average(num_samples, sample_interval):
    """Read multiple voltage samples and return average"""
    voltages = []
    
    print(f"\n   Taking {num_samples} samples (this will take ~{num_samples * sample_interval:.0f} seconds)...")
    print("   Progress: ", end='', flush=True)
    
    for i in range(num_samples):
        voltage = ph_chan.voltage
        voltages.append(voltage)
        
        # Show progress bar
        if (i + 1) % 5 == 0:
            print("█", end='', flush=True)
        
        time.sleep(sample_interval)
    
    print(" ✓")
    
    # Calculate statistics
    avg_voltage = sum(voltages) / len(voltages)
    min_voltage = min(voltages)
    max_voltage = max(voltages)
    voltage_range = max_voltage - min_voltage
    
    # Calculate standard deviation
    variance = sum((v - avg_voltage) ** 2 for v in voltages) / len(voltages)
    std_dev = variance ** 0.5
    
    return avg_voltage, min_voltage, max_voltage, voltage_range, std_dev

# ============================================================================
# CALIBRATION PROCESS
# ============================================================================

print("Starting calibration process...\n")

for i, ph_value in enumerate(buffer_ph_values):
    print("╔" + "═" * 78 + "╗")
    print(f"║  STEP {i+1}/4: pH {ph_value} Buffer Solution" + " " * (78 - 35) + "║")
    print("╚" + "═" * 78 + "╝")
    
    print(f"\n📍 Instructions:")
    print(f"   1. Rinse sensor with distilled water")
    print(f"   2. Gently dry with tissue")
    print(f"   3. Place sensor in pH {ph_value} buffer solution")
    print(f"   4. Wait 30-60 seconds for stabilization")
    print(f"   5. Keep sensor fully submerged")
    
    input("\n⏸  Press ENTER when sensor is ready in pH {:.2f} buffer...".format(ph_value))
    
    # Read voltage
    avg_v, min_v, max_v, range_v, std_v = read_voltage_average(SAMPLES_PER_BUFFER, SAMPLE_INTERVAL)
    
    buffer_voltages.append(avg_v)
    
    # Display results
    print(f"\n   ✅ Measurement complete!")
    print(f"   📊 Results:")
    print(f"      Average Voltage:  {avg_v:.4f} V")
    print(f"      Min Voltage:      {min_v:.4f} V")
    print(f"      Max Voltage:      {max_v:.4f} V")
    print(f"      Range:            {range_v:.4f} V")
    print(f"      Std Deviation:    {std_v:.5f} V")
    
    # Check stability
    if std_v < 0.01:
        print(f"      Stability:        ✓ EXCELLENT (σ < 0.01V)")
    elif std_v < 0.02:
        print(f"      Stability:        ✓ GOOD (σ < 0.02V)")
    elif std_v < 0.05:
        print(f"      Stability:        ⚠ FAIR (σ < 0.05V)")
    else:
        print(f"      Stability:        ⚠ POOR (σ > 0.05V) - May need to wait longer")
    
    print("\n" + "─" * 78 + "\n")
    time.sleep(1)

# ============================================================================
# CALCULATE CALIBRATION COEFFICIENTS
# ============================================================================

print("\n" + "╔" + "═" * 78 + "╗")
print("║" + " " * 25 + "CALIBRATION RESULTS" + " " * 34 + "║")
print("╠" + "═" * 78 + "╣")

print("\n📊 Measured Data Points:\n")
for i, (ph, voltage) in enumerate(zip(buffer_ph_values, buffer_voltages)):
    print(f"   Point {i+1}: pH {ph:5.2f} → {voltage:.4f} V")

# ============================================================================
# METHOD 1: LINEAR CALIBRATION (Simple, for narrow range)
# ============================================================================

print("\n" + "─" * 78)
print("METHOD 1: Linear Calibration (pH 4.01 and pH 7.01)")
print("─" * 78)

# Use pH 4.01 and pH 7.01 for linear calibration
ph_acidic = buffer_ph_values[1]    # 4.01
ph_neutral = buffer_ph_values[2]   # 7.01
v_acidic = buffer_voltages[1]
v_neutral = buffer_voltages[2]

# Calculate slope and intercept
# pH = intercept + slope * voltage
slope_linear = (ph_neutral - ph_acidic) / (v_neutral - v_acidic)
intercept_linear = ph_neutral - (slope_linear * v_neutral)

print(f"\n   Calibration equation: pH = {intercept_linear:.4f} + ({slope_linear:.4f} × Voltage)")
print(f"\n   Slope:     {slope_linear:.4f} pH/V")
print(f"   Intercept: {intercept_linear:.4f}")

# Test accuracy
print(f"\n   Accuracy Test (Linear):")
max_error_linear = 0
for ph_actual, voltage in zip(buffer_ph_values, buffer_voltages):
    ph_calculated = intercept_linear + (slope_linear * voltage)
    error = abs(ph_calculated - ph_actual)
    max_error_linear = max(max_error_linear, error)
    icon = "✓" if error < 0.2 else "⚠" if error < 0.5 else "✗"
    print(f"      pH {ph_actual:5.2f}: Calculated {ph_calculated:5.2f}, Error: {error:+.3f} {icon}")

print(f"\n   Maximum Error: ±{max_error_linear:.3f} pH units")

# ============================================================================
# METHOD 2: POLYNOMIAL CALIBRATION (Better for wide range)
# ============================================================================

print("\n" + "─" * 78)
print("METHOD 2: Polynomial Calibration (2nd order, all 4 points)")
print("─" * 78)

# Use least squares fitting for 2nd order polynomial
# pH = a + b*V + c*V²

n = len(buffer_ph_values)
sum_v = sum(buffer_voltages)
sum_v2 = sum(v**2 for v in buffer_voltages)
sum_v3 = sum(v**3 for v in buffer_voltages)
sum_v4 = sum(v**4 for v in buffer_voltages)
sum_ph = sum(buffer_ph_values)
sum_ph_v = sum(ph * v for ph, v in zip(buffer_ph_values, buffer_voltages))
sum_ph_v2 = sum(ph * v**2 for ph, v in zip(buffer_ph_values, buffer_voltages))

# Solve system of equations using matrix method (simplified for 2nd order)
# Normal equations for polynomial regression
det = n * (sum_v2 * sum_v4 - sum_v3**2) - sum_v * (sum_v * sum_v4 - sum_v2 * sum_v3) + sum_v2 * (sum_v * sum_v3 - sum_v2**2)

if abs(det) > 1e-10:
    a_poly = (sum_ph * (sum_v2 * sum_v4 - sum_v3**2) - sum_v * (sum_ph_v * sum_v4 - sum_ph_v2 * sum_v3) + sum_v2 * (sum_ph_v * sum_v3 - sum_ph_v2 * sum_v2)) / det
    b_poly = (n * (sum_ph_v * sum_v4 - sum_ph_v2 * sum_v3) - sum_ph * (sum_v * sum_v4 - sum_v2 * sum_v3) + sum_v2 * (sum_v * sum_ph_v2 - sum_v2 * sum_ph_v)) / det
    c_poly = (n * (sum_v2 * sum_ph_v2 - sum_v3 * sum_ph_v) - sum_v * (sum_v * sum_ph_v2 - sum_v2 * sum_ph_v) + sum_ph * (sum_v * sum_v3 - sum_v2**2)) / det
    
    print(f"\n   Calibration equation: pH = {a_poly:.6f} + ({b_poly:.6f} × V) + ({c_poly:.6f} × V²)")
    print(f"\n   Coefficient a: {a_poly:.6f}")
    print(f"   Coefficient b: {b_poly:.6f}")
    print(f"   Coefficient c: {c_poly:.6f}")
    
    # Test accuracy
    print(f"\n   Accuracy Test (Polynomial):")
    max_error_poly = 0
    for ph_actual, voltage in zip(buffer_ph_values, buffer_voltages):
        ph_calculated = a_poly + b_poly * voltage + c_poly * voltage**2
        error = abs(ph_calculated - ph_actual)
        max_error_poly = max(max_error_poly, error)
        icon = "✓" if error < 0.2 else "⚠" if error < 0.5 else "✗"
        print(f"      pH {ph_actual:5.2f}: Calculated {ph_calculated:5.2f}, Error: {error:+.3f} {icon}")
    
    print(f"\n   Maximum Error: ±{max_error_poly:.3f} pH units")
else:
    print("\n   ⚠ Could not calculate polynomial fit (singular matrix)")
    a_poly = b_poly = c_poly = 0

# ============================================================================
# METHOD 3: LOOKUP TABLE (Most accurate)
# ============================================================================

print("\n" + "─" * 78)
print("METHOD 3: Lookup Table with Linear Interpolation")
print("─" * 78)

print("\n   Calibration Table:")
print("   " + "─" * 40)
print("   | pH Value | Voltage (V) |")
print("   " + "─" * 40)
for ph, voltage in zip(buffer_ph_values, buffer_voltages):
    print(f"   |  {ph:5.2f}   |   {voltage:.4f}   |")
print("   " + "─" * 40)

# ============================================================================
# GENERATE CODE OUTPUT
# ============================================================================

print("\n" + "╔" + "═" * 78 + "╗")
print("║" + " " * 25 + "CODE CONFIGURATION" + " " * 32 + "║")
print("╠" + "═" * 78 + "╣")

print("\n📋 Copy these values into your main code:\n")

print("─" * 78)
print("OPTION 1: Linear Calibration (Simplest)")
print("─" * 78)
print(f"""
# pH Linear Calibration (based on pH 4.01 and 7.01)
PH_SLOPE = {slope_linear:.6f}
PH_INTERCEPT = {intercept_linear:.6f}

def calculate_ph_linear(voltage):
    ph = {intercept_linear:.6f} + ({slope_linear:.6f} * voltage)
    return max(0.0, min(14.0, ph))  # Clamp to 0-14 range
""")

print("─" * 78)
print("OPTION 2: Polynomial Calibration (Better accuracy)")
print("─" * 78)
if abs(det) > 1e-10:
    print(f"""
# pH Polynomial Calibration (2nd order, all 4 points)
PH_COEF_A = {a_poly:.8f}
PH_COEF_B = {b_poly:.8f}
PH_COEF_C = {c_poly:.8f}

def calculate_ph_polynomial(voltage):
    ph = {a_poly:.8f} + ({b_poly:.8f} * voltage) + ({c_poly:.8f} * voltage**2)
    return max(0.0, min(14.0, ph))  # Clamp to 0-14 range
""")
else:
    print("\n   (Not available due to calculation error)")

print("─" * 78)
print("OPTION 3: Lookup Table (Most accurate)")
print("─" * 78)
print(f"""
# pH Lookup Table Calibration
PH_CALIBRATION_TABLE = [
    ({buffer_ph_values[0]:.2f}, {buffer_voltages[0]:.4f}),  # pH 1.68
    ({buffer_ph_values[1]:.2f}, {buffer_voltages[1]:.4f}),  # pH 4.01
    ({buffer_ph_values[2]:.2f}, {buffer_voltages[2]:.4f}),  # pH 7.01
    ({buffer_ph_values[3]:.2f}, {buffer_voltages[3]:.4f}),  # pH 10.01
]

def calculate_ph_lookup(voltage):
    # Find bracketing points
    for i in range(len(PH_CALIBRATION_TABLE) - 1):
        ph1, v1 = PH_CALIBRATION_TABLE[i]
        ph2, v2 = PH_CALIBRATION_TABLE[i + 1]
        
        if v1 <= voltage <= v2 or v2 <= voltage <= v1:
            # Linear interpolation between points
            slope = (ph2 - ph1) / (v2 - v1)
            ph = ph1 + slope * (voltage - v1)
            return max(0.0, min(14.0, ph))
    
    # Extrapolate if outside range
    if voltage < PH_CALIBRATION_TABLE[0][1]:
        ph1, v1 = PH_CALIBRATION_TABLE[0]
        ph2, v2 = PH_CALIBRATION_TABLE[1]
    else:
        ph1, v1 = PH_CALIBRATION_TABLE[-2]
        ph2, v2 = PH_CALIBRATION_TABLE[-1]
    
    slope = (ph2 - ph1) / (v2 - v1)
    ph = ph1 + slope * (voltage - v1)
    return max(0.0, min(14.0, ph))
""")

# ============================================================================
# RECOMMENDATIONS
# ============================================================================

print("\n" + "╔" + "═" * 78 + "╗")
print("║" + " " * 28 + "RECOMMENDATIONS" + " " * 35 + "║")
print("╠" + "═" * 78 + "╣")

print("\n✅ Calibration Method Selection:\n")

if max_error_linear < 0.3:
    print("   → Use LINEAR calibration (Option 1)")
    print(f"     Reason: Excellent accuracy (max error {max_error_linear:.3f} pH)")
    print("     Pros: Simplest, fastest calculation")
    print("     Cons: Less accurate outside pH 4-7 range")
elif max_error_poly < max_error_linear and abs(det) > 1e-10:
    print("   → Use POLYNOMIAL calibration (Option 2)")
    print(f"     Reason: Best mathematical fit (max error {max_error_poly:.3f} pH)")
    print("     Pros: Good accuracy across full range")
    print("     Cons: Slightly more complex calculation")
else:
    print("   → Use LOOKUP TABLE calibration (Option 3)")
    print("     Reason: Most accurate at calibration points")
    print("     Pros: Perfect accuracy at calibrated pH values")
    print("     Cons: More code, slightly slower")

print("\n💡 Tips:")
print("   • Recalibrate every 1-3 months for best accuracy")
print("   • Store sensor in pH 4 buffer or storage solution when not in use")
print("   • Always rinse with distilled water between measurements")
print("   • Replace sensor if readings drift significantly")

print("\n╚" + "═" * 78 + "╝")

print("\n✅ Calibration complete! Copy the code above into your main program.\n")
