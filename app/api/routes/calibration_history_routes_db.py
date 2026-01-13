from fastapi import APIRouter, Depends, HTTPException, status, Header, Query
from pydantic import BaseModel
from typing import List, Dict, Optional
import aiosqlite

from ...infrastructure.database import get_db
from ...infrastructure.calibration_history_store_db import CalibrationHistoryStore
from ...services.auth_service import AuthService
from ...services.audit_service import AuditService


class CalibrationSaveRequest(BaseModel):
    device_id: str
    mode: str
    temperature: float
    slope_average: float
    points: List[Dict]
    notes: Optional[str] = None
    sensor_id: Optional[str] = None  # NEW: Link calibration to sensor


# Helper to get current user optionally
async def get_current_user_optional(
        authorization: Optional[str] = Header(None),
        db: aiosqlite.Connection = Depends(get_db)
):
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization.replace("Bearer ", "")
    try:
        return await AuthService.get_current_user(db, token)
    except:
        return None


def get_router(get_current_user_dependency) -> APIRouter:
    router = APIRouter(prefix="/api/calibration/history", tags=["calibration_history"])

    @router.post("")
    async def save_calibration(
            request: CalibrationSaveRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Save calibration history (Operator/Admin/Super Admin)"""
        if not AuthService.check_permission(current_user["role"], "operator"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

        try:
            result = await CalibrationHistoryStore.save_calibration(
                db=db,
                device_id=request.device_id,
                mode=request.mode,
                temperature=request.temperature,
                slope_average=request.slope_average,
                points=request.points,
                user_id=current_user["id"],
                notes=request.notes,
                sensor_id=request.sensor_id  # NEW: Pass sensor_id
            )

            sensor_info = f" for sensor {request.sensor_id}" if request.sensor_id else ""
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="calibration_save",
                entity_type="calibration",
                entity_id=str(result.get("calibration_id", "")),
                new_value=f"Saved {request.mode} calibration for device {request.device_id}{sensor_info}, slope: {request.slope_average}%",
                status="success"
            )
            return result
        except Exception as e:
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="calibration_save",
                entity_type="calibration",
                status="failed",
                error_message=str(e)
            )
            raise HTTPException(status_code=500, detail=str(e))

    @router.get("")
    async def get_all_calibrations(
            device_id: Optional[str] = Query(None, description="Filter by device ID"),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            limit: int = Query(50, ge=1, le=500),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_optional)
    ):
        """Get calibration history with optional filters"""
        user_id_filter = None
        if current_user and current_user["role"] == "operator":
            user_id_filter = current_user["id"]

        calibrations = await CalibrationHistoryStore.get_all_calibrations(
            db=db,
            device_id=device_id,
            sensor_id=sensor_id,  # NEW: Pass sensor_id filter
            user_id=user_id_filter,
            limit=limit
        )
        return {"calibrations": calibrations}

    @router.get("/last")
    async def get_last_calibration(
            device_id: Optional[str] = Query(None, description="Filter by device ID"),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_optional)
    ):
        """Get last calibration with optional filters"""
        calibration = await CalibrationHistoryStore.get_last_calibration(
            db=db,
            device_id=device_id,
            sensor_id=sensor_id  # NEW: Pass sensor_id filter
        )

        if not calibration:
            return {"calibration": None}

        if current_user and current_user["role"] == "operator":
            if calibration.get("performed_by") != current_user["id"]:
                return {"calibration": None}

        return {"calibration": calibration}

    @router.delete("/{calibration_id}")
    async def delete_calibration(
            calibration_id: int,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Delete calibration (Admin only)"""
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

        try:
            success = await CalibrationHistoryStore.delete_calibration(
                db=db,
                calibration_id=calibration_id,
                user_id=current_user["id"]
            )

            if success:
                await AuditService.log_action(
                    db=db,
                    user_id=current_user["id"],
                    action="calibration_delete",
                    entity_type="calibration",
                    entity_id=str(calibration_id),
                    new_value=f"Deleted calibration {calibration_id}",
                    status="success"
                )
                return {"message": "Deleted successfully"}

            raise HTTPException(status_code=404, detail="Calibration not found")
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @router.get("/stats")
    async def get_calibration_stats(
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_optional)
    ):
        """Get calibration statistics"""
        where_clauses = []
        params = []

        if current_user and current_user["role"] == "operator":
            where_clauses.append("performed_by = ?")
            params.append(current_user["id"])

        if sensor_id:
            where_clauses.append("sensor_id = ?")
            params.append(sensor_id)

        where_clause = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        # Total calibrations
        cursor = await db.execute(
            f"SELECT COUNT(*) FROM calibrations {where_clause}",
            tuple(params)
        )
        total = (await cursor.fetchone())[0]

        # Calibrations by mode
        cursor = await db.execute(
            f"SELECT mode, COUNT(*) FROM calibrations {where_clause} GROUP BY mode",
            tuple(params)
        )
        by_mode = {row[0]: row[1] for row in await cursor.fetchall()}

        # Average slope
        cursor = await db.execute(
            f"SELECT AVG(slope_average) FROM calibrations {where_clause}",
            tuple(params)
        )
        avg_slope = (await cursor.fetchone())[0] or 0.0

        stats = {
            "total_calibrations": total,
            "by_mode": by_mode,
            "average_slope": round(avg_slope, 2)
        }

        if sensor_id:
            stats["sensor_id"] = sensor_id

        return stats

    @router.get("/export")
    async def export_calibrations_csv(
            device_id: Optional[str] = Query(None, description="Filter by device ID"),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_optional)
    ):
        """Export calibration history to CSV format (Lab User+ only)"""
        import csv
        import io
        
        # Check export_data permission
        if current_user and not AuthService.has_permission(current_user["role"], "export_data"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to export data"
            )
        
        user_id_filter = None
        if current_user and current_user["role"] == "operator":
            user_id_filter = current_user["id"]

        calibrations = await CalibrationHistoryStore.get_all_calibrations(
            db=db,
            device_id=device_id,
            sensor_id=sensor_id,
            user_id=user_id_filter,
            limit=1000
        )

        # Generate CSV
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(['ID', 'Date', 'Sensor ID', 'Device ID', 'Mode', 'Temperature (°C)', 
                        'Slope Average (%)', 'Performed By', 'Notes'])

        for cal in calibrations:
            writer.writerow([
                cal.get('id', ''),
                cal.get('timestamp', '')[:19],
                cal.get('sensor_id', 'N/A'),
                cal.get('device_id', ''),
                cal.get('mode', ''),
                f"{cal.get('temperature', 0):.1f}",
                f"{cal.get('slope_average', 0):.2f}",
                cal.get('performed_by_username', 'Unknown'),
                cal.get('notes', '')
            ])

        csv_content = output.getvalue()
        output.close()

        if current_user:
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="calibration_export",
                entity_type="calibration",
                new_value=f"Exported {len(calibrations)} calibration records",
                status="success"
            )

        return {
            "success": True,
            "count": len(calibrations),
            "csv": csv_content
        }

    @router.get("/export-pdf")
    async def export_calibrations_pdf(
            device_id: Optional[str] = Query(None, description="Filter by device ID"),
            sensor_id: Optional[str] = Query(None, description="Filter by sensor ID"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: Optional[dict] = Depends(get_current_user_optional)
    ):
        """Export calibration history to PDF format (Lab User+ only)"""
        from ...utils.pdf_generator import PDFGenerator
        from fastapi.responses import Response
        from datetime import datetime
        
        # Check export_data permission
        if current_user and not AuthService.has_permission(current_user["role"], "export_data"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to export data"
            )
        
        user_id_filter = None
        if current_user and current_user["role"] == "operator":
            user_id_filter = current_user["id"]

        calibrations = await CalibrationHistoryStore.get_all_calibrations(
            db=db,
            device_id=device_id,
            sensor_id=sensor_id,
            user_id=user_id_filter,
            limit=1000
        )

        # Convert to format expected by PDF generator
        cal_data = []
        for cal in calibrations:
            cal_data.append({
                "id": cal.get('id', ''),
                "timestamp": cal.get('timestamp', ''),
                "sensor_id": cal.get('sensor_id', 'N/A'),
                "calibration_type": cal.get('mode', ''),
                "ph_value": 0.0,  # Not stored in current schema
                "slope": cal.get('slope_average', 0),
                "offset": 0.0,  # Not stored in current schema
                "status": "completed"
            })

        # Generate PDF
        pdf_gen = PDFGenerator("Calibration History Report")
        pdf_bytes = pdf_gen.generate_calibration_pdf(cal_data)

        if current_user:
            await AuditService.log_action(
                db=db,
                user_id=current_user["id"],
                action="calibration_export_pdf",
                entity_type="calibration",
                new_value=f"Exported {len(calibrations)} calibration records as PDF",
                status="success"
            )

        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f"attachment; filename=calibration_history_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
            }
        )

    return router