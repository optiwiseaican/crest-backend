# 1. START
POST /api/calibration/start {"mode": "5_point"}
→ phCalValue = [0.0, 0.0, 0.0, 0.0, 0.0]

# 2. CAPTURE BUFFER 0 (pH 4.01)
# User dips probe in pH 4.01 buffer
POST /api/calibration/capture {"buffer_index": 0, "buffer_ph": 4.01}
→ voltage_mv = read_adc_voltage_mv() → -180.5 mV
→ phCalValue = [-180.5, 0.0, 0.0, 0.0, 0.0]

# 3. CAPTURE BUFFER 1 (pH 6.86)
POST /api/calibration/capture {"buffer_index": 1, "buffer_ph": 6.86}
→ voltage_mv = -135.2 mV
→ phCalValue = [-180.5, -135.2, 0.0, 0.0, 0.0]

# 4. CAPTURE BUFFER 2 (pH 7.00)
POST /api/calibration/capture {"buffer_index": 2, "buffer_ph": 7.00}
→ voltage_mv = -127.0 mV
→ phCalValue = [-180.5, -135.2, -127.0, 0.0, 0.0]

# 5. CAPTURE BUFFER 3 (pH 9.18)
POST /api/calibration/capture {"buffer_index": 3, "buffer_ph": 9.18}
→ voltage_mv = 12.3 mV
→ phCalValue = [-180.5, -135.2, -127.0, 12.3, 0.0]

# 6. CAPTURE BUFFER 4 (pH 10.01)
POST /api/calibration/capture {"buffer_index": 4, "buffer_ph": 10.01}
→ voltage_mv = 60.1 mV
→ phCalValue = [-180.5, -135.2, -127.0, 12.3, 60.1]

# 7. FINALIZE
POST /api/calibration/finalize
→ Calculate coefficients from 5 (pH, voltage) pairs
→ phCalCoeff = [m1, c1, m2, c2, m3, c3, m4, c4]
→ calibration_active = False

# 8. NOW PROBE IS CALIBRATED!
# User dips in unknown liquid → voltage = -150 mV
# System calculates: pH = m × (-150) + c = 6.5