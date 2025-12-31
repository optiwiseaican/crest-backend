# backend/app/api/routes/calibration.py
from fastapi import APIRouter, Depends, HTTPException, status, Query
from typing import Optional, List
from pydantic import BaseModel, Field
import aiosqlite
import time
import json as json_lib

from ...services.calibration_service import CalibrationService
from ...services.audit_service import AuditService
from ...infrastructure.database import get_db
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
            sensor_id: str = Query(..., description="Sensor ID to update buffers for"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_dependency) if get_current_user_dependency else None
    ):
        try:
            print(f"\n💾 Updating buffer values for sensor {sensor_id}:")
            print(f"  Mode: {req.mode}")
            print(f"  Values: {req.buffers}")

            if req.mode == "3_point":
                if len(req.buffers) != 3:
                    raise HTTPException(status_code=400, detail="3_point requires 3 buffers")
                buffer_column = "buffer_values_3pt"
            elif req.mode == "5_point":
                if len(req.buffers) != 5:
                    raise HTTPException(status_code=400, detail="5_point requires 5 buffers")
                buffer_column = "buffer_values_5pt"
            else:
                raise HTTPException(status_code=400, detail="Invalid mode")

            # Save buffer values to database (per-sensor)
            import json as json_lib
            buffer_json = json_lib.dumps(req.buffers)
            await db.execute(f"""
                UPDATE sensors 
                SET {buffer_column} = ?
                WHERE sensor_id = ?
            """, (buffer_json, sensor_id))
            await db.commit()

            # Also update global store for backward compatibility (but this is now per-sensor in DB)
            updates = {buffer_column: req.buffers}
            await service.store.set_many(updates)

            print(f"✅ Verified saved values: {req.buffers}")

            return {
                "message": "Buffers saved",
                "saved_values": req.buffers,
                "mode": req.mode,
                "sensor_id": sensor_id
            }
        except Exception as e:
            print(f"❌ Error saving buffers: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @router.post("/start")
    async def start_calibration(
            req: StartCalibrationRequest,
            sensor_id: str = Query(..., description="Sensor ID to calibrate (e.g., PH-001)"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_dependency) if get_current_user_dependency else None
    ):
        try:
            if req.mode not in ["3_point", "5_point"]:
                raise HTTPException(status_code=400, detail="Invalid mode")

            # Check if sensor exists
            cursor = await db.execute(
                "SELECT sensor_id FROM sensors WHERE sensor_id = ?",
                (sensor_id,)
            )
            if not await cursor.fetchone():
                raise HTTPException(status_code=404, detail=f"Sensor {sensor_id} not found")

            # Force fresh read
            store_data = service.store.get_all()

            if req.mode == "3_point":
                buffers = store_data.get("buffer_values_3pt", [4.01, 7.00, 10.01])
                cal_mode_int = 3
            else:
                buffers = store_data.get("buffer_values_5pt", [4.01, 6.86, 7.00, 9.18, 10.01])
                cal_mode_int = 5

            print(f"\n🚀 Starting calibration:")
            print(f"  Sensor: {sensor_id}")
            print(f"  Mode: {req.mode}")
            print(f"  Buffers: {buffers}")

            # Set global calibration state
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

            # Set which sensor is being calibrated
            await service.store.set_active_calibration_sensor(sensor_id)

            if current_user:
                await AuditService.log_action(
                    db=db,
                    user_id=current_user["id"],
                    action="calibration_start",
                    entity_type="calibration",
                    entity_id=sensor_id,
                    new_value=f"Started {req.mode} for sensor {sensor_id} with buffers {buffers}",
                    status="success"
                )

            return {
                "success": True,
                "mode": req.mode,
                "buffers": buffers,
                "sensor_id": sensor_id
            }
        except Exception as e:
            print(f"❌ Error starting calibration: {e}")
            raise HTTPException(status_code=400, detail=f"Failed to start: {str(e)}")

    @router.post("/capture")
    async def capture_buffer(
            req: CaptureBufferRequest,
            sensor_id: str = Query(..., description="Sensor ID being calibrated"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_dependency) if get_current_user_dependency else None
    ):
        try:
            # Verify this sensor is the active calibration sensor
            active_sensor_id = await service.store.get_active_calibration_sensor()
            if active_sensor_id != sensor_id:
                raise HTTPException(
                    status_code=400,
                    detail=f"Sensor {sensor_id} is not being calibrated. Active: {active_sensor_id}"
                )

            result = await service.capture(buffer_index=req.buffer_index, buffer_ph=req.buffer_ph)

            if "error" in result:
                raise HTTPException(status_code=400, detail=result["error"])

            if current_user:
                await AuditService.log_action(
                    db=db,
                    user_id=current_user["id"],
                    action="calibration_capture",
                    entity_type="calibration",
                    entity_id=sensor_id,
                    new_value=f"Captured buffer {req.buffer_index} at pH {req.buffer_ph}",
                    status="success"
                )

            return result
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

    @router.post("/finalize")
    async def finalize_calibration(
            sensor_id: str = Query(..., description="Sensor ID being calibrated"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_dependency) if get_current_user_dependency else None
    ):
        try:
            # Verify this sensor is the active calibration sensor
            active_sensor_id = await service.store.get_active_calibration_sensor()
            if active_sensor_id != sensor_id:
                raise HTTPException(
                    status_code=400,
                    detail=f"Sensor {sensor_id} is not being calibrated. Active: {active_sensor_id}"
                )

            result = await service.finalize()

            # Get calibration coefficients from result
            phCalCoeff = result.get("phCalCoeff", [])
            slope_total = result.get("slope_total", 0.0)

            # Get device_id from sensor's database record (per-sensor device_id)
            cursor = await db.execute("""
                SELECT device_id FROM sensors WHERE sensor_id = ?
            """, (sensor_id,))
            sensor_row = await cursor.fetchone()
            device_id = sensor_row[0] if sensor_row else "EPT2006"  # Fallback to default
            
            # Get cal_mode and calibration data from store
            state = service.store.get_all()
            cal_mode = state.get("cal_mode", 5)
            mode_str = "3_point" if cal_mode == 3 else "5_point"
            
            # Get buffer values from database (per-sensor) - these were set during calibration start
            import json as json_lib
            cursor = await db.execute("""
                SELECT buffer_values_3pt, buffer_values_5pt 
                FROM sensors 
                WHERE sensor_id = ?
            """, (sensor_id,))
            sensor_row = await cursor.fetchone()
            
            if mode_str == "3_point":
                if sensor_row and sensor_row[0]:
                    buffer_phs = json_lib.loads(sensor_row[0])
                else:
                    buffer_phs = [4.01, 7.00, 10.01]  # Default
            else:
                if sensor_row and sensor_row[1]:
                    buffer_phs = json_lib.loads(sensor_row[1])
                else:
                    buffer_phs = [4.01, 6.86, 7.00, 9.18, 10.01]  # Default
            
            # Get captured voltages (these were set during capture steps)
            voltages: List[float] = state.get("phCalValue", [])

            import time
            from datetime import datetime
            calibration_id = f"CAL-{int(time.time())}"
            current_timestamp = datetime.now().isoformat()

            cursor = await db.execute("""
                INSERT INTO calibrations (
                    calibration_id, device_id, mode, temperature, 
                    slope_average, slope_total, status, performed_by, 
                    sensor_id, phCalCoeff
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                calibration_id,
                device_id,
                mode_str,
                result.get("temperature", 25.0),
                result.get("slope_avg", 0.0),
                slope_total,
                "completed",
                current_user["id"] if current_user else None,
                sensor_id,
                json_lib.dumps(phCalCoeff)
            ))

            cal_db_id = cursor.lastrowid
            await db.commit()
            
            # Save calibration points
            for step in range(cal_mode):
                if step < len(buffer_phs) and step < len(voltages):
                    buffer_ph = buffer_phs[step]
                    captured_voltage = voltages[step]
                    buffer_name = f"pH {buffer_ph:.2f}"
                    
                    # Use current timestamp for each point (or we could track individual timestamps)
                    await db.execute("""
                        INSERT INTO calibration_points (
                            calibration_id, step, buffer_ph, buffer_name,
                            captured_voltage, datetime
                        ) VALUES (?, ?, ?, ?, ?, ?)
                    """, (
                        cal_db_id,
                        step,
                        buffer_ph,
                        buffer_name,
                        captured_voltage,
                        current_timestamp
                    ))
            
            await db.commit()

            # Update sensor's last calibration
            await db.execute("""
                UPDATE sensors 
                SET last_calibration_id = ?
                WHERE sensor_id = ?
            """, (cal_db_id, sensor_id))
            await db.commit()

            # Store calibration for this specific sensor
            await service.store.set_sensor_calibration(sensor_id, phCalCoeff, is_active=False)

            # Clear active calibration sensor
            await service.store.set_active_calibration_sensor(None)

            if current_user:
                await AuditService.log_action(
                    db=db,
                    user_id=current_user["id"],
                    action="calibration_finalize",
                    entity_type="calibration",
                    entity_id=f"{sensor_id}:{calibration_id}",
                    new_value=f"Finalized calibration for {sensor_id}, Slope: {result.get('slope_avg', 0)}%",
                    status="success"
                )

            return {
                **result,
                "sensor_id": sensor_id,
                "calibration_id": calibration_id
            }
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

    @router.post("/reset")
    async def reset_calibration():
        await service.store.set_many({
            "calibration_active": False,
            "current_buffer_index": 0
        })

        # Clear active calibration sensor
        await service.store.set_active_calibration_sensor(None)

        return {"success": True}

    @router.get("/status")
    async def get_calibration_status(
            sensor_id: Optional[str] = Query(None, description="Sensor ID to get buffer values for"),
            db: aiosqlite.Connection = Depends(get_db)
    ):
        """Always returns fresh data from disk, optionally filtered by sensor_id"""
        print(f"\n📊 GET /status - sensor_id: {sensor_id}")

        # Force fresh read from disk
        state = service.store.get_all()

        # Get buffer values - per-sensor if sensor_id provided, otherwise global
        import json as json_lib
        if sensor_id:
            # Get per-sensor buffer values from database
            cursor = await db.execute("""
                SELECT buffer_values_3pt, buffer_values_5pt 
                FROM sensors 
                WHERE sensor_id = ?
            """, (sensor_id,))
            sensor_row = await cursor.fetchone()
            
            if sensor_row:
                buf_3 = json_lib.loads(sensor_row[0]) if sensor_row[0] else None
                buf_5 = json_lib.loads(sensor_row[1]) if sensor_row[1] else None
            else:
                buf_3 = None
                buf_5 = None
        else:
            # Fallback to global store
            buf_3 = state.get("buffer_values_3pt")
            buf_5 = state.get("buffer_values_5pt")

        # Fallback to defaults if not found
        if not buf_3:
            buf_3 = state.get("bufferValue3", [4.01, 7.00, 10.01])

        if not buf_5:
            buf_5 = state.get("bufferValue", [4.01, 6.86, 7.00, 9.18, 10.01])

        # Get active sensor being calibrated
        active_sensor_id = await service.store.get_active_calibration_sensor()

        print(f"  Returning 3pt: {buf_3}")
        print(f"  Returning 5pt: {buf_5}")
        print(f"  Active sensor: {active_sensor_id}")

        return {
            "calibration_active": state.get("calibration_active", False),
            "cal_mode": state.get("cal_mode", 5),
            "current_buffer_index": state.get("current_buffer_index", 0),
            "buffer_values_3pt": buf_3,
            "buffer_values_5pt": buf_5,
            "active_sensor_id": active_sensor_id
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

        # Use singleton to avoid "device busy" error
        printer = get_printer()

        if not printer.is_available():
            logger.error("❌ Printer not available")
            return {
                "printed": False,
                "message": "Printer not available"
            }

        logger.info(f"✅ Printer available on {printer.port} ({'USB' if printer.is_usb else 'UART'})")

        try:
            # Initialize printer
            logger.info("📝 Initializing printer...")
            printer._write(b'\x1B\x40')  # ESC @ - Reset
            time.sleep(0.3)

            # Header with bold and centered
            logger.info("📝 Writing header...")
            result = printer.print_bold("CALIBRATION REPORT\n")
            logger.info(f"   Bold header result: {result}")

            result = printer.print_separator_line('=', 32)
            logger.info(f"   Separator result: {result}")

            # Header info
            logger.info("📝 Writing calibration info...")
            printer._write(f"Device: {request.device_id}\n")
            printer._write(f"Mode: {request.mode.replace('_', '-').upper()}\n")
            printer._write(f"Date: {request.timestamp[:16]}\n")
            printer._write(f"Temperature: {request.temperature:.1f}".encode('ascii'))
            # Send the raw byte \xF8 for the degree symbol
            printer._write(b'\xF8')
            # Send the 'C' and newline
            printer._write(b'C\n')

            printer._write(f"Slope: {request.slope_average:.1f}%\n")

            # Slope status
            if 90 <= request.slope_average <= 110:
                status = "Excellent"
            elif request.slope_average < 90:
                status = "Below Standard"
            else:
                status = "Above Standard"
            printer._write(f"Status: {status}\n")

            printer.print_separator_line('-', 32)

            # Calibration points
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

            # Flush to ensure data is sent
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