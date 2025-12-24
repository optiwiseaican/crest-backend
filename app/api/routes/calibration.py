from fastapi import APIRouter, Depends, HTTPException, status, Query
from typing import Optional, List
from pydantic import BaseModel, Field
import aiosqlite

from ...services.calibration_service import CalibrationService
from ...services.audit_service import AuditService
from ...infrastructure.database import get_db
from datetime import datetime
import time
from ...hardware.thermal_printer import get_printer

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

            import asyncio
            await asyncio.sleep(0.05)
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
            sensor_id: str = Query(..., description="Sensor ID to calibrate"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_dependency) if get_current_user_dependency else None
    ):
        try:
            if req.mode not in ["3_point", "5_point"]:
                raise HTTPException(status_code=400, detail="Invalid mode")

            store_data = service.store.get_all()

            if req.mode == "3_point":
                buffers = store_data.get("buffer_values_3pt", [4.01, 7.00, 10.01])
                cal_mode_int = 3
            else:
                buffers = store_data.get("buffer_values_5pt", [4.01, 6.86, 7.00, 9.18, 10.01])
                cal_mode_int = 5

            print(f"\n🚀 Starting calibration:")
            print(f"  Mode: {req.mode}")
            print(f"  Sensor: {sensor_id}")
            print(f"  Buffers: {buffers}")

            await service.store.set_many({
                "bufferValue": buffers,
                "cal_mode": cal_mode_int,
                "calibration_active": True,
                "active_sensor_id": sensor_id,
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
                    entity_id=sensor_id,
                    new_value=f"Started {req.mode} for {sensor_id} with buffers {buffers}",
                    status="success"
                )

            return {"success": True, "mode": req.mode, "buffers": buffers, "sensor_id": sensor_id}
        except Exception as e:
            print(f"❌ Error starting calibration: {e}")
            raise HTTPException(status_code=400, detail=f"Failed to start: {str(e)}")

    @router.post("/capture")
    async def capture_buffer(
            req: CaptureBufferRequest,
            sensor_id: str = Query(..., description="Sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_dependency) if get_current_user_dependency else None
    ):
        try:
            state = service.store.get_all()

            active_sensor_id = state.get("active_sensor_id")
            if active_sensor_id != sensor_id:
                raise HTTPException(status_code=400,
                                    detail=f"Calibration is active for {active_sensor_id}, not {sensor_id}")

            result = await service.capture(buffer_index=req.buffer_index, buffer_ph=req.buffer_ph, sensor_id=sensor_id)
            if "error" in result:
                raise HTTPException(status_code=400, detail=result["error"])
            return result
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

    @router.post("/finalize")
    async def finalize_calibration(
            sensor_id: str = Query(..., description="Sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_dependency) if get_current_user_dependency else None
    ):
        try:
            state = service.store.get_all()

            active_sensor_id = state.get("active_sensor_id")
            if active_sensor_id != sensor_id:
                raise HTTPException(status_code=400,
                                    detail=f"Calibration is active for {active_sensor_id}, not {sensor_id}")

            result = await service.finalize()

            if result.get("success") and current_user:
                import json
                cursor = await db.execute("""
                    INSERT INTO calibrations (
                        calibration_id, device_id, mode, temperature, slope_average, 
                        performed_by, sensor_id, phCalCoeff
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    f"cal_{int(datetime.now().timestamp())}",
                    state.get("device", "EPT2006"),
                    f"{state.get('cal_mode')}_point",
                    float(state.get("temp", 25.0)),
                    result["slope_average"],
                    current_user["id"],
                    sensor_id,
                    json.dumps(result["coefficients"])
                ))

                cal_id = cursor.lastrowid

                await db.execute("""
                    UPDATE sensors 
                    SET last_calibration_id = ?,
                        calibration_fingerprint = ?
                    WHERE sensor_id = ?
                """, (cal_id, "fingerprint_placeholder", sensor_id))

                await db.commit()

            return result
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

    @router.post("/reset")
    async def reset_calibration():
        await service.store.set_many({
            "calibration_active": False,
            "current_buffer_index": 0,
            "active_sensor_id": None
        })
        return {"success": True}

    @router.get("/status")
    async def get_calibration_status():
        """Always returns fresh data from disk"""
        print("\n📊 GET /status - forcing fresh read from disk")

        state = service.store.get_all()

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
            "active_sensor_id": state.get("active_sensor_id"),
            "buffer_values_3pt": buf_3,
            "buffer_values_5pt": buf_5,
        }

    @router.post("/print")
    async def print_calibration(request: PrintCalibrationRequest):
        """Print calibration history to thermal printer"""

        import logging
        logger = logging.getLogger(__name__)

        logger.info(f"🖨️ Calibration print request received")
        logger.info(f"   Device: {request.device_id}")
        logger.info(f"   Mode: {request.mode}")
        logger.info(f"   Points: {len(request.points)}")

        printer = get_printer()

        if not printer.is_available():
            logger.error("❌ Printer not available")
            return {
                "printed": False,
                "message": "Printer not available"
            }

        logger.info(f"✅ Printer available on {printer.port} ({'USB' if printer.is_usb else 'UART'})")

        try:
            logger.info("📝 Initializing printer...")
            printer._write(b'\x1B\x40')
            time.sleep(0.3)

            logger.info("📝 Writing header...")
            result = printer.print_bold("CALIBRATION REPORT\n")
            logger.info(f"   Bold header result: {result}")

            result = printer.print_separator_line('=', 32)
            logger.info(f"   Separator result: {result}")

            logger.info("📝 Writing calibration info...")
            printer._write(f"Device: {request.device_id}\n")
            printer._write(f"Mode: {request.mode.replace('_', '-').upper()}\n")
            printer._write(f"Date: {request.timestamp[:16]}\n")
            printer._write(f"Temperature: {request.temperature:.1f}".encode('ascii'))
            printer._write(b'\xF8')
            printer._write(b'C\n')

            printer._write(f"Slope: {request.slope_average:.1f}%\n")

            if 90 <= request.slope_average <= 110:
                status = "Excellent"
            elif request.slope_average < 90:
                status = "Below Standard"
            else:
                status = "Above Standard"
            printer._write(f"Status: {status}\n")

            printer.print_separator_line('-', 32)

            logger.info("📝 Writing calibration points...")
            printer.print_bold("CALIBRATION POINTS:\n")

            for i, point in enumerate(request.points):
                logger.info(f"   Writing point {i + 1}/{len(request.points)}")
                printer._write(f"\nStep {point.step + 1}: {point.buffer_name}\n")
                printer._write(f"  Voltage: {point.captured_voltage:.2f} mV\n")
                printer._write(f"  Time: {point.datetime[11:19]}\n")

            printer.print_separator_line('=', 32)
            printer.print_centered("Thank you!")
            printer._feed_lines(3)

            logger.info("📝 Flushing printer buffer...")
            if printer.is_usb and printer.file_handle:
                printer.file_handle.flush()
                logger.info("   USB buffer flushed")
            elif printer.printer:
                printer.printer.flush()
                logger.info("   UART buffer flushed")

            logger.info("✅ Calibration print completed successfully")

            return {
                "printed": True,
                "message": f"Calibration printed successfully on {printer.port}",
                "port": printer.port,
                "connection_type": "USB" if printer.is_usb else "UART"
            }

        except Exception as e:
            logger.error(f"❌ Print error: {e}", exc_info=True)
            return {
                "printed": False,
                "message": f"Print error: {str(e)}"
            }

    return router