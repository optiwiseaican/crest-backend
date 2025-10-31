import random
from typing import Dict, List
from datetime import datetime
from ..infrastructure.json_store import JsonStore
from ..domain.calibration_engine import CalibrationEngine
from ..domain.dummy_voltage import DummyVoltageGenerator


class CalibrationService:
    def __init__(self, store: JsonStore, engine: CalibrationEngine, dummy: DummyVoltageGenerator):
        self.store = store
        self.engine = engine
        self.dummy = dummy

    async def start(self, mode_label: str = "5_point") -> Dict:
        if mode_label != "5_point":
            return {"error": "Only 5_point calibration is supported"}

        await self.store.set_many({
            "calibration_active": True, "cal_mode": 5, "current_buffer_index": 0,
            "phCalValue": [0.0] * 5, "phCalCoeff": [0.0] * 8,
            "buf_slope": [0.0] * 4, "slope_total": 0.0,
        })
        return {"success": True, "mode": "5_point", "message": "Calibration started in 5_point mode"}

    async def capture(self, buffer_index: int, buffer_ph: float) -> Dict:
        state = self.store.get_all()
        if not state.get("calibration_active", False):
            return {"error": "Calibration not active"}

        if buffer_index < 0 or buffer_index > 4:
            return {"error": "Invalid buffer_index. Must be 0-4"}

        # Check if using dummy or real sensor
        use_dummy = state.get("use_dummy_data", True)

        if use_dummy:
            voltage_mv = self.dummy.get_voltage_for_buffer(buffer_ph, noise_level=1.5)
        else:
            from ..domain.adc import read_adc_voltage_mv
            voltage_mv = read_adc_voltage_mv(use_dummy=False)
            voltage_mv += random.uniform(-0.5, 0.5)

        arr = state.get("phCalValue", [0.0] * 5).copy()
        arr[buffer_index] = voltage_mv
        await self.store.set_field("phCalValue", arr)

        await self.store.set_field("current_buffer_index", buffer_index + 1)

        return {
            "success": True,
            "buffer_index": buffer_index,
            "buffer_ph": buffer_ph,
            "captured_voltage": voltage_mv,
            "message": f"Captured buffer {buffer_index}: {buffer_ph} pH → {voltage_mv:.2f} mV",
            "data_source": "dummy" if use_dummy else "real_sensor"
        }

    async def finalize(self) -> Dict:
        state = self.store.get_all()
        if not state.get("calibration_active", False):
            return {"error": "Calibration not active"}

        buffer_phs: List[float] = state.get("bufferValue", [])
        voltages: List[float] = state.get("phCalValue", [])
        if any(v == 0.0 for v in voltages):
            # Reset calibration_active even when finalize fails
            await self.store.set_many({
                "calibration_active": False,
                "current_buffer_index": 0
            })
            return {"error": "Not all buffer points captured"}

        coeffs, slopes, slope_pct = self.engine.calculate_5point_coefficients(buffer_phs, voltages)

        # ✅ FIX: Add calibration_completed and last_calibration_timestamp
        await self.store.set_many({
            "phCalCoeff": coeffs,
            "buf_slope": slopes,
            "slope_total": slope_pct,
            "calibration_active": False,
            "first_run_flag": 0,
            "current_buffer_index": 0,
            "calibration_completed": True,  # ✅ ADDED
            "last_calibration_timestamp": datetime.now().isoformat()  # ✅ ADDED
        })

        return {
            "success": True,
            "coefficients": coeffs,
            "slopes": slopes,
            "slope_average": slope_pct,
            "message": f"Calibration completed! Average slope: {slope_pct:.1f}%"
        }

    async def cancel(self) -> Dict:
        """Cancel ongoing calibration without affecting previous calibration data"""
        await self.store.set_many({
            "calibration_active": False,
            "current_buffer_index": 0,
            "phCalValue": [0.0] * 5
        })
        return {"success": True, "message": "Calibration cancelled"}

    async def get_calibration_info(self) -> Dict:
        """Get calibration information"""
        state = self.store.get_all()

        is_calibrated = state.get("calibration_completed", False)
        last_cal = state.get("last_calibration_timestamp")
        slope_pct = state.get("slope_total", 0.0)

        info = {
            "is_calibrated": is_calibrated,
            "last_calibration": last_cal,
            "slope_percentage": slope_pct,
            "formula": "pH = m × V + c (piecewise linear, 5-point)",
            "mode": "5_point"
        }

        if last_cal:
            try:
                from datetime import datetime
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