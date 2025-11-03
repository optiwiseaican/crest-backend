"""
Real ADS1115 ADC Interface for pH Sensor and Temperature
Reads actual voltage from ADS1115 connected via I2C
- A2: pH probe amplifier
- A3: Temperature sensor
"""
import logging
from typing import List, Optional, Dict

logger = logging.getLogger(__name__)

# Try to import ADS1115 library
try:
    import board
    import busio
    import adafruit_ads1x15.ads1115 as ADS
    from adafruit_ads1x15.analog_in import AnalogIn

    ADS1115_AVAILABLE = True
except ImportError:
    ADS1115_AVAILABLE = False
    logger.warning("ADS1115 library not available. Install with: pip install adafruit-circuitpython-ads1x15")


class RealADCReader:
    """Interface to ADS1115 ADC for reading pH electrode voltage and temperature"""

    def __init__(self):
        self.adc = None
        self.ph_channel = None  # A2 for pH probe
        self.temp_channel = None  # A3 for temperature
        self._initialized = False

        if ADS1115_AVAILABLE:
            try:
                # Initialize I2C bus
                i2c = busio.I2C(board.SCL, board.SDA)

                # Create ADS1115 object with default address 0x48
                self.adc = ADS.ADS1115(i2c)

                # Configure gain for ±4.096V range (suitable for pH electrodes)
                # Gain = 1 gives ±4.096V range with 0.125 mV resolution
                self.adc.gain = 1

                # Create analog inputs on channels A2 (pH) and A3 (temperature)
                # ✅ FIXED: Use correct attribute access
                self.ph_channel = AnalogIn(self.adc, getattr(ADS, 'P2', 2))  # A2 for pH
                self.temp_channel = AnalogIn(self.adc, getattr(ADS, 'P3', 3))  # A3 for temperature

                self._initialized = True
                logger.info("✅ ADS1115 initialized successfully - pH on A2, Temperature on A3")

            except Exception as e:
                logger.error(f"❌ Failed to initialize ADS1115: {e}")
                self._initialized = False
        else:
            logger.warning("⚠️ ADS1115 hardware not available")

    def is_available(self) -> bool:
        """Check if ADC hardware is available and initialized"""
        return self._initialized

    def read_ph_voltage_mv(self) -> Optional[float]:
        """
        Read pH voltage from ADS1115 channel A2 in millivolts
        Returns None if hardware not available
        """
        if not self._initialized or not self.ph_channel:
            return None

        try:
            # Read voltage from pH channel (returns value in volts)
            voltage_v = self.ph_channel.voltage

            # Convert to millivolts
            voltage_mv = voltage_v * 1000.0

            return voltage_mv

        except Exception as e:
            logger.error(f"Error reading pH from ADS1115: {e}")
            return None

    def read_temperature_voltage_mv(self) -> Optional[float]:
        """
        Read temperature voltage from ADS1115 channel A3 in millivolts
        Returns None if hardware not available
        """
        if not self._initialized or not self.temp_channel:
            return None

        try:
            # Read voltage from temperature channel (returns value in volts)
            voltage_v = self.temp_channel.voltage

            # Convert to millivolts
            voltage_mv = voltage_v * 1000.0

            return voltage_mv

        except Exception as e:
            logger.error(f"Error reading temperature from ADS1115: {e}")
            return None

    def read_temperature_celsius(self) -> Optional[float]:
        """
        Read temperature in Celsius from A3
        Assumes LM35 sensor: 10mV per degree Celsius
        """
        voltage_mv = self.read_temperature_voltage_mv()
        if voltage_mv is None:
            return None
        
        # LM35: 10mV = 1°C
        temperature_c = voltage_mv / 10.0
        return temperature_c

    # Backward compatibility - uses pH channel (A2)
    def read_voltage_mv(self) -> Optional[float]:
        """Read voltage from pH channel A2 (backward compatible)"""
        return self.read_ph_voltage_mv()

    def read_voltage_samples(self, n_samples: int = 100) -> List[float]:
        """
        Read multiple voltage samples from pH channel for averaging
        Returns list of voltages in millivolts
        """
        samples = []

        for _ in range(n_samples):
            voltage = self.read_ph_voltage_mv()
            if voltage is not None:
                samples.append(voltage)

        return samples

    def read_averaged_voltage_mv(self, n_samples: int = 100) -> Optional[float]:
        """
        Read multiple samples from pH channel and return average voltage in millivolts
        Automatically sorts and uses middle 80% of samples to filter outliers
        """
        samples = self.read_voltage_samples(n_samples)

        if not samples:
            return None

        # Sort samples
        samples.sort()

        # Use middle 80% of samples (filter top/bottom 10% outliers)
        trim = len(samples) // 10
        if trim > 0:
            samples = samples[trim:-trim]

        # Return average
        return sum(samples) / len(samples) if samples else None

    def get_sensor_status(self) -> Dict[str, bool]:
        """
        Check which sensors are connected and working
        Returns dict with connection status
        """
        status = {
            "ph": False,
            "temperature": False,
            "adc_initialized": self._initialized
        }

        if not self._initialized:
            return status

        # Test pH sensor (A2)
        try:
            ph_voltage = self.read_ph_voltage_mv()
            if ph_voltage is not None:
                status["ph"] = True
                logger.info(f"✅ pH sensor detected on A2: {ph_voltage:.2f} mV")
        except Exception as e:
            logger.error(f"❌ pH sensor test failed: {e}")

        # Test temperature sensor (A3)
        try:
            temp_voltage = self.read_temperature_voltage_mv()
            if temp_voltage is not None:
                status["temperature"] = True
                logger.info(f"✅ Temperature sensor detected on A3: {temp_voltage:.2f} mV")
        except Exception as e:
            logger.error(f"❌ Temperature sensor test failed: {e}")

        return status


# Global singleton instance
_real_adc_instance: Optional[RealADCReader] = None


def get_real_adc() -> RealADCReader:
    """Get or create singleton RealADCReader instance"""
    global _real_adc_instance
    if _real_adc_instance is None:
        _real_adc_instance = RealADCReader()
    return _real_adc_instance


# Export REAL_ADC_AVAILABLE for backward compatibility
REAL_ADC_AVAILABLE = ADS1115_AVAILABLE