# backend/app/infrastructure/json_store.py
import asyncio, json, time
from pathlib import Path
from typing import Any, Dict
import logging

logger = logging.getLogger(__name__)


class JsonStore:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()

        # Initialize with fresh read
        if not self.path.exists():
            print(f"⚠️ Data file not found at {self.path}, creating defaults.")
            self.data = self._defaults()
            self._write_sync(self.data)
        else:
            self.data = self._read_sync()

        # Backfill missing keys
        defaults = self._defaults()
        dirty = False

        # Backfill buffer values for backward compatibility
        if "buffer_values_5pt" not in self.data:
            existing_buffers = self.data.get("bufferValue", [])
            if isinstance(existing_buffers, list) and len(existing_buffers) == 5:
                self.data["buffer_values_5pt"] = existing_buffers
            else:
                self.data["buffer_values_5pt"] = defaults["buffer_values_5pt"]
            dirty = True

        if "buffer_values_3pt" not in self.data:
            existing_3pt = self.data.get("bufferValue3", [])
            if isinstance(existing_3pt, list) and len(existing_3pt) == 3:
                self.data["buffer_values_3pt"] = existing_3pt
            else:
                self.data["buffer_values_3pt"] = defaults["buffer_values_3pt"]
            dirty = True

        # Backfill multi-sensor structure
        if "sensors" not in self.data:
            self.data["sensors"] = {}
            dirty = True

        # Migrate single-sensor data to multi-sensor if needed
        if "pH" in self.data and not self.data["sensors"]:
            # Migrate existing single sensor to PH-001
            self.data["sensors"]["PH-001"] = {
                "sensor_id": "PH-001",
                "friendly_name": None,
                "hardware_port": "I2C-0x48-A2",  # Legacy default
                "pH": self.data.get("pH", "7.00"),
                "temp": self.data.get("temp", "25.0"),
                "voltage_mv": self.data.get("voltage_mv", 0.0),
                "status": self.data.get("status", "RUN"),
                "is_calibrated": len(self.data.get("phCalCoeff", [])) > 0,
                "calibration_active": self.data.get("calibration_active", False),
                "connection_status": "connected" if self.data.get("status") == "RUN" else "disconnected",
                "phCalCoeff": self.data.get("phCalCoeff", [0.0] * 8),
                "data_source": "real_sensor"
            }
            dirty = True

        if dirty:
            self._write_sync(self.data)

    def _defaults(self) -> Dict[str, Any]:
        return {
            "device": "EPT2006",
            "status": "RUN",
            "pH": "7.00",
            "voltage_mv": 0.0,
            "temp": "28.0",
            "bat": "3.90",
            "cal_button": 0,
            "temp_vals": {"room": "25.0"},
            "ts": time.time(),

            # Legacy calibration fields (kept for backward compatibility)
            "calibration_active": False,
            "calibration_step": None,
            "expected_buffer_ph": None,
            "cal_mode": 5,
            "current_buffer_index": 0,
            "bufferValue": [4.01, 6.86, 7.00, 9.18, 10.01],
            "buffer_values_3pt": [4.01, 7.00, 10.01],
            "buffer_values_5pt": [4.01, 6.86, 7.00, 9.18, 10.01],
            "phCalValue": [0.0] * 5,
            "phCalCoeff": [0.0] * 8,
            "buf_slope": [0.0] * 4,
            "slope_total": 0.0,
            "first_run_flag": 1,
            "manual_calibration_flag": 0,
            "Ro": 0,
            "R_C": 0,
            "SENSORSELECT": 0,
            "adc": {"ain0_samples": [], "ain0_avg": 0, "volt": 0.0},
            "sensors_connected": {"ph": False, "ec": False, "do": False},

            # Multi-sensor structure
            "sensors": {},
            "active_sensor_id": None,  # For calibration - which sensor is being calibrated
        }

    def _read_sync(self) -> Dict[str, Any]:
        """ALWAYS read from disk - never use cached data"""
        try:
            text = self.path.read_text()
            if not text.strip():
                return self._defaults()
            data = json.loads(text)
            return data
        except Exception as e:
            print(f"❌ Error reading JSON store from {self.path}: {e}")
            logger.error(f"Error reading JSON: {e}")
            return self._defaults()

    def _write_sync(self, data: Dict[str, Any]) -> None:
        """Write with fsync to ensure data hits disk"""
        try:
            json_str = json.dumps(data, indent=2)

            # Write to temp file first
            tmp = self.path.with_suffix(".tmp")
            with open(tmp, 'w') as f:
                f.write(json_str)
                f.flush()
                import os
                os.fsync(f.fileno())  # Force write to disk

            # Atomic rename
            tmp.replace(self.path)

        except Exception as e:
            logger.error(f"Error writing JSON: {e}")
            print(f"❌ Error writing JSON: {e}")

    def get_all(self) -> Dict[str, Any]:
        """ALWAYS read fresh from disk"""
        self.data = self._read_sync()
        return json.loads(json.dumps(self.data))

    async def set_many(self, updates: Dict[str, Any]) -> None:
        async with self._lock:
            # Read fresh data first
            self.data = self._read_sync()
            # Apply updates
            self.data.update(updates)
            # Write back
            self._write_sync(self.data)

    async def set_field(self, key: str, value: Any) -> None:
        async with self._lock:
            # Read fresh data first
            self.data = self._read_sync()
            # Apply update
            self.data[key] = value
            # Write back
            self._write_sync(self.data)

    async def update_device_id(self, device_id: str) -> None:
        """Update device ID in the store"""
        async with self._lock:
            self.data = self._read_sync()
            self.data["device"] = device_id
            self._write_sync(self.data)

    # ============================================
    # MULTI-SENSOR METHODS
    # ============================================

    async def update_sensor_data(self, sensor_id: str, sensor_data: Dict[str, Any]) -> None:
        """Update data for a specific sensor"""
        async with self._lock:
            self.data = self._read_sync()

            if "sensors" not in self.data:
                self.data["sensors"] = {}

            # Get existing sensor data or create new
            if sensor_id not in self.data["sensors"]:
                self.data["sensors"][sensor_id] = {
                    "sensor_id": sensor_id,
                    "friendly_name": None,
                    "hardware_port": None,
                    "pH": "0.00",
                    "temp": "0.0",
                    "voltage_mv": 0.0,
                    "status": "UNKNOWN",
                    "is_calibrated": False,
                    "calibration_active": False,
                    "connection_status": "disconnected",
                    "phCalCoeff": [0.0] * 8,
                    "data_source": "unknown"
                }

            # Update with new data
            self.data["sensors"][sensor_id].update(sensor_data)

            # Write back
            self._write_sync(self.data)

    async def get_sensor_data(self, sensor_id: str) -> Dict[str, Any]:
        """Get data for a specific sensor"""
        self.data = self._read_sync()
        return self.data.get("sensors", {}).get(sensor_id, {})

    async def get_all_sensors(self) -> Dict[str, Dict[str, Any]]:
        """Get data for all sensors"""
        self.data = self._read_sync()
        return self.data.get("sensors", {})

    async def set_sensor_calibration(self, sensor_id: str, coefficients: list, is_active: bool = False) -> None:
        """Set calibration coefficients for a specific sensor"""
        async with self._lock:
            self.data = self._read_sync()

            if "sensors" not in self.data:
                self.data["sensors"] = {}

            if sensor_id in self.data["sensors"]:
                self.data["sensors"][sensor_id]["phCalCoeff"] = coefficients
                self.data["sensors"][sensor_id]["is_calibrated"] = len(coefficients) > 0 and any(
                    c != 0 for c in coefficients)
                self.data["sensors"][sensor_id]["calibration_active"] = is_active

            self._write_sync(self.data)

    async def set_active_calibration_sensor(self, sensor_id: str = None) -> None:
        """Set which sensor is currently being calibrated"""
        async with self._lock:
            self.data = self._read_sync()
            self.data["active_sensor_id"] = sensor_id

            # Update calibration_active status for all sensors
            if "sensors" in self.data:
                for sid, sensor in self.data["sensors"].items():
                    sensor["calibration_active"] = (sid == sensor_id)

            self._write_sync(self.data)

    async def get_active_calibration_sensor(self) -> str:
        """Get which sensor is currently being calibrated"""
        self.data = self._read_sync()
        return self.data.get("active_sensor_id")

    async def remove_sensor(self, sensor_id: str) -> None:
        """Remove a sensor from the store"""
        async with self._lock:
            self.data = self._read_sync()

            if "sensors" in self.data and sensor_id in self.data["sensors"]:
                del self.data["sensors"][sensor_id]

            # Clear active sensor if it was this one
            if self.data.get("active_sensor_id") == sensor_id:
                self.data["active_sensor_id"] = None

            self._write_sync(self.data)