import time
import math
import board
import busio
import adafruit_ads1x15.ads1115 as ADS
from adafruit_ads1x15.analog_in import AnalogIn
from collections import deque
import serial

# ============================================================================
# PRINTER CONFIGURATION
# ============================================================================

PRINTER_PORT = '/dev/ttyAMA1'  # UART1 on GPIO 0/1
PRINTER_BAUDRATE = 9600

# ============================================================================
# CONFIGURATION
# ============================================================================

# NTC Temperature Sensor
VOLTAGE_REF = 5
R_FIXED = 10000.0
BETA = 3950.0
T0 = 298.15
R0 = 10000.0

PRE_FILTER_SIZE = 10
DEADBAND_THRESHOLD = 0.15
DEADBAND_TIMEOUT = 10

RTC_ADDRESS = 0x68

# NTC Calibration
AUTO_CALIBRATE = True
CALIBRATION_SAMPLES = 10
MANUAL_OFFSET = 0.0

# pH Sensor Configuration
PH_FILTER_SIZE = 10
PH_NEUTRAL_VOLTAGE = 2.5
PH_ACID_VOLTAGE = 3.0
PH_SLOPE = -0.18

# ============================================================================
# SETUP I2C BUS
# ============================================================================

i2c = busio.I2C(2,3)

# ADS1115 Setup
ads = ADS.ADS1115(i2c)
ads.gain = 1

# Channel Setup
temp_chan = AnalogIn(ads, 3)  # A3 for NTC temperature
ph_chan = AnalogIn(ads, 2)    # A2 for pH sensor

# ============================================================================
# PRINTER SETUP
# ============================================================================

try:
    printer = serial.Serial(
        port=PRINTER_PORT,
        baudrate=PRINTER_BAUDRATE,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        bytesize=serial.EIGHTBITS,
        timeout=1
    )
    printer_ready = True
    print("Printer initialized on {}".format(PRINTER_PORT))
except Exception as e:
    printer_ready = False
    print("Printer not available: {}".format(e))

def print_to_thermal(text):
    """Send text to thermal printer"""
    if printer_ready and printer.is_open:
        try:
            printer.write(text.encode() if isinstance(text, str) else text)
            time.sleep(0.05)
        except Exception as e:
            print("Print error: {}".format(e))

def init_printer():
    """Initialize printer"""
    if printer_ready:
        print_to_thermal(b'\x1B\x40')  # ESC @
        time.sleep(0.1)

def print_separator():
    """Print line separator"""
    print_to_thermal(b"================================\n")

# ============================================================================
# CALIBRATION STATE
# ============================================================================

ntc_offset = MANUAL_OFFSET
calibration_done = False

# pH sensor state
ph_buffer = deque(maxlen=PH_FILTER_SIZE)

# ============================================================================
# RTC FUNCTIONS
# ============================================================================

def bcd_to_decimal(bcd):
    return ((bcd >> 4) * 10) + (bcd & 0x0F)

