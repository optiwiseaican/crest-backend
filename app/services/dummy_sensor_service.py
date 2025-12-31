"""
Dummy Sensor Service - Backend
Generates mock sensor data for testing when real sensors are not connected.
Each sensor has independent, separate data.
"""
import random
import time
import math
import logging
from typing import Dict, List
from datetime import datetime

logger = logging.getLogger(__name__)


class DummySensorService:
    """Service for generating dummy/mock sensor data for testing"""

    def __init__(self):
        # Store base values for each sensor to maintain consistency
        self._sensor_base_values: Dict[str, Dict] = {}
        self._last_update_time: Dict[str, float] = {}

    def should_use_dummy_mode(self, real_sensor_count: int, force_dummy: bool = False) -> bool:
        """Check if dummy mode should be enabled"""
        if force_dummy:
            return True
        return real_sensor_count == 0

    def generate_dummy_sensor_ids(self, count: int = 5) -> List[str]:
        """Generate dummy sensor IDs (PH-001 to PH-005)"""
        return [f"PH-{str(i + 1).zfill(3)}" for i in range(count)]

    def _get_base_values(self, sensor_id: str) -> Dict:
        """Get or create base values for a sensor"""
        if sensor_id not in self._sensor_base_values:
            # Initialize with random but consistent base values
            random.seed(hash(sensor_id) % 1000)  # Deterministic based on sensor ID
            
            # Different base pH for each sensor
            base_ph_values = [7.00, 6.85, 7.15, 6.95, 7.05, 7.20, 6.90, 7.10, 6.80, 7.25]
            sensor_index = int(sensor_id.split('-')[1]) - 1
            base_ph = base_ph_values[sensor_index % len(base_ph_values)]
            
            # Base voltage (different for each sensor)
            base_voltage = 1000.0 + (sensor_index * 50.0) + random.uniform(-20, 20)
            
            self._sensor_base_values[sensor_id] = {
                'base_ph': base_ph,
                'base_voltage': base_voltage,
                'base_temp': 25.0 + random.uniform(-1, 1),
                'ph_variation': random.uniform(0.05, 0.15),  # How much pH can vary
                'voltage_variation': random.uniform(5, 15),  # How much voltage can vary
            }
            
            logger.info(f"Initialized dummy sensor {sensor_id}: base_pH={base_ph:.2f}, base_voltage={base_voltage:.2f}mV")
        
        return self._sensor_base_values[sensor_id]

    def generate_sensor_data(self, sensor_id: str) -> Dict:
        """Generate dummy sensor data for a specific sensor ID"""
        base = self._get_base_values(sensor_id)
        current_time = time.time()
        
        # Generate unique device_id for each sensor (EPT2001, EPT2002, etc.)
        sensor_index = int(sensor_id.split("-")[1])
        device_id = f"EPT{2000 + sensor_index}"
        
        # Add time-based variation (slow drift)
        time_factor = math.sin(current_time / 10.0) * 0.1  # Slow sine wave
        
        # Add random variation
        random_variation = random.uniform(-1, 1)
        
        # Calculate current pH with variations
        current_ph = base['base_ph'] + (time_factor * base['ph_variation']) + (random_variation * 0.05)
        current_ph = max(6.0, min(8.5, current_ph))  # Clamp to realistic range
        
        # Calculate current voltage (correlated with pH)
        # pH 7.0 ≈ 1500mV, varies with pH
        voltage_offset = (current_ph - 7.0) * 50.0  # ~50mV per pH unit
        current_voltage = base['base_voltage'] + voltage_offset + (random_variation * base['voltage_variation'])
        current_voltage = max(800, min(2000, current_voltage))  # Clamp to realistic range
        
        # Temperature with small variations
        current_temp = base['base_temp'] + random.uniform(-0.5, 0.5)
        current_temp = max(20.0, min(30.0, current_temp))  # Clamp to 20-30°C
        
        # Generate dummy calibration coefficients (different for each sensor)
        cal_coeff = self._generate_dummy_calibration(sensor_id)
        
        # Status - all dummy sensors are "connected" and "RUN"
        status = "RUN"
        connection_status = "connected"
        
        # Update last update time
        self._last_update_time[sensor_id] = current_time
        
        return {
            'sensor_id': sensor_id,
            'friendly_name': None,
            'device_id': device_id,  # Unique device_id per sensor
            'hardware_port': f'I2C-0x{48 + (int(sensor_id.split("-")[1]) - 1) % 5:X}-A{(int(sensor_id.split("-")[1]) - 1) % 4}',
            'pH': f"{current_ph:.2f}",
            'temp': f"{current_temp:.1f}",
            'voltage_mv': round(current_voltage, 2),
            'status': status,
            'connection_status': connection_status,
            'is_calibrated': True,
            'calibration_active': False,
            'phCalCoeff': cal_coeff,
            'data_source': 'dummy_sensor',
            'last_seen_at': datetime.now().isoformat(),
        }

    def _generate_dummy_calibration(self, sensor_id: str) -> List[float]:
        """Generate dummy calibration coefficients for a sensor"""
        # Use sensor ID as seed for deterministic but different coefficients per sensor
        random.seed(hash(sensor_id) % 1000)
        
        # Generate 8 coefficients (for 5-point calibration: 4 segments * 2 values each)
        coeff = []
        for i in range(4):
            slope = 0.001 + random.uniform(-0.0001, 0.0001)
            offset = random.uniform(-0.5, 0.5)
            v_end = 1000 + (i + 1) * 400 + random.uniform(-50, 50)
            coeff.extend([slope, offset, v_end])
        
        return coeff

    def generate_all_dummy_sensors(self, count: int = 5) -> Dict[str, Dict]:
        """Generate data for all dummy sensors"""
        sensor_ids = self.generate_dummy_sensor_ids(count)
        sensors_data = {}
        
        for sensor_id in sensor_ids:
            sensors_data[sensor_id] = self.generate_sensor_data(sensor_id)
        
        logger.info(f"Generated {len(sensors_data)} dummy sensors")
        return sensors_data

    def update_all_dummy_sensors(self, existing_sensors: Dict[str, Dict]) -> Dict[str, Dict]:
        """Update existing dummy sensors with new data"""
        updated = {}
        for sensor_id, _ in existing_sensors.items():
            updated[sensor_id] = self.generate_sensor_data(sensor_id)
        return updated

    def reset(self):
        """Reset all base values (useful for testing)"""
        self._sensor_base_values.clear()
        self._last_update_time.clear()
        logger.info("Dummy sensor service reset")


# Global instance
_dummy_service_instance: DummySensorService = None


def get_dummy_sensor_service() -> DummySensorService:
    """Get singleton instance of DummySensorService"""
    global _dummy_service_instance
    if _dummy_service_instance is None:
        _dummy_service_instance = DummySensorService()
    return _dummy_service_instance

