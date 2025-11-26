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
        }

    def _read_sync(self) -> Dict[str, Any]:
        """ALWAYS read from disk - never use cached data"""
        try:
            text = self.path.read_text()
            if not text.strip():
                return self._defaults()
            data = json.loads(text)
            # print(f"📖 Read from disk: {self.path}")
            # print(f"  buffer_values_3pt: {data.get('buffer_values_3pt')}")
            # print(f"  buffer_values_5pt: {data.get('buffer_values_5pt')}")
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

            # print(f"💾 Wrote to disk: {self.path}")
            # print(f"  buffer_values_3pt: {data.get('buffer_values_3pt')}")
            # print(f"  buffer_values_5pt: {data.get('buffer_values_5pt')}")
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