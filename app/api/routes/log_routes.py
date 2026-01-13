from fastapi import APIRouter, Depends, HTTPException, status, Query
from pydantic import BaseModel
from datetime import datetime
from typing import Optional
import aiosqlite
import csv
import io
import logging

from ...infrastructure.database import get_db
from ...services.audit_service import AuditService
from ...hardware.thermal_printer import get_printer

logger = logging.getLogger(__name__)


class CreateLogRequest(BaseModel):
    ph: float
    temperature: float
    field1: str = ""
    field2: str = ""
    field3: str = ""
    custom_field_1: str = ""
    custom_field_2: str = ""
    mode: str = ""


def get_router(get_current_user_dependency) -> APIRouter:
    router = APIRouter(prefix="/api/logs", tags=["logs"])

    @router.post("/create-and-print")
    async def create_log_and_print(
            request: CreateLogRequest,
            sensor_id: str = Query(..., description="Sensor ID (e.g., PH-001)"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """
        Create a log entry and immediately print receipt.
        Returns: {log: {...}, printed: true/false}
        """
        try:
            # 1. Create log entry in database
            date_time = datetime.now().isoformat()
            user_name = current_user.get("full_name") or current_user.get("username", "Unknown")

            cursor = await db.execute("""
                INSERT INTO temporary_logs (user_id, user_name, date_time, ph, temperature,
                                          field1, field2, field3,
                                          custom_field_1, custom_field_2, mode, sensor_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                current_user["id"], user_name, date_time, request.ph, request.temperature,
                request.field1, request.field2, request.field3,
                request.custom_field_1, request.custom_field_2, request.mode, sensor_id
            ))
            temp_id = cursor.lastrowid

            cursor = await db.execute("""
                INSERT INTO all_logs (user_id, user_name, date_time, ph, temperature,
                                    field1, field2, field3,
                                    custom_field_1, custom_field_2, mode, sensor_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                current_user["id"], user_name, date_time, request.ph, request.temperature,
                request.field1, request.field2, request.field3,
                request.custom_field_1, request.custom_field_2, request.mode, sensor_id
            ))

            await db.commit()

            # 2. Get sensor friendly name for receipt
            sensor_name = f"pH Sensor {sensor_id}"
            try:
                cursor = await db.execute(
                    "SELECT friendly_name FROM sensors WHERE sensor_id = ?",
                    (sensor_id,)
                )
                row = await cursor.fetchone()
                if row and row[0]:
                    sensor_name = f"{row[0]} ({sensor_id})"
            except Exception as e:
                logger.debug(f"Could not fetch sensor name: {e}")

            # 3. Print receipt
            printer = get_printer()
            printed = False

            if printer.is_available():
                try:
                    printed = printer.print_ph_log_receipt(
                        timestamp=datetime.now(),
                        project_name=request.field1 or "Lab Measurement",
                        log_id=temp_id,
                        sensor_name=sensor_name,
                        ph_value=request.ph,
                        temperature=request.temperature,
                        user_name=user_name,
                    )
                    logger.info(f"✅ Receipt printed for log ID {temp_id} (Sensor: {sensor_id})")
                except Exception as print_error:
                    logger.error(f"❌ Print failed: {print_error}")
                    printed = False
            else:
                logger.warning("⚠️ Printer not available - log saved but not printed")

            # 4. Audit log
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="log_create_and_print",
                entity_type="log",
                entity_id=f"{sensor_id}:{temp_id}",
                new_value=f"Sensor: {sensor_id}, pH: {request.ph}, Temp: {request.temperature}, Printed: {printed}",
                status="success"
            )

            return {
                "success": True,
                "message": "Log created and printed successfully" if printed else "Log created (printer unavailable)",
                "log": {
                    "id": temp_id,
                    "user_id": current_user["id"],
                    "user_name": user_name,
                    "date_time": date_time,
                    "ph": request.ph,
                    "temperature": request.temperature,
                    "field1": request.field1,
                    "field2": request.field2,
                    "field3": request.field3,
                    "custom_field_1": request.custom_field_1,
                    "custom_field_2": request.custom_field_2,
                    "mode": request.mode,
                    "sensor_id": sensor_id
                },
                "printed": printed
            }

        except Exception as e:
            logger.error(f"❌ Error in create_log_and_print: {e}", exc_info=True)
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="log_create_and_print",
                entity_type="log",
                status="failed",
                error_message=str(e)
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to create and print log: {str(e)}"
            )

    @router.post("")
    async def create_log(
            request: CreateLogRequest,
            sensor_id: str = Query(..., description="Sensor ID (e.g., PH-001)"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Create a log entry without printing"""
        try:
            date_time = datetime.now().isoformat()
            user_name = current_user.get("full_name") or current_user.get("username", "Unknown")

            cursor = await db.execute("""
                INSERT INTO temporary_logs (user_id, user_name, date_time, ph, temperature,
                                          field1, field2, field3,
                                          custom_field_1, custom_field_2, mode, sensor_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                current_user["id"], user_name, date_time, request.ph, request.temperature,
                request.field1, request.field2, request.field3,
                request.custom_field_1, request.custom_field_2, request.mode, sensor_id
            ))
            temp_id = cursor.lastrowid

            cursor = await db.execute("""
                INSERT INTO all_logs (user_id, user_name, date_time, ph, temperature,
                                    field1, field2, field3,
                                    custom_field_1, custom_field_2, mode, sensor_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                current_user["id"], user_name, date_time, request.ph, request.temperature,
                request.field1, request.field2, request.field3,
                request.custom_field_1, request.custom_field_2, request.mode, sensor_id
            ))

            await db.commit()

            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="log_create",
                entity_type="log",
                entity_id=f"{sensor_id}:{temp_id}",
                new_value=f"Sensor: {sensor_id}, pH: {request.ph}, Temp: {request.temperature}",
                status="success"
            )

            return {
                "success": True,
                "message": "Log created successfully",
                "log": {
                    "id": temp_id,
                    "user_id": current_user["id"],
                    "user_name": user_name,
                    "date_time": date_time,
                    "ph": request.ph,
                    "temperature": request.temperature,
                    "field1": request.field1,
                    "field2": request.field2,
                    "field3": request.field3,
                    "custom_field_1": request.custom_field_1,
                    "custom_field_2": request.custom_field_2,
                    "mode": request.mode,
                    "sensor_id": sensor_id
                }
            }

        except Exception as e:
            logger.error(f"❌ Error in create_log: {e}", exc_info=True)
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="log_create",
                entity_type="log",
                status="failed",
                error_message=str(e)
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to create log: {str(e)}"
            )

    @router.get("/temporary")
    async def get_temporary_logs(
            limit: int = Query(100, ge=1, le=1000),
            offset: int = Query(0, ge=0),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get temporary logs (with role-based and sensor filtering)"""
        where_clauses = []
        params = []

        if current_user["role"] == "operator":
            where_clauses.append("user_id = ?")
            params.append(current_user["id"])

        if sensor_id:
            where_clauses.append("sensor_id = ?")
            params.append(sensor_id)

        where_clause = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        query = f"""
            SELECT id, user_id, user_name, date_time, ph, temperature,
                   field1, field2, field3,
                   custom_field_1, custom_field_2, mode, sensor_id
            FROM temporary_logs
            {where_clause}
            ORDER BY date_time DESC
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])

        cursor = await db.execute(query, tuple(params))
        rows = await cursor.fetchall()

        logs = []
        for row in rows:
            logs.append({
                "id": row[0],
                "user_id": row[1],
                "user_name": row[2],
                "date_time": row[3],
                "ph": row[4],
                "temperature": row[5],
                "field1": row[6],
                "field2": row[7],
                "field3": row[8],
                "custom_field_1": row[9],
                "custom_field_2": row[10],
                "mode": row[11],
                "sensor_id": row[12] if len(row) > 12 else None
            })

        return {"logs": logs, "count": len(logs)}

    @router.get("/all")
    async def get_all_logs(
            limit: int = Query(100, ge=1, le=1000),
            offset: int = Query(0, ge=0),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get all logs (with role-based and sensor filtering)"""
        where_clauses = []
        params = []

        if current_user["role"] == "operator":
            where_clauses.append("user_id = ?")
            params.append(current_user["id"])

        if sensor_id:
            where_clauses.append("sensor_id = ?")
            params.append(sensor_id)

        where_clause = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        query = f"""
            SELECT id, user_id, user_name, date_time, ph, temperature,
                   field1, field2, field3,
                   custom_field_1, custom_field_2, mode, sensor_id
            FROM all_logs
            {where_clause}
            ORDER BY date_time DESC
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])

        cursor = await db.execute(query, tuple(params))
        rows = await cursor.fetchall()

        logs = []
        for row in rows:
            logs.append({
                "id": row[0],
                "user_id": row[1],
                "user_name": row[2],
                "date_time": row[3],
                "ph": row[4],
                "temperature": row[5],
                "field1": row[6],
                "field2": row[7],
                "field3": row[8],
                "custom_field_1": row[9],
                "custom_field_2": row[10],
                "mode": row[11],
                "sensor_id": row[12] if len(row) > 12 else None
            })

        return {"logs": logs, "count": len(logs)}

    @router.get("/date-range")
    async def get_logs_by_date_range(
            start_date: str = Query(..., description="Start date (YYYY-MM-DD)"),
            end_date: str = Query(..., description="End date (YYYY-MM-DD)"),
            limit: int = Query(10000, ge=1, le=10000),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get logs within a date range"""
        where_clauses = ["date_time >= ?", "date_time <= ?"]
        params = [start_date, end_date + " 23:59:59"]

        if current_user["role"] == "operator":
            where_clauses.append("user_id = ?")
            params.append(current_user["id"])

        if sensor_id:
            where_clauses.append("sensor_id = ?")
            params.append(sensor_id)

        where_clause = f"WHERE {' AND '.join(where_clauses)}"

        query = f"""
            SELECT id, user_id, user_name, date_time, ph, temperature,
                   field1, field2, field3,
                   custom_field_1, custom_field_2, mode, sensor_id
            FROM all_logs
            {where_clause}
            ORDER BY date_time DESC
            LIMIT ?
        """
        params.append(limit)

        cursor = await db.execute(query, tuple(params))
        rows = await cursor.fetchall()

        logs = []
        for row in rows:
            logs.append({
                "id": row[0],
                "user_id": row[1],
                "user_name": row[2],
                "date_time": row[3],
                "ph": row[4],
                "temperature": row[5],
                "field1": row[6],
                "field2": row[7],
                "field3": row[8],
                "custom_field_1": row[9],
                "custom_field_2": row[10],
                "mode": row[11],
                "sensor_id": row[12] if len(row) > 12 else None
            })

        return {"logs": logs, "count": len(logs)}

    @router.delete("/temporary")
    async def clear_temporary_logs(
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID (clears only this sensor's logs)"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Clear temporary logs"""
        where_clauses = []
        params = []

        if current_user["role"] == "operator":
            where_clauses.append("user_id = ?")
            params.append(current_user["id"])

        if sensor_id:
            where_clauses.append("sensor_id = ?")
            params.append(sensor_id)

        where_clause = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        query = f"DELETE FROM temporary_logs {where_clause}"
        cursor = await db.execute(query, tuple(params))
        await db.commit()

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="logs_clear_temporary",
            entity_type="log",
            new_value=f"Cleared {cursor.rowcount} temporary logs" + (f" for sensor {sensor_id}" if sensor_id else ""),
            status="success"
        )

        return {
            "success": True,
            "message": f"Cleared {cursor.rowcount} temporary logs",
            "count": cursor.rowcount
        }

    @router.get("/export")
    async def export_logs(
            temporary: bool = Query(False, description="Export temporary logs only"),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Export logs to CSV format (Lab User+ only)"""
        # Check export_data permission
        if not AuthService.has_permission(current_user["role"], "export_data"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to export data"
            )
        table = "temporary_logs" if temporary else "all_logs"

        where_clauses = []
        params = []

        if current_user["role"] == "operator":
            where_clauses.append("user_id = ?")
            params.append(current_user["id"])

        if sensor_id:
            where_clauses.append("sensor_id = ?")
            params.append(sensor_id)

        where_clause = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        query = f"""
            SELECT date_time, user_name, ph, temperature,
                   field1, field2, field3,
                   custom_field_1, custom_field_2, mode, sensor_id
            FROM {table}
            {where_clause}
            ORDER BY date_time DESC
        """

        cursor = await db.execute(query, tuple(params))
        rows = await cursor.fetchall()

        # Generate CSV
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "Date/Time", "User", "pH", "Temperature (°C)",
            "Field1", "Field2", "Field3",
            "Custom1", "Custom2", "Mode", "Sensor ID"
        ])

        for row in rows:
            writer.writerow(row)

        csv_content = output.getvalue()
        output.close()

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="logs_export",
            entity_type="log",
            new_value=f"Exported {len(rows)} logs from {table}" + (f" for sensor {sensor_id}" if sensor_id else ""),
            status="success"
        )

        return {
            "success": True,
            "count": len(rows),
            "csv": csv_content
        }

    @router.get("/export-pdf")
    async def export_logs_pdf(
            temporary: bool = Query(False, description="Export temporary logs only"),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Export logs to PDF format (Lab User+ only)"""
        # Check export_data permission
        if not AuthService.has_permission(current_user["role"], "export_data"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to export data"
            )
        from ...utils.pdf_generator import PDFGenerator
        from fastapi.responses import Response
        from datetime import datetime
        
        table = "temporary_logs" if temporary else "all_logs"

        where_clauses = []
        params = []

        if current_user["role"] == "operator":
            where_clauses.append("user_id = ?")
            params.append(current_user["id"])

        if sensor_id:
            where_clauses.append("sensor_id = ?")
            params.append(sensor_id)

        where_clause = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        query = f"""
            SELECT id, date_time, user_name, ph, temperature,
                   field1, field2, field3,
                   custom_field_1, custom_field_2, mode, sensor_id
            FROM {table}
            {where_clause}
            ORDER BY date_time DESC
            LIMIT 1000
        """

        cursor = await db.execute(query, tuple(params))
        rows = await cursor.fetchall()

        # Convert rows to list of dicts
        logs = []
        for row in rows:
            logs.append({
                "id": row[0],
                "date_time": row[1],
                "user_name": row[2],
                "ph": row[3],
                "temperature": row[4],
                "field1": row[5],
                "field2": row[6],
                "field3": row[7],
                "custom_field_1": row[8],
                "custom_field_2": row[9],
                "mode": row[10],
                "sensor_id": row[11]
            })

        # Generate PDF
        pdf_gen = PDFGenerator("Sensor Logs Report")
        pdf_bytes = pdf_gen.generate_logs_pdf(logs, sensor_id=sensor_id)

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="logs_export_pdf",
            entity_type="log",
            new_value=f"Exported {len(rows)} logs as PDF from {table}" + (f" for sensor {sensor_id}" if sensor_id else ""),
            status="success"
        )

        # Return PDF as response
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f"attachment; filename=logs_{sensor_id or 'all'}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
            }
        )

    @router.get("/stats")
    async def get_log_stats(
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get log statistics"""
        where_clauses = []
        params = []

        if current_user["role"] == "operator":
            where_clauses.append("user_id = ?")
            params.append(current_user["id"])

        if sensor_id:
            where_clauses.append("sensor_id = ?")
            params.append(sensor_id)

        where_clause = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        # Get counts
        cursor = await db.execute(f"SELECT COUNT(*) FROM temporary_logs {where_clause}", tuple(params))
        temp_count = (await cursor.fetchone())[0]

        cursor = await db.execute(f"SELECT COUNT(*) FROM all_logs {where_clause}", tuple(params))
        all_count = (await cursor.fetchone())[0]

        # Get today's count
        today = datetime.now().strftime("%Y-%m-%d")
        today_where = where_clauses + [f"date_time >= '{today}'"]
        today_clause = f"WHERE {' AND '.join(today_where)}" if today_where else f"WHERE date_time >= '{today}'"

        cursor = await db.execute(f"SELECT COUNT(*) FROM all_logs {today_clause}", tuple(params))
        today_count = (await cursor.fetchone())[0]

        return {
            "temporary_logs": temp_count,
            "all_logs": all_count,
            "today_logs": today_count,
            "sensor_id": sensor_id
        }

    return router