def decimal_to_bcd(decimal):
    return ((decimal // 10) << 4) | (decimal % 10)

def read_rtc_register(register):
    result = bytearray(1)
    i2c.writeto_then_readfrom(RTC_ADDRESS, bytes([register]), result)
    return result[0]

def write_rtc_register(register, value):
    i2c.writeto(RTC_ADDRESS, bytes([register, value]))

def read_rtc_time():
    seconds = bcd_to_decimal(read_rtc_register(0x00) & 0x7F)
    minutes = bcd_to_decimal(read_rtc_register(0x01) & 0x7F)
    hours = bcd_to_decimal(read_rtc_register(0x02) & 0x3F)
    return hours, minutes, seconds

def read_rtc_date():
    weekday = bcd_to_decimal(read_rtc_register(0x03) & 0x07)
    day = bcd_to_decimal(read_rtc_register(0x04) & 0x3F)
    month = bcd_to_decimal(read_rtc_register(0x05) & 0x1F)
    year = bcd_to_decimal(read_rtc_register(0x06)) + 2000
    return day, month, year, weekday

def read_rtc_temperature():
    msb = read_rtc_register(0x11)
    lsb = read_rtc_register(0x12)
    temp = msb + ((lsb >> 6) * 0.25)
    if msb & 0x80:
        temp = temp - 256
    return temp

def set_rtc_time(hours, minutes, seconds):
    write_rtc_register(0x00, decimal_to_bcd(seconds))
    write_rtc_register(0x01, decimal_to_bcd(minutes))
    write_rtc_register(0x02, decimal_to_bcd(hours))

def set_rtc_date(day, month, year, weekday):
    write_rtc_register(0x03, decimal_to_bcd(weekday))
    write_rtc_register(0x04, decimal_to_bcd(day))
    write_rtc_register(0x05, decimal_to_bcd(month))
    write_rtc_register(0x06, decimal_to_bcd(year - 2000))

# ============================================================================
# TEMPERATURE FILTER STATE
# ============================================================================

temp_buffer = deque(maxlen=PRE_FILTER_SIZE)
last_output_temp = None
update_count = 0
reject_count = 0
readings_since_update = 0

# ============================================================================
# TEMPERATURE FUNCTIONS
# ============================================================================

def calculate_temperature_raw(voltage):
    """Calculate raw temperature from NTC voltage (before calibration)"""
    voltage = round(voltage, 2)
    if voltage <= 0 or voltage >= VOLTAGE_REF:
        return None
    r_thermistor = (R_FIXED * voltage) / (VOLTAGE_REF - voltage)
    temp_k = 1.0 / (1.0 / T0 + (1.0 / BETA) * math.log(r_thermistor / R0))
    return temp_k - 273.15

def calculate_temperature(voltage):
    """Calculate calibrated temperature from NTC voltage"""
    raw_temp = calculate_temperature_raw(voltage)
    if raw_temp is None:
        return None
    return raw_temp + ntc_offset

def calibrate_ntc():
    """Auto-calibrate NTC against RTC temperature"""
    global ntc_offset, calibration_done
    
    print("\nStarting NTC calibration...")
    print("Taking {} samples to compare with RTC...".format(CALIBRATION_SAMPLES))
    
    ntc_samples = []
    rtc_samples = []
    
    for i in range(CALIBRATION_SAMPLES):
        voltage = temp_chan.voltage
        ntc_temp = calculate_temperature_raw(voltage)
        rtc_temp = read_rtc_temperature()
        
        if ntc_temp is not None:
            ntc_samples.append(ntc_temp)
            rtc_samples.append(rtc_temp)
            print("Sample {}/{}: NTC={:.2f}C, RTC={:.2f}C".format(
                i+1, CALIBRATION_SAMPLES, ntc_temp, rtc_temp))
        
        time.sleep(0.5)
    
    if len(ntc_samples) > 0:
        avg_ntc = sum(ntc_samples) / len(ntc_samples)
        avg_rtc = sum(rtc_samples) / len(rtc_samples)
        ntc_offset = avg_rtc - avg_ntc
        
        print("\nCalibration complete!")
        print("Average NTC (raw):  {:.2f}C".format(avg_ntc))
        print("Average RTC:        {:.2f}C".format(avg_rtc))
        print("Calculated Offset:  {:.2f}C\n".format(ntc_offset))
        
        calibration_done = True
        return True
    else:
        print("Calibration failed\n")
        return False

def read_temperature_deadband():
    """Read NTC temperature with improved deadband filter"""
    global last_output_temp, update_count, reject_count, readings_since_update
    
    voltage = temp_chan.voltage
    instant_temp = calculate_temperature(voltage)
    
    if instant_temp is None:
        return None, None, None, None
    
    temp_buffer.append(instant_temp)
    averaged_temp = sum(temp_buffer) / len(temp_buffer)
    
    if last_output_temp is None:
        last_output_temp = averaged_temp
        update_count += 1
        readings_since_update = 0
        return instant_temp, averaged_temp, averaged_temp, "INIT"
    
    change = abs(averaged_temp - last_output_temp)
    readings_since_update += 1
    
    if change >= DEADBAND_THRESHOLD or readings_since_update >= DEADBAND_TIMEOUT:
        last_output_temp = averaged_temp
        update_count += 1
        readings_since_update = 0
        status = "TIMEOUT" if readings_since_update >= DEADBAND_TIMEOUT else "UPDATED"
    else:
        reject_count += 1
        status = "STABLE "
    
    return instant_temp, averaged_temp, last_output_temp, status

# ============================================================================
# pH SENSOR FUNCTIONS
# ============================================================================

def calculate_ph(voltage):
    """Calculate pH from voltage"""
    voltage = round(voltage, 3)
    ph_value = 7.0 - ((voltage - PH_NEUTRAL_VOLTAGE) / PH_SLOPE)
    
    if ph_value < 0:
        ph_value = 0.0
    elif ph_value > 14:
        ph_value = 14.0
    
    return ph_value

def read_ph_filtered():
    """Read pH with moving average filter"""
    voltage = ph_chan.voltage
    ph_buffer.append(voltage)
    avg_voltage = sum(ph_buffer) / len(ph_buffer)
    ph_value = calculate_ph(avg_voltage)
    
    return voltage, avg_voltage, ph_value

def get_ph_status(ph):
    """Get pH classification"""
    if ph < 3:
        return "Strongly Acidic"
    elif ph < 6:
        return "Acidic"
    elif ph < 8:
        return "Neutral"
    elif ph < 11:
        return "Alkaline"
    else:
        return "Strongly Alkaline"

# ============================================================================
# DISPLAY FORMATTING
# ============================================================================

def format_datetime():
    hours, minutes, seconds = read_rtc_time()
    day, month, year, weekday = read_rtc_date()
    
    days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", 
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    
    date_str = "{} {:02d} {} {}".format(days[weekday - 1], day, months[month - 1], year)
    time_str = "{:02d}:{:02d}:{:02d}".format(hours, minutes, seconds)
    
    return date_str, time_str

def print_sensor_reading(reading_num, instant_temp, averaged_temp, filtered_temp, temp_status, 
                         rtc_temp, ph_voltage, ph_avg_voltage, ph_value, temp_diff):
    """Print sensor reading to thermal printer"""
    
    date_str, time_str = format_datetime()
    ph_status = get_ph_status(ph_value)
    accuracy = "OK" if temp_diff < 0.5 else "WARN" if temp_diff < 1.0 else "ERR"
    
    print_to_thermal("Reading #{}\n".format(reading_num).encode())
    print_to_thermal(date_str.encode() + b"\n")
    print_to_thermal(time_str.encode() + b"\n")
    print_separator()
    
    print_to_thermal("NTC Instant:  {:.2f}C\n".format(instant_temp).encode())
    print_to_thermal("NTC Averaged: {:.2f}C\n".format(averaged_temp).encode())
    print_to_thermal("NTC Filtered: {:.2f}C\n".format(filtered_temp).encode())
    print_to_thermal("RTC Ref:      {:.2f}C\n".format(rtc_temp).encode())
    print_separator()
    
    print_to_thermal("pH Voltage:   {:.3f}V\n".format(ph_voltage).encode())
    print_to_thermal("pH Value:     {:.2f}\n".format(ph_value).encode())
    print_to_thermal("pH Status:    {}\n".format(ph_status).encode())
    print_separator()
    
    print_to_thermal("Temp Acc: {}\n".format(accuracy).encode())
    print_to_thermal("Offset: {:.2f}C\n".format(ntc_offset).encode())
    print_to_thermal(b"\n\n\n\n")  # Feed paper

# ============================================================================
# MAIN LOOP
# ============================================================================
print_sensor_reading(1, 2, 3, 4,5, 6, 7, 9, 8, 1)
            
print("\n" + "=" * 80)
print("MULTI-SENSOR MONITORING SYSTEM - STARTUP")
print("=" * 80)
print("\nSystem Configuration:")
print("  - NTC Sensor (A3):  10kΩ @ 25°C (Beta = {})".format(int(BETA)))
print("  - pH Sensor (A2):   Analog pH probe")
print("  - RTC Module:       DS3231 with Internal Temp")
print("  - Printer:          RP203 Thermal on UART1")
print("  - Temp Filter:      Deadband (+/-{:.2f}C, timeout {})".format(
    DEADBAND_THRESHOLD, DEADBAND_TIMEOUT))
print("  - pH Filter:        Moving Average ({} samples)".format(PH_FILTER_SIZE))
print("  - Calibration:      {}".format(
    "Auto-calibrate to RTC" if AUTO_CALIBRATE else "Manual offset"))
print("\n" + "=" * 80)

try:
    hours, minutes, seconds = read_rtc_time()
    print("\nRTC Initialized - Current Time: {}:{}:{}".format(
        "{:02d}".format(hours), "{:02d}".format(minutes), "{:02d}".format(seconds)))
    
    if printer_ready:
        init_printer()
        print_to_thermal(b"SYSTEM STARTED\n")
        time_str = "{:02d}:{:02d}:{:02d}".format(hours, minutes, seconds)
        print_to_thermal(time_str.encode() + b"\n")
        print_separator()
    
    if AUTO_CALIBRATE:
        time.sleep(1)
        calibrate_ntc()
    else:
        print("Using manual offset: {:.2f}C".format(MANUAL_OFFSET))
        ntc_offset = MANUAL_OFFSET
        calibration_done = True
    
    print("Starting multi-sensor monitoring...\n")
    time.sleep(1)
    
    reading_num = 0
    
    while True:
        reading_num += 1
        
        # Read NTC temperature
        instant_temp, averaged_temp, filtered_temp, temp_status = read_temperature_deadband()
        
        # Read RTC temperature
        rtc_temp = read_rtc_temperature()
        
        # Read pH sensor
        ph_voltage, ph_avg_voltage, ph_value = read_ph_filtered()
        ph_status = get_ph_status(ph_value)
        
        if instant_temp is not None:
            # Calculate temperature accuracy
            temp_diff = abs(filtered_temp - rtc_temp)
            accuracy_icon = "OK" if temp_diff < 0.5 else "WARN" if temp_diff < 1.0 else "ERR"
            
            # Get date and time
            date_str, time_str = format_datetime()
            
            # Print to thermal printer (every 10 readings)
            if reading_num % 10 == 0 and printer_ready:
                print_sensor_reading(reading_num, instant_temp, averaged_temp, filtered_temp, 
                                   temp_status, rtc_temp, ph_voltage, ph_avg_voltage, 
                                   ph_value, temp_diff)
            
            # Print comprehensive reading to console
            print("=" * 80)
            print("Reading #{} | {} {}".format(reading_num, date_str, time_str))
            print("=" * 80)
            print("\nTEMPERATURE SENSORS:")
            print("  Instant NTC:    {:.2f}C (single sample)".format(instant_temp))
            print("  Averaged NTC:   {:.2f}C (moving avg)".format(averaged_temp))
            print("  Filtered NTC:   {:.2f}C (deadband) - {}".format(filtered_temp, temp_status))
            print("  RTC Reference:  {:.2f}C (DS3231)".format(rtc_temp))
            print("\npH SENSOR:")
            print("  Raw Voltage:    {:.3f}V".format(ph_voltage))
            print("  Avg Voltage:    {:.3f}V".format(ph_avg_voltage))
            print("  pH Value:       {:.2f} ({})".format(ph_value, ph_status))
            print("\nSTATUS:")
            print("  Temp Offset: {:.2f}C | Accuracy: {:.2f}C {} | Updates: {}/{}".format(
                ntc_offset, temp_diff, accuracy_icon, readings_since_update, DEADBAND_TIMEOUT))
            print("=" * 80 + "\n")
        
        time.sleep(2)

except KeyboardInterrupt:
    print("\n\n" + "=" * 80)
    print("SESSION SUMMARY")
    print("=" * 80)
    
    total = update_count + reject_count
    if total > 0:
        print("\nTemperature Sensor:")
        print("  Total Samples: {}".format(total))
        print("  Updates:       {} ({:.1f}%)".format(update_count, (update_count/total)*100))
        print("  Rejected:      {} ({:.1f}%)".format(reject_count, (reject_count/total)*100))
    
    hours, minutes, seconds = read_rtc_time()
    day, month, year, weekday = read_rtc_date()
    ntc_temp = last_output_temp if last_output_temp else 0
    rtc_temp = read_rtc_temperature()
    temp_diff = abs(ntc_temp - rtc_temp)
    
    # Final pH reading
    _, _, final_ph = read_ph_filtered()
    ph_status = get_ph_status(final_ph)
    
    print("\nCalibration:")
    print("  NTC Offset:      {:.2f}C".format(ntc_offset))
    print("  Final Accuracy:  {:.2f}C difference".format(temp_diff))
    print("\nFinal Readings:")
    print("  RTC Time:        {}:{}:{}".format(
        "{:02d}".format(hours), "{:02d}".format(minutes), "{:02d}".format(seconds)))
    print("  RTC Date:        {}-{}-{}".format(
        "{:02d}".format(day), "{:02d}".format(month), year))
    print("  NTC Temp:        {:.2f}C (calibrated)".format(ntc_temp))
    print("  RTC Temp:        {:.2f}C (reference)".format(rtc_temp))
    print("  pH Value:        {:.2f} ({})".format(final_ph, ph_status))
    print("=" * 80)
    
    # Print final report to printer
    if printer_ready:
        print_separator()
        print_to_thermal(b"SESSION ENDED\n")
        time_str = "{:02d}:{:02d}:{:02d}".format(hours, minutes, seconds)
        print_to_thermal(time_str.encode() + b"\n")
        print_to_thermal("Readings: {}\n".format(reading_num).encode())
        print_to_thermal(b"\n\n\n\n")
        printer.close()
    
    print("\nProgram stopped.\n")

except Exception as e:
    print("\nERROR: {}".format(e))
    print("Check I2C wiring and connections!\n")
    if printer_ready:
        printer.close()
