"""
Real ADS1115 ADC Interface for pH Sensor
Reads actual voltage from ADS1115 connected via I2C
"""
import logging
from typing import List, Optional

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
    """Interface to ADS1115 ADC for reading pH electrode voltage"""

    def __init__(self):
        self.adc = None
        self.channel = None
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

                # Create analog input on channel A0
                self.channel = AnalogIn(self.adc, ADS.P0)

                self._initialized = True
                logger.info("ADS1115 initialized successfully on channel A0")

            except Exception as e:
                logger.error(f"Failed to initialize ADS1115: {e}")
                self._initialized = False
        else:
            logger.warning("ADS1115 hardware not available")

    def is_available(self) -> bool:
        """Check if ADC hardware is available and initialized"""
        return self._initialized

    def read_voltage_mv(self) -> Optional[float]:
        """
        Read voltage from ADS1115 in millivolts
        Returns None if hardware not available
        """
        if not self._initialized or not self.channel:
            return None

        try:
            # Read voltage from channel (returns value in volts)
            voltage_v = self.channel.voltage

            # Convert to millivolts
            voltage_mv = voltage_v * 1000.0

            return voltage_mv

        except Exception as e:
            logger.error(f"Error reading from ADS1115: {e}")
            return None

    def read_voltage_samples(self, n_samples: int = 100) -> List[float]:
        """
        Read multiple voltage samples for averaging
        Returns list of voltages in millivolts
        """
        samples = []

        for _ in range(n_samples):
            voltage = self.read_voltage_mv()
            if voltage is not None:
                samples.append(voltage)

        return samples

    def read_averaged_voltage_mv(self, n_samples: int = 100) -> Optional[float]:
        """
        Read multiple samples and return average voltage in millivolts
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


# Global singleton instance
_real_adc_instance: Optional[RealADCReader] = None


def get_real_adc() -> RealADCReader:
    """Get or create singleton RealADCReader instance"""
    global _real_adc_instance
    if _real_adc_instance is None:
        _real_adc_instance = RealADCReader()
    return _real_adc_instance