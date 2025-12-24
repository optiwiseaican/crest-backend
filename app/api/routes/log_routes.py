from fastapi import APIRouter, Depends, HTTPException, status, Query
from pydantic import BaseModel
from datetime import datetime
import aiosqlite
import csv
import io
import logging

from ...infrastructure.database import get_db
from ...services.audit_service import AuditService
from ...hardware.thermal_printer import get_printer
from typing import Optional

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
            sensor_id: str = Query(..., description="Sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """
        Create a log entry and immediately print receipt.
        Returns: {log: {...}, printed: true/false}
        """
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

            printer = get_printer()
            printed = False

            if printer.is_available():
                try:
                    printed = printer.print_ph_log_receipt(
                        timestamp=datetime.now(),
                        project_name=request.field1 or "Lab Measurement",
                        log_id=temp_id,
                        sensor_name=f"pH Sensor ({sensor_id})",
                        ph_value=request.ph,
                        temperature=request.temperature,
                        user_name=user_name,
                    )
                    logger.info(f"✅ Receipt printed for log ID {temp_id}")
                except Exception as print_error:
                    logger.error(f"❌ Print failed: {print_error}")
                    printed = False
            else:
                logger.warning("⚠️ Printer not available - log saved but not printed")

            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="log_create_and_print",
                entity_type="log",
                entity_id=str(temp_id),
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
            sensor_id: str = Query(..., description="Sensor ID"),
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
                entity_id=str(temp_id),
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
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            limit: int = Query(100, ge=1, le=1000),
            offset: int = Query(0, ge=0),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get temporary logs (with role-based filtering and sensor filtering)"""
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
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            limit: int = Query(100, ge=1, le=1000),
            offset: int = Query(0, ge=0),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get all logs (with role-based filtering and sensor filtering)"""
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
            start_date: str = Query(..., description="Start date in ISO format (YYYY-MM-DD)"),
            end_date: str = Query(..., description="End date in ISO format (YYYY-MM-DD)"),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            limit: int = Query(1000, ge=1, le=10000),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get logs within a specific date range from all_logs table"""
        try:
            start_datetime = datetime.fromisoformat(start_date).replace(hour=0, minute=0, second=0)
            end_datetime = datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59)

            where_clauses = ["date_time >= ?", "date_time <= ?"]
            params = [start_datetime.isoformat(), end_datetime.isoformat()]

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

            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="logs_query_date_range",
                entity_type="log",
                new_value=f"Queried logs from {start_date} to {end_date}, sensor: {sensor_id or 'all'}, found {len(logs)} entries",
                status="success"
            )

            return {
                "logs": logs,
                "count": len(logs),
                "start_date": start_date,
                "end_date": end_date,
                "sensor_id": sensor_id
            }

        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid date format. Use ISO format (YYYY-MM-DD): {str(e)}"
            )
        except Exception as e:
            logger.error(f"❌ Error in date range query: {e}", exc_info=True)
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="logs_query_date_range",
                entity_type="log",
                status="failed",
                error_message=str(e)
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to query logs: {str(e)}"
            )

    @router.delete("/temporary")
    async def clear_temporary_logs(
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Clear temporary logs (with role-based filtering and sensor filtering)"""
        try:
            where_clauses = []
            params = []

            if current_user["role"] == "operator":
                where_clauses.append("user_id = ?")
                params.append(current_user["id"])

            if sensor_id:
                where_clauses.append("sensor_id = ?")
                params.append(sensor_id)

            where_clause = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

            count_query = f"SELECT COUNT(*) FROM temporary_logs {where_clause}"
            cursor = await db.execute(count_query, tuple(params))
            count_row = await cursor.fetchone()
            count = count_row[0] if count_row else 0

            delete_query = f"DELETE FROM temporary_logs {where_clause}"
            await db.execute(delete_query, tuple(params))
            await db.commit()

            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="logs_clear",
                entity_type="log",
                old_value=f"Cleared {count} temporary logs for sensor {sensor_id or 'all'}",
                status="success"
            )

            return {"success": True, "message": f"Cleared {count} temporary logs", "count": count}

        except Exception as e:
            logger.error(f"❌ Error clearing logs: {e}", exc_info=True)
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="logs_clear",
                entity_type="log",
                status="failed",
                error_message=str(e)
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to clear logs: {str(e)}"
            )

    @router.get("/export")
    async def export_logs(
            temporary: bool = Query(False),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Export logs to CSV format"""
        try:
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
                SELECT date_time, ph, temperature,
                       field1, field2, field3,
                       custom_field_1, custom_field_2, mode, user_name, sensor_id
                FROM {table}
                {where_clause}
                ORDER BY date_time DESC
            """

            cursor = await db.execute(query, tuple(params))
            rows = await cursor.fetchall()

            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(
                ['Date Time', 'pH', 'Temperature', 'Field 1', 'Field 2', 'Field 3',
                 'Custom Field 1', 'Custom Field 2', 'Mode', 'User', 'Sensor ID']
            )
            for row in rows:
                writer.writerow(row)

            csv_content = output.getvalue()
            output.close()

            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="logs_export",
                entity_type="log",
                new_value=f"Exported {len(rows)} logs ({'temporary' if temporary else 'all'}) for sensor {sensor_id or 'all'}",
                status="success"
            )

            return {"csv": csv_content, "count": len(rows)}

        except Exception as e:
            logger.error(f"❌ Error exporting logs: {e}", exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to export logs: {str(e)}"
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

        temp_query = f"SELECT COUNT(*) FROM temporary_logs {where_clause}"
        cursor = await db.execute(temp_query, tuple(params))
        temp_row = await cursor.fetchone()
        temp_count = temp_row[0] if temp_row else 0

        all_query = f"SELECT COUNT(*) FROM all_logs {where_clause}"
        cursor = await db.execute(all_query, tuple(params))
        all_row = await cursor.fetchone()
        all_count = all_row[0] if all_row else 0

        avg_query = f"SELECT AVG(ph) FROM all_logs {where_clause}"
        cursor = await db.execute(avg_query, tuple(params))
        avg_row = await cursor.fetchone()
        avg_ph = round(avg_row[0], 2) if avg_row and avg_row[0] else 0.0

        return {
            "temporary_logs": temp_count,
            "total_logs": all_count,
            "average_ph": avg_ph,
            "sensor_id": sensor_id
        }

    return router