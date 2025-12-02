# backend/app/api/routes/calibration.py
from fastapi import APIRouter, Depends, HTTPException, status
from typing import Optional, List
from pydantic import BaseModel, Field
import aiosqlite

from ...services.calibration_service import CalibrationService
from ...services.audit_service import AuditService
from ...infrastructure.database import get_db

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import List, Optional
from datetime import datetime
from ...hardware.thermal_printer import ThermalPrinter

router = APIRouter()

class CalibrationPoint(BaseModel):
    step: int
    buffer_name: str
    captured_voltage: float
    datetime: str


class PrintCalibrationRequest(BaseModel):
    device_id: str
    mode: str
    timestamp: str
    temperature: float
    slope_average: float
    points: List[CalibrationPoint]




class StartCalibrationRequest(BaseModel):
    mode: str = Field(..., description="Calibration mode: '3_point' or '5_point'")


class UpdateBuffersRequest(BaseModel):
    mode: str = Field(..., description="'3_point' or '5_point'")
    buffers: List[float] = Field(..., description="List of buffer pH values")


class CaptureBufferRequest(BaseModel):
    buffer_index: int = Field(..., description="Buffer step index")
    buffer_ph: float = Field(..., description="Expected pH value of buffer")


def get_router(service: CalibrationService, get_current_user_dependency=None):
    router = APIRouter(prefix="/api/calibration", tags=["calibration"])

    @router.post("/buffers")
    async def update_calibration_buffers(
            req: UpdateBuffersRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_dependency) if get_current_user_dependency else None
    ):
        try:
            print(f"\n💾 Updating buffer values:")
            print(f"  Mode: {req.mode}")
            print(f"  Values: {req.buffers}")

            if req.mode == "3_point":
                if len(req.buffers) != 3:
                    raise HTTPException(status_code=400, detail="3_point requires 3 buffers")
                updates = {"buffer_values_3pt": req.buffers}
            elif req.mode == "5_point":
                if len(req.buffers) != 5:
                    raise HTTPException(status_code=400, detail="5_point requires 5 buffers")
                updates = {"buffer_values_5pt": req.buffers}
            else:
                raise HTTPException(status_code=400, detail="Invalid mode")

            await service.store.set_many(updates)

            # Verify write by reading back
            import asyncio
            await asyncio.sleep(0.05)  # Small delay for file system
            verification = service.store.get_all()

            if req.mode == "3_point":
                saved = verification.get("buffer_values_3pt")
            else:
                saved = verification.get("buffer_values_5pt")

            print(f"✅ Verified saved values: {saved}")

            return {
                "message": "Buffers saved",
                "saved_values": saved,
                "mode": req.mode
            }
        except Exception as e:
            print(f"❌ Error saving buffers: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @router.post("/start")
    async def start_calibration(
            req: StartCalibrationRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_dependency) if get_current_user_dependency else None
    ):
        try:
            if req.mode not in ["3_point", "5_point"]:
                raise HTTPException(status_code=400, detail="Invalid mode")

            # Force fresh read
            store_data = service.store.get_all()

            if req.mode == "3_point":
                buffers = store_data.get("buffer_values_3pt", [4.01, 7.00, 10.01])
                cal_mode_int = 3
            else:
                buffers = store_data.get("buffer_values_5pt", [4.01, 6.86, 7.00, 9.18, 10.01])
                cal_mode_int = 5

            print(f"\n🚀 Starting calibration:")
            print(f"  Mode: {req.mode}")
            print(f"  Buffers: {buffers}")

            await service.store.set_many({
                "bufferValue": buffers,
                "cal_mode": cal_mode_int,
                "calibration_active": True,
                "current_buffer_index": 0,
                "phCalValue": [0.0] * cal_mode_int,
                "phCalCoeff": [0.0] * (cal_mode_int * 2 - 2),
                "buf_slope": [0.0] * (cal_mode_int - 1),
                "slope_total": 0.0,
            })

            if current_user:
                await AuditService.log_action(
                    db=db,
                    user_id=current_user["id"],
                    action="calibration_start",
                    entity_type="calibration",
                    new_value=f"Started {req.mode} with buffers {buffers}",
                    status="success"
                )

            return {"success": True, "mode": req.mode, "buffers": buffers}
        except Exception as e:
            print(f"❌ Error starting calibration: {e}")
            raise HTTPException(status_code=400, detail=f"Failed to start: {str(e)}")

    @router.post("/capture")
    async def capture_buffer(req: CaptureBufferRequest):
        try:
            result = await service.capture(buffer_index=req.buffer_index, buffer_ph=req.buffer_ph)
            if "error" in result:
                raise HTTPException(status_code=400, detail=result["error"])
            return result
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

    @router.post("/finalize")
    async def finalize_calibration():
        try:
            return await service.finalize()
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

    @router.post("/reset")
    async def reset_calibration():
        await service.store.set_many({
            "calibration_active": False,
            "current_buffer_index": 0
        })
        return {"success": True}

    # backend/app/api/routes/calibration.py

    @router.get("/status")
    async def get_calibration_status():
        """Always returns fresh data from disk"""
        print("\n📊 GET /status - forcing fresh read from disk")

        # Force fresh read from disk
        state = service.store.get_all()

        # Get buffer values with proper fallbacks
        buf_3 = state.get("buffer_values_3pt")
        if not buf_3:
            buf_3 = state.get("bufferValue3", [4.01, 7.00, 10.01])

        buf_5 = state.get("buffer_values_5pt")
        if not buf_5:
            buf_5 = state.get("bufferValue", [4.01, 6.86, 7.00, 9.18, 10.01])

        print(f"  Returning 3pt: {buf_3}")
        print(f"  Returning 5pt: {buf_5}")

        return {
            "calibration_active": state.get("calibration_active", False),
            "cal_mode": state.get("cal_mode", 5),
            "current_buffer_index": state.get("current_buffer_index", 0),
            "buffer_values_3pt": buf_3,  # ✅ NOW RETURNING THIS
            "buffer_values_5pt": buf_5,  # ✅ NOW RETURNING THIS
        }

    @router.post("/print")
    async def print_calibration(request: PrintCalibrationRequest):
        """Print calibration history to thermal printer"""

        printer = ThermalPrinter()

        if not printer.is_available():
            return {
                "printed": False,
                "message": "Printer not available"
            }

        try:
            # Format calibration data for printing
            printer.print_bold()
            printer.print_center("CALIBRATION REPORT")
            printer.print_normal()
            printer.print_line()

            # Header info
            printer.print_text(f"Device: {request.device_id}")
            printer.print_text(f"Mode: {request.mode.replace('_', '-').upper()}")
            printer.print_text(f"Date: {request.timestamp[:16]}")
            printer.print_text(f"Temperature: {request.temperature:.1f}°C")
            printer.print_text(f"Slope: {request.slope_average:.1f}%")

            # Slope status
            if 90 <= request.slope_average <= 110:
                status = "Excellent"
            elif request.slope_average < 90:
                status = "Below Standard"
            else:
                status = "Above Standard"
            printer.print_text(f"Status: {status}")

            printer.print_line()

            # Calibration points
            printer.print_bold()
            printer.print_text("CALIBRATION POINTS:")
            printer.print_normal()

            for point in request.points:
                printer.print_text(f"\nStep {point.step + 1}: {point.buffer_name}")
                printer.print_text(f"  Voltage: {point.captured_voltage:.2f} mV")
                printer.print_text(f"  Time: {point.datetime[11:19]}")

            printer.print_line()
            printer.print_center("Thank you!")
            printer.feed_lines(3)

            return {
                "printed": True,
                "message": "Calibration printed successfully"
            }

        except Exception as e:
            print(f"Error printing calibration: {e}")
            return {
                "printed": False,
                "message": f"Print error: {str(e)}"
            }

    return router