"""Calibration workflow for one sensor at a time: start -> capture each buffer -> finalize.

The in-progress state lives in the JSON store. Nothing here writes to the database;
the route does that and only then calls `commit()` so the store and the database
cannot disagree.
"""
from datetime import datetime
from typing import Dict, List, Optional

from ..config import settings
from ..domain.calibration_engine import (
    BUFFER_COUNTS, CalibrationEngine, CalibrationError, CalibrationResult, SLOPE_BANDS,
)
from ..infrastructure.json_store import JsonStore

# A reading is "stable" when the recent smoothed voltages span less than this
# (about 0.013 pH for the amplified electrode).
STABILITY_THRESHOLD_MV: float = float(getattr(settings, "CAPTURE_STABILITY_MV", 3.0))


class CalibrationStateError(Exception):
    """The request does not fit the current calibration state.

    `status_code` is the HTTP status the route should answer with.
    """

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class CalibrationService:
    def __init__(self, store: JsonStore, engine: CalibrationEngine):
        self.store = store
        self.engine = engine

    # -- state helpers -----------------------------------------------------

    def active_sensor_id(self) -> Optional[str]:
        if not self.store.get("calibration_active", False):
            return None
        return self.store.get("active_sensor_id")

    def started_by(self) -> Optional[int]:
        return self.store.get("calibration_started_by")

    def _require_active(self, sensor_id: str) -> None:
        active = self.active_sensor_id()
        if active is None:
            raise CalibrationStateError("No calibration is in progress", 409)
        if active != sensor_id:
            raise CalibrationStateError(
                f"Sensor {sensor_id} is not being calibrated (active: {active})", 409)

    # -- workflow ----------------------------------------------------------

    async def start(self, sensor_id: str, mode: str, buffers: List[float], user_id: Optional[int]) -> Dict:
        active = self.active_sensor_id()
        if active is not None and active != sensor_id:
            raise CalibrationStateError(
                f"Sensor {active} is being calibrated. Finish or cancel it first.", 409)
        count = BUFFER_COUNTS[mode]
        await self.store.set_many({
            "bufferValue": list(buffers),
            "cal_mode": count,
            "calibration_active": True,
            "calibration_started_by": user_id,
            "calibration_started_at": datetime.now().isoformat(),
            "current_buffer_index": 0,
            "phCalValue": [None] * count,
            "capture_timestamps": [None] * count,
        })
        await self.store.set_active_calibration_sensor(sensor_id)
        return {"success": True, "mode": mode, "buffers": list(buffers), "sensor_id": sensor_id}

    async def capture(self, sensor_id: str, buffer_index: int) -> Dict:
        """Record the sensor's current voltage for one buffer step."""
        self._require_active(sensor_id)
        state = self.store.get_all()
        count = state.get("cal_mode", 5)
        buffers: List[float] = state.get("bufferValue", [])
        if not 0 <= buffer_index < count or buffer_index >= len(buffers):
            raise CalibrationStateError(f"Invalid buffer_index. Must be 0-{count - 1}", 400)

        reading = await self.store.get_sensor_data(sensor_id)
        voltage_mv = reading.get("voltage_mv")
        connected = reading.get("connection_status") in ("connected", "online")
        if not connected or not isinstance(voltage_mv, (int, float)) or voltage_mv <= 0:
            raise CalibrationStateError(
                f"Sensor {sensor_id} has no live reading. Check the probe connection.", 409)
        if not reading.get("is_stable", False):
            spread = reading.get("stability_mv")
            detail = f" (varying by {spread:.1f} mV)" if isinstance(spread, (int, float)) else ""
            raise CalibrationStateError(
                f"Reading not stable{detail}. Wait for it to settle and capture again.", 409)

        voltages = list(state.get("phCalValue") or [None] * count)
        timestamps = list(state.get("capture_timestamps") or [None] * count)
        voltages += [None] * (count - len(voltages))
        timestamps += [None] * (count - len(timestamps))
        captured_at = datetime.now().isoformat()
        voltages[buffer_index] = float(voltage_mv)
        timestamps[buffer_index] = captured_at
        await self.store.set_many({
            "phCalValue": voltages,
            "capture_timestamps": timestamps,
            "current_buffer_index": min(buffer_index + 1, count),
        }, immediate=True)

        buffer_ph = buffers[buffer_index]
        return {
            "success": True,
            "buffer_index": buffer_index,
            "buffer_ph": buffer_ph,
            "captured_voltage": float(voltage_mv),
            "captured_at": captured_at,
            "captured_count": sum(v is not None for v in voltages),
            "total_buffers": count,
            "message": f"Captured buffer {buffer_index + 1}: pH {buffer_ph} -> {voltage_mv:.2f} mV",
            "data_source": reading.get("data_source", "real_sensor"),
            "sensor_id": sensor_id,
        }

    async def compute(self, sensor_id: str) -> Dict:
        """Work out the calibration from the captured points without changing any state.

        Raises CalibrationStateError (wrong state) or CalibrationError (bad data); in
        both cases the calibration stays active so the operator can recapture or cancel.
        """
        self._require_active(sensor_id)
        state = self.store.get_all()
        count = state.get("cal_mode", 5)
        buffers: List[float] = list(state.get("bufferValue", []))[:count]
        voltages: List[Optional[float]] = list(state.get("phCalValue") or [])[:count]
        timestamps: List[Optional[str]] = list(state.get("capture_timestamps") or [])[:count]
        voltages += [None] * (count - len(voltages))
        timestamps += [None] * (count - len(timestamps))

        missing = [i + 1 for i, v in enumerate(voltages) if v is None]
        if len(buffers) != count or missing:
            raise CalibrationError(
                "Not all buffer points captured"
                + (f" (missing step {', '.join(map(str, missing))})" if missing else ""))

        reading = await self.store.get_sensor_data(sensor_id)
        temperature: Optional[float] = None
        if not reading.get("temp_is_fallback", True):
            try:
                temperature = float(reading.get("temp"))
            except (TypeError, ValueError):
                temperature = None

        result: CalibrationResult = self.engine.calculate(buffers, voltages, temperature_c=temperature)
        return {
            "sensor_id": sensor_id,
            "mode": f"{count}_point",
            "result": result,
            "temperature": temperature,
            "points": [
                {"step": i, "buffer_ph": buffers[i], "buffer_name": f"pH {buffers[i]:.2f}",
                 "captured_voltage": voltages[i], "datetime": timestamps[i] or datetime.now().isoformat()}
                for i in range(count)
            ],
        }

    async def commit(self, sensor_id: str, result: CalibrationResult) -> None:
        """Close the calibration after the database has accepted it."""
        coefficients = result.calibration.to_flat()
        await self.store.set_many({
            "phCalCoeff": coefficients,
            "buf_slope": result.segment_slopes_ph_per_mv,
            "slope_total": result.slope_pct,
            "calibration_active": False,
            "calibration_started_by": None,
            "current_buffer_index": 0,
            "calibration_completed": True,
            "last_calibration_timestamp": datetime.now().isoformat(),
            "last_calibration_mode": f"{len(coefficients) // 3 + 1}_point",
        })
        await self.store.set_sensor_calibration(sensor_id, coefficients, is_active=False)
        await self.store.set_active_calibration_sensor(None)

    async def cancel(self) -> Dict:
        """Abandon the calibration in progress (if any)."""
        count = self.store.get("cal_mode", 5)
        await self.store.set_many({
            "calibration_active": False,
            "calibration_started_by": None,
            "current_buffer_index": 0,
            "phCalValue": [None] * count,
            "capture_timestamps": [None] * count,
        })
        await self.store.set_active_calibration_sensor(None)
        return {"success": True, "message": "Calibration cancelled"}

    @staticmethod
    def slope_bands() -> Dict:
        return SLOPE_BANDS
