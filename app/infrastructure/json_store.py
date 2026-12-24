"""Small JSON-backed store for instrument configuration and calibration-in-progress state.

Only configuration is written to disk. Live sensor readings are kept in memory
(`update_sensor_data`), so the 5-times-a-second sensor loop never touches the SD card.
"""
import asyncio
import copy
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# Keys that older versions wrote to the file but nothing reads any more.
# Live values (pH, temp, ...) used to be persisted too and went stale; they now live in memory.
_DEAD_KEYS = ("cal_button", "Ro", "R_C", "SENSORSELECT", "temp_vals",
              "first_run_flag", "manual_calibration_flag",
              "pH", "status", "voltage_mv", "temp", "bat", "adc", "sensors_connected",
              "calibration_step", "expected_buffer_ph")

_instance: Optional["JsonStore"] = None


def get_store() -> "JsonStore":
    """The store created at application start-up (for code that is not handed one)."""
    if _instance is None:
        raise RuntimeError("JsonStore has not been created yet")
    return _instance


class JsonStore:
    def __init__(self, path: Path):
        global _instance
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

        self._write_lock = asyncio.Lock()       # one writer at a time
        self._write_task: Optional[asyncio.Task] = None
        self._write_debounce_seconds = 0.5
        self._dirty = False

        # Live readings, never persisted.
        self._sensors: Dict[str, Dict[str, Any]] = {}

        if self.path.exists():
            self._cache = self._read_sync()
        else:
            logger.warning("Data file not found at %s, creating defaults", self.path)
            self._cache = self._defaults()

        changed = self._normalise_loaded_state()
        if changed or not self.path.exists():
            self._write_sync()
        _instance = self

    # -- defaults / loading ------------------------------------------------

    def _defaults(self) -> Dict[str, Any]:
        return {
            "device": "EPT2006",
            "ts": time.time(),
            # Calibration in progress (one at a time, see CalibrationService)
            "calibration_active": False,
            "active_sensor_id": None,
            "calibration_started_by": None,
            "cal_mode": 5,
            "current_buffer_index": 0,
            "bufferValue": [4.01, 6.86, 7.00, 9.18, 10.01],
            "phCalValue": [None] * 5,
            "capture_timestamps": [None] * 5,
            "buffer_values_3pt": [4.01, 7.00, 10.01],
            "buffer_values_5pt": [4.01, 6.86, 7.00, 9.18, 10.01],
            # Result of the most recent calibration (any sensor), kept for the status API
            "phCalCoeff": [],
            "buf_slope": [],
            "slope_total": 0.0,
        }

    def _normalise_loaded_state(self) -> bool:
        """Fill in missing keys and drop state that must not survive a restart."""
        changed = False
        for key, value in self._defaults().items():
            if key not in self._cache:
                self._cache[key] = value
                changed = True
        for key in _DEAD_KEYS + ("sensors",):
            if key in self._cache:
                del self._cache[key]
                changed = True
        # A calibration cannot continue across a restart: the capture flow lives in the UI.
        if self._cache.get("calibration_active") or self._cache.get("active_sensor_id"):
            self._cache.update({
                "calibration_active": False,
                "active_sensor_id": None,
                "calibration_started_by": None,
                "current_buffer_index": 0,
            })
            changed = True
        return changed

    def _read_sync(self) -> Dict[str, Any]:
        try:
            text = self.path.read_text()
            if not text.strip():
                raise ValueError("file is empty")
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError("top level is not an object")
            return data
        except Exception as e:
            # Keep the damaged file for inspection instead of silently overwriting it.
            aside = self.path.with_name(f"{self.path.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}")
            try:
                os.replace(self.path, aside)
                logger.error("Data store %s is unreadable (%s). Moved it to %s and started from defaults.",
                             self.path, e, aside)
            except OSError as move_error:
                logger.error("Data store %s is unreadable (%s) and could not be moved aside: %s",
                             self.path, e, move_error)
            return self._defaults()

    # -- writing -----------------------------------------------------------

    def _write_file(self, json_text: str) -> None:
        """Atomic write: unique temp file in the same directory, fsync, then replace."""
        fd, tmp_name = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w") as f:
                f.write(json_text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, self.path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _write_sync(self) -> None:
        try:
            self._write_file(json.dumps(self._cache, indent=2))
            self._dirty = False
        except Exception as e:
            logger.error("Error writing data store: %s", e)

    async def _write_now(self) -> None:
        async with self._write_lock:
            if not self._dirty:
                return
            # Snapshot under the lock; changes made while writing set _dirty again.
            json_text = json.dumps(self._cache, indent=2)
            self._dirty = False
            try:
                await asyncio.to_thread(self._write_file, json_text)
            except Exception as e:
                self._dirty = True
                logger.error("Error writing data store: %s", e)

    def _schedule_write(self) -> None:
        """Write once, shortly after the last change. A pending write is left alone:
        it serialises the cache when it fires, so it always includes the newest data."""
        self._dirty = True
        if self._write_task and not self._write_task.done():
            return

        async def _debounced():
            await asyncio.sleep(self._write_debounce_seconds)
            await self._write_now()

        self._write_task = asyncio.create_task(_debounced())

    async def flush(self) -> None:
        """Write any pending changes now (call on shutdown and after critical changes)."""
        task = self._write_task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await self._write_now()

    async def close(self) -> None:
        await self.flush()

    # -- persisted configuration -------------------------------------------

    def get_all(self) -> Dict[str, Any]:
        """Copy of the persisted state plus the live sensor readings under "sensors"."""
        data = copy.deepcopy(self._cache)
        data["sensors"] = copy.deepcopy(self._sensors)
        return data

    def get(self, key: str, default: Any = None) -> Any:
        return copy.deepcopy(self._cache.get(key, default))

    async def set_many(self, updates: Dict[str, Any], immediate: bool = False) -> None:
        self._cache.update(copy.deepcopy(updates))
        self._schedule_write()
        if immediate:
            await self.flush()

    async def set_field(self, key: str, value: Any) -> None:
        await self.set_many({key: value})

    async def update_device_id(self, device_id: str) -> None:
        await self.set_many({"device": device_id})

    # -- live sensor readings (memory only) --------------------------------

    async def update_sensor_data(self, sensor_id: str, sensor_data: Dict[str, Any]) -> None:
        current = self._sensors.get(sensor_id)
        if current is None:
            current = {
                "sensor_id": sensor_id,
                "friendly_name": None,
                "hardware_port": None,
                "pH": "0.00",
                "temp": "0.0",
                "voltage_mv": 0.0,
                "status": "UNKNOWN",
                "is_calibrated": False,
                "calibration_active": False,
                "connection_status": "offline",
                "phCalCoeff": [],
                "data_source": "unknown",
            }
            self._sensors[sensor_id] = current
        current.update(sensor_data)

    async def get_sensor_data(self, sensor_id: str) -> Dict[str, Any]:
        return copy.deepcopy(self._sensors.get(sensor_id, {}))

    async def get_all_sensors(self) -> Dict[str, Dict[str, Any]]:
        return copy.deepcopy(self._sensors)

    def retain_sensors(self, sensor_ids) -> None:
        """Forget live data for sensors that are no longer configured."""
        keep = set(sensor_ids)
        for sensor_id in list(self._sensors):
            if sensor_id not in keep:
                del self._sensors[sensor_id]

    async def set_sensor_calibration(self, sensor_id: str, coefficients: list, is_active: bool = False) -> None:
        """Reflect a new calibration in the live data until the sensor loop refreshes it."""
        if sensor_id in self._sensors:
            self._sensors[sensor_id]["phCalCoeff"] = list(coefficients)
            self._sensors[sensor_id]["is_calibrated"] = any(c != 0 for c in coefficients)
            self._sensors[sensor_id]["calibration_active"] = is_active

    async def set_active_calibration_sensor(self, sensor_id: Optional[str] = None) -> None:
        self._cache["active_sensor_id"] = sensor_id
        for sid, sensor in self._sensors.items():
            sensor["calibration_active"] = (sid == sensor_id)
        self._schedule_write()
        await self.flush()

    async def get_active_calibration_sensor(self) -> Optional[str]:
        return self._cache.get("active_sensor_id")
