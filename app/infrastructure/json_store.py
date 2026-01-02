# backend/app/infrastructure/json_store.py
import asyncio, json, time
from pathlib import Path
from typing import Any, Dict
import logging
import os

logger = logging.getLogger(__name__)


class JsonStore:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        
        # In-memory cache to avoid frequent disk reads
        self._cache: Dict[str, Any] = {}
        self._cache_dirty = False
        self._write_task: asyncio.Task | None = None
        self._write_lock = asyncio.Lock()
        self._write_debounce_seconds = 0.5  # Batch writes within 0.5 seconds

        # Initialize with fresh read (synchronous for __init__)
        if not self.path.exists():
            print(f"⚠️ Data file not found at {self.path}, creating defaults.")
            self._cache = self._defaults()
            self._write_sync(self._cache)
        else:
            self._cache = self._read_sync()

        # Backfill missing keys
        defaults = self._defaults()
        dirty = False

        # Backfill buffer values for backward compatibility
        if "buffer_values_5pt" not in self._cache:
            existing_buffers = self._cache.get("bufferValue", [])
            if isinstance(existing_buffers, list) and len(existing_buffers) == 5:
                self._cache["buffer_values_5pt"] = existing_buffers
            else:
                self._cache["buffer_values_5pt"] = defaults["buffer_values_5pt"]
            dirty = True

        if "buffer_values_3pt" not in self._cache:
            existing_3pt = self._cache.get("bufferValue3", [])
            if isinstance(existing_3pt, list) and len(existing_3pt) == 3:
                self._cache["buffer_values_3pt"] = existing_3pt
            else:
                self._cache["buffer_values_3pt"] = defaults["buffer_values_3pt"]
            dirty = True

        # Backfill multi-sensor structure
        if "sensors" not in self._cache:
            self._cache["sensors"] = {}
            dirty = True

        # Migrate single-sensor data to multi-sensor if needed
        if "pH" in self._cache and not self._cache["sensors"]:
            # Migrate existing single sensor to PH-001
            self._cache["sensors"]["PH-001"] = {
                "sensor_id": "PH-001",
                "friendly_name": None,
                "hardware_port": "I2C-0x48-A2",  # Legacy default
                "pH": self._cache.get("pH", "7.00"),
                "temp": self._cache.get("temp", "25.0"),
                "voltage_mv": self._cache.get("voltage_mv", 0.0),
                "status": self._cache.get("status", "RUN"),
                "is_calibrated": len(self._cache.get("phCalCoeff", [])) > 0,
                "calibration_active": self._cache.get("calibration_active", False),
                "connection_status": "connected" if self._cache.get("status") == "RUN" else "disconnected",
                "phCalCoeff": self._cache.get("phCalCoeff", [0.0] * 8),
                "data_source": "real_sensor"
            }
            dirty = True

        if dirty:
            self._write_sync(self._cache)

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
        """Synchronous read from disk (used only during initialization)"""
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

    async def _read_async(self) -> Dict[str, Any]:
        """Async read from disk using thread pool"""
        try:
            # Run file read in thread pool to avoid blocking
            def _read_file():
                if not self.path.exists():
                    return self._defaults()
                text = self.path.read_text()
                if not text.strip():
                    return self._defaults()
                return json.loads(text)
            
            data = await asyncio.to_thread(_read_file)
            return data
        except Exception as e:
            logger.error(f"Error reading JSON: {e}")
            return self._defaults()

    def _write_sync(self, data: Dict[str, Any]) -> None:
        """Synchronous write (used only during initialization)"""
        try:
            json_str = json.dumps(data, indent=2)

            # Write to temp file first
            tmp = self.path.with_suffix(".tmp")
            with open(tmp, 'w') as f:
                f.write(json_str)
                f.flush()
                os.fsync(f.fileno())  # Force write to disk

            # Atomic rename
            tmp.replace(self.path)

        except Exception as e:
            logger.error(f"Error writing JSON: {e}")
            print(f"❌ Error writing JSON: {e}")

    async def _write_async(self, data: Dict[str, Any], force_immediate: bool = False) -> None:
        """Async write with debouncing to batch multiple writes"""
        async with self._write_lock:
            # Cancel any pending write task
            if self._write_task and not self._write_task.done():
                self._write_task.cancel()
                try:
                    await self._write_task
                except asyncio.CancelledError:
                    pass

            if force_immediate:
                # Write immediately (for critical operations)
                await self._do_write(data)
            else:
                # Schedule write with debounce
                async def _debounced_write():
                    await asyncio.sleep(self._write_debounce_seconds)
                    await self._do_write(data)
                
                self._write_task = asyncio.create_task(_debounced_write())

    async def _do_write(self, data: Dict[str, Any]) -> None:
        """Actually perform the write operation"""
        try:
            json_str = json.dumps(data, indent=2)

            # Run file write in thread pool to avoid blocking
            def _write_file():
                tmp = self.path.with_suffix(".tmp")
                with open(tmp, 'w') as f:
                    f.write(json_str)
                    f.flush()
                    os.fsync(f.fileno())  # Force write to disk
                tmp.replace(self.path)

            await asyncio.to_thread(_write_file)
            self._cache_dirty = False
        except Exception as e:
            logger.error(f"Error writing JSON: {e}")
            print(f"❌ Error writing JSON: {e}")

    def get_all(self) -> Dict[str, Any]:
        """Get all data from cache (fast, no disk I/O)"""
        # Return a deep copy to prevent external modifications
        return json.loads(json.dumps(self._cache))
    
    async def refresh_from_disk(self) -> None:
        """Manually refresh cache from disk (for debugging/recovery)"""
        async with self._lock:
            self._cache = await self._read_async()

    async def set_many(self, updates: Dict[str, Any]) -> None:
        async with self._lock:
            # Update cache
            self._cache.update(updates)
            self._cache_dirty = True
            # Schedule async write (batched)
            await self._write_async(self._cache)

    async def set_field(self, key: str, value: Any) -> None:
        async with self._lock:
            # Update cache
            self._cache[key] = value
            self._cache_dirty = True
            # Schedule async write (batched)
            await self._write_async(self._cache)

    async def update_device_id(self, device_id: str) -> None:
        """Update device ID in the store"""
        async with self._lock:
            self._cache["device"] = device_id
            self._cache_dirty = True
            # Schedule async write (batched)
            await self._write_async(self._cache)

    # ============================================
    # MULTI-SENSOR METHODS
    # ============================================

    async def update_sensor_data(self, sensor_id: str, sensor_data: Dict[str, Any]) -> None:
        """Update data for a specific sensor"""
        async with self._lock:
            if "sensors" not in self._cache:
                self._cache["sensors"] = {}

            # Get existing sensor data or create new
            if sensor_id not in self._cache["sensors"]:
                self._cache["sensors"][sensor_id] = {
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
            self._cache["sensors"][sensor_id].update(sensor_data)
            self._cache_dirty = True
            # Schedule async write (batched) - this will batch multiple sensor updates
            await self._write_async(self._cache)

    async def get_sensor_data(self, sensor_id: str) -> Dict[str, Any]:
        """Get data for a specific sensor (from cache, fast)"""
        return self._cache.get("sensors", {}).get(sensor_id, {})

    async def get_all_sensors(self) -> Dict[str, Dict[str, Any]]:
        """Get data for all sensors (from cache, fast)"""
        return self._cache.get("sensors", {}).copy()

    async def set_sensor_calibration(self, sensor_id: str, coefficients: list, is_active: bool = False) -> None:
        """Set calibration coefficients for a specific sensor"""
        async with self._lock:
            if "sensors" not in self._cache:
                self._cache["sensors"] = {}

            if sensor_id in self._cache["sensors"]:
                self._cache["sensors"][sensor_id]["phCalCoeff"] = coefficients
                self._cache["sensors"][sensor_id]["is_calibrated"] = len(coefficients) > 0 and any(
                    c != 0 for c in coefficients)
                self._cache["sensors"][sensor_id]["calibration_active"] = is_active
                self._cache_dirty = True
                # Write immediately for calibration (critical operation)
                await self._write_async(self._cache, force_immediate=True)

    async def set_active_calibration_sensor(self, sensor_id: str = None) -> None:
        """Set which sensor is currently being calibrated"""
        async with self._lock:
            self._cache["active_sensor_id"] = sensor_id

            # Update calibration_active status for all sensors
            if "sensors" in self._cache:
                for sid, sensor in self._cache["sensors"].items():
                    sensor["calibration_active"] = (sid == sensor_id)
            
            self._cache_dirty = True
            # Write immediately for calibration (critical operation)
            await self._write_async(self._cache, force_immediate=True)

    async def get_active_calibration_sensor(self) -> str:
        """Get which sensor is currently being calibrated (from cache, fast)"""
        return self._cache.get("active_sensor_id")

    async def remove_sensor(self, sensor_id: str) -> None:
        """Remove a sensor from the store"""
        async with self._lock:
            if "sensors" in self._cache and sensor_id in self._cache["sensors"]:
                del self._cache["sensors"][sensor_id]

            # Clear active sensor if it was this one
            if self._cache.get("active_sensor_id") == sensor_id:
                self._cache["active_sensor_id"] = None

            self._cache_dirty = True
            # Schedule async write (batched)
            await self._write_async(self._cache)