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
        if not self.path.exists():
            self._write_sync(self._defaults())
        self.data: Dict[str, Any] = self._read_sync()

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
            "use_dummy_data": True,
            "calibration_active": False,
            "calibration_step": None,
            "expected_buffer_ph": None,
            "cal_mode": 5,
            "current_buffer_index": 0,
            "bufferValue": [4.01, 6.86, 7.00, 9.18, 10.01],
            "phCalValue": [0.0]*5,
            "phCalCoeff": [0.0]*8,
            "buf_slope": [0.0]*4,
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
        try:
            return json.loads(self.path.read_text())
        except Exception as e:
            logger.error(f"Error reading JSON: {e}")
            data = self._defaults()
            self._write_sync(data)
            return data

    def _write_sync(self, data: Dict[str, Any]) -> None:
        try:
            # Ensure data is JSON serializable before writing
            json_str = json.dumps(data, indent=2)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json_str)
            tmp.replace(self.path)
        except Exception as e:
            logger.error(f"Error writing JSON: {e}")

    def get_all(self) -> Dict[str, Any]:
        """Return a copy of all data, ensuring it's JSON-safe"""
        return json.loads(json.dumps(self.data))

    async def set_many(self, updates: Dict[str, Any]) -> None:
        async with self._lock:
            self.data.update(updates)
            self._write_sync(self.data)

    async def set_field(self, key: str, value: Any) -> None:
        async with self._lock:
            self.data[key] = value
            self._write_sync(self.data)

    def set_field_sync(self, key: str, value: Any) -> None:
        self.data[key] = value
        self._write_sync(self.data)