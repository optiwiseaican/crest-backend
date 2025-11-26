# backend/app/services/calibration_service.py
import random
from typing import Dict, List
from datetime import datetime
from ..infrastructure.json_store import JsonStore
from ..domain.calibration_engine import CalibrationEngine


class CalibrationService:
    def __init__(self, store: JsonStore, engine: CalibrationEngine):
        self.store = store
        self.engine = engine

    async def start(self, mode_label: str = "5_point") -> Dict:
        # Mode validation happens in route now
        return {"success": True}

    async def capture(self, buffer_index: int, buffer_ph: float) -> Dict:
        state = self.store.get_all()
        if not state.get("calibration_active", False):
            return {"error": "Calibration not active"}

        cal_mode = state.get("cal_mode", 5)
        if buffer_index < 0 or buffer_index >= cal_mode:
            return {"error": f"Invalid buffer_index. Must be 0-{cal_mode - 1}"}

        from ..domain.adc import read_adc_voltage_mv
        voltage_mv = read_adc_voltage_mv()
        voltage_mv += random.uniform(-0.5, 0.5)

        arr = state.get("phCalValue", [0.0] * cal_mode).copy()
        arr[buffer_index] = voltage_mv
        await self.store.set_field("phCalValue", arr)
        await self.store.set_field("current_buffer_index", buffer_index + 1)

        return {
            "success": True,
            "buffer_index": buffer_index,
            "buffer_ph": buffer_ph,
            "captured_voltage": voltage_mv,
            "message": f"Captured buffer {buffer_index}: {buffer_ph} pH → {voltage_mv:.2f} mV",
            "data_source": "real_sensor"
        }

    async def finalize(self) -> Dict:
        state = self.store.get_all()
        if not state.get("calibration_active", False):
            return {"error": "Calibration not active"}

        buffer_phs: List[float] = state.get("bufferValue", [])
        voltages: List[float] = state.get("phCalValue", [])
        cal_mode = state.get("cal_mode", 5)

        if len(voltages) < cal_mode or any(v == 0.0 for v in voltages[:cal_mode]):
            await self.store.set_many({
                "calibration_active": False,
                "current_buffer_index": 0
            })
            return {"error": "Not all buffer points captured"}

        coeffs, slopes, slope_pct = self.engine.calculate_coefficients(
            buffer_phs[:cal_mode],
            voltages[:cal_mode]
        )

        await self.store.set_many({
            "phCalCoeff": coeffs,
            "buf_slope": slopes,
            "slope_total": slope_pct,
            "calibration_active": False,
            "first_run_flag": 0,
            "current_buffer_index": 0,
            "calibration_completed": True,
            "last_calibration_timestamp": datetime.now().isoformat(),
            "last_calibration_mode": f"{cal_mode}_point"
        })

        return {
            "success": True,
            "coefficients": coeffs,
            "slopes": slopes,
            "slope_average": slope_pct,
            "message": f"Calibration completed! Average slope: {slope_pct:.1f}%"
        }

    async def cancel(self) -> Dict:
        state = self.store.get_all()
        cal_mode = state.get("cal_mode", 5)
        await self.store.set_many({
            "calibration_active": False,
            "current_buffer_index": 0,
            "phCalValue": [0.0] * cal_mode
        })
        return {"success": True, "message": "Calibration cancelled"}

    async def get_calibration_info(self) -> Dict:
        state = self.store.get_all()
        is_calibrated = state.get("calibration_completed", False)
        last_cal = state.get("last_calibration_timestamp")
        slope_pct = state.get("slope_total", 0.0)
        cal_mode = state.get("last_calibration_mode", "5_point")

        info = {
            "is_calibrated": is_calibrated,
            "last_calibration": last_cal,
            "slope_percentage": slope_pct,
            "formula": "pH = m × V + c (piecewise linear)",
            "mode": cal_mode
        }

        if last_cal:
            try:
                cal_time = datetime.fromisoformat(last_cal)
                age = datetime.now() - cal_time

                if age.days > 0:
                    info["calibration_age"] = f"{age.days} days ago"
                elif age.seconds > 3600:
                    info["calibration_age"] = f"{age.seconds // 3600} hours ago"
                else:
                    info["calibration_age"] = f"{age.seconds // 60} minutes ago"
            except:
                info["calibration_age"] = "unknown"

        return info