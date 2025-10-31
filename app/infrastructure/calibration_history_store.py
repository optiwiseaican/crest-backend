import json
import asyncio
from pathlib import Path
from typing import List, Optional, Dict, Any
import logging

logger = logging.getLogger(__name__)


class CalibrationHistoryStore:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()

        if not self.path.exists():
            self._write_sync({"calibrations": []})

    def _read_sync(self) -> Dict[str, Any]:
        try:
            return json.loads(self.path.read_text())
        except Exception as e:
            logger.error(f"Error reading calibration history: {e}")
            return {"calibrations": []}

    def _write_sync(self, data: Dict[str, Any]) -> None:
        try:
            json_str = json.dumps(data, indent=2)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json_str)
            tmp.replace(self.path)
        except Exception as e:
            logger.error(f"Error writing calibration history: {e}")

    async def save_calibration(self, calibration: Dict[str, Any]) -> bool:
        async with self._lock:
            try:
                data = self._read_sync()
                data["calibrations"].insert(0, calibration)
                self._write_sync(data)
                return True
            except Exception as e:
                logger.error(f"Error saving calibration: {e}")
                return False

    async def get_all(self) -> List[Dict[str, Any]]:
        async with self._lock:
            data = self._read_sync()
            return data.get("calibrations", [])

    async def get_last(self) -> Optional[Dict[str, Any]]:
        async with self._lock:
            data = self._read_sync()
            calibrations = data.get("calibrations", [])
            return calibrations[0] if calibrations else None

    async def delete_by_id(self, calibration_id: str) -> bool:
        async with self._lock:
            try:
                data = self._read_sync()
                original_len = len(data["calibrations"])
                data["calibrations"] = [
                    cal for cal in data["calibrations"]
                    if cal.get("id") != calibration_id
                ]
                if len(data["calibrations"]) < original_len:
                    self._write_sync(data)
                    return True
                return False
            except Exception as e:
                logger.error(f"Error deleting calibration: {e}")
                return False

    async def clear_all(self) -> bool:
        async with self._lock:
            try:
                self._write_sync({"calibrations": []})
                return True
            except Exception as e:
                logger.error(f"Error clearing history: {e}")
                return False