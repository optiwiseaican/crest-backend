# backend/app/services/calibration_service.py
import random
from typing import Dict, List, Optional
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
        """Capture buffer reading for the active calibration sensor"""
        state = self.store.get_all()
        if not state.get("calibration_active", False):
            return {"error": "Calibration not active"}

        # Get which sensor is being calibrated
        active_sensor_id = await self.store.get_active_calibration_sensor()
        if not active_sensor_id:
            return {"error": "No sensor selected for calibration"}

        cal_mode = state.get("cal_mode", 5)
        if buffer_index < 0 or buffer_index >= cal_mode:
            return {"error": f"Invalid buffer_index. Must be 0-{cal_mode - 1}"}

        # Get voltage from the specific sensor being calibrated
        sensor_data = await self.store.get_sensor_data(active_sensor_id)
        voltage_mv = sensor_data.get("voltage_mv", 0.0)

        # If voltage is 0, try reading from ADC directly
        if voltage_mv == 0.0:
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
            "data_source": sensor_data.get("data_source", "real_sensor"),
            "sensor_id": active_sensor_id
        }

    async def finalize(self) -> Dict:
        """Finalize calibration for the active sensor"""
        state = self.store.get_all()
        if not state.get("calibration_active", False):
            return {"error": "Calibration not active"}

        # Get which sensor is being calibrated
        active_sensor_id = await self.store.get_active_calibration_sensor()
        if not active_sensor_id:
            return {"error": "No sensor selected for calibration"}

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

        # Get temperature from sensor data
        sensor_data = await self.store.get_sensor_data(active_sensor_id)
        temperature = float(sensor_data.get("temp", "25.0"))

        # Update global calibration state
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

        # Store calibration for this specific sensor
        await self.store.set_sensor_calibration(active_sensor_id, coeffs, is_active=False)

        return {
            "success": True,
            "phCalCoeff": coeffs,
            "coefficients": coeffs,
            "slopes": slopes,
            "slope_avg": slope_pct,
            "slope_average": slope_pct,
            "slope_total": slope_pct,
            "temperature": temperature,
            "message": f"Calibration completed for {active_sensor_id}! Average slope: {slope_pct:.1f}%",
            "sensor_id": active_sensor_id
        }

    async def cancel(self) -> Dict:
        """Cancel calibration and clear active sensor"""
        state = self.store.get_all()
        cal_mode = state.get("cal_mode", 5)

        await self.store.set_many({
            "calibration_active": False,
            "current_buffer_index": 0,
            "phCalValue": [0.0] * cal_mode
        })

        # Clear active calibration sensor
        await self.store.set_active_calibration_sensor(None)

        return {"success": True, "message": "Calibration cancelled"}

    async def get_calibration_info(self, sensor_id: Optional[str] = None) -> Dict:
        """
        Get calibration info for a specific sensor or global calibration

        Args:
            sensor_id: Optional sensor ID. If provided, returns sensor-specific calibration info
        """
        state = self.store.get_all()

        if sensor_id:
            # Get sensor-specific calibration info
            sensor_data = await self.store.get_sensor_data(sensor_id)
            is_calibrated = sensor_data.get("is_calibrated", False)
            phCalCoeff = sensor_data.get("phCalCoeff", [])

            # Try to get last calibration from database would be better,
            # but for now use sensor data
            info = {
                "sensor_id": sensor_id,
                "is_calibrated": is_calibrated,
                "has_coefficients": len(phCalCoeff) > 0 and any(c != 0 for c in phCalCoeff),
                "formula": "pH = m × V + c (piecewise linear)",
            }

            return info
        else:
            # Get global calibration info (legacy)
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