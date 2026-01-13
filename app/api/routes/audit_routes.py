from fastapi import APIRouter, Depends, HTTPException, status, Query
from typing import Optional
import aiosqlite
from ...infrastructure.database import get_db
from ...services.auth_service import AuthService
from ...services.audit_service import AuditService


def get_router(get_current_user_dependency) -> APIRouter:
    """
    Audit logging routes.
    These routes are mounted at /api/auth/audit in the main auth router.
    """
    router = APIRouter(prefix="/audit", tags=["audit"])

    @router.get("/all")
    async def get_all_audit_logs(
            limit: int = Query(50, ge=1, le=500),
            offset: int = Query(0, ge=0),
            action: Optional[str] = Query(None),
            user_id: Optional[int] = Query(None),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """
        Get all audit logs with filtering and pagination (Admin/Super Admin only)

        Query parameters:
        - limit: Number of records to return (1-500, default 50)
        - offset: Number of records to skip (default 0)
        - action: Filter by action type (optional)
        - user_id: Filter by user ID (optional)
        """
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to view audit logs"
            )

        # Build query
        query = """
                SELECT al.id, \
                       al.user_id, \
                       u.username, \
                       al.action, \
                       al.entity_type, \
                       al.entity_id, \
                       al.old_value, \
                       al.new_value, \
                       al.ip_address, \
                       al.status, \
                       al.timestamp
                FROM audit_logs al
                         LEFT JOIN users u ON al.user_id = u.id
                WHERE 1 = 1 \
                """
        params = []

        if action:
            query += " AND al.action = ?"
            params.append(action)

        if user_id is not None:
            query += " AND al.user_id = ?"
            params.append(user_id)

        # Get total count
        count_query = f"SELECT COUNT(*) as total FROM ({query}) as filtered"
        cursor = await db.execute(count_query, params)
        total_row = await cursor.fetchone()
        total = total_row[0] if total_row else 0

        # Get paginated results
        query += " ORDER BY al.timestamp DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        cursor = await db.execute(query, params)
        rows = await cursor.fetchall()

        logs = []
        for row in rows:
            # Create details from old_value and new_value
            details = None
            if row[6] or row[7]:  # old_value or new_value
                if row[6] and row[7]:
                    details = f"Changed from '{row[6]}' to '{row[7]}'"
                elif row[7]:
                    details = str(row[7])
                elif row[6]:
                    details = str(row[6])

            logs.append({
                "id": row[0],
                "user_id": row[1],
                "username": row[2],
                "action": row[3],
                "entity_type": row[4],
                "entity_id": row[5],
                "old_value": row[6],
                "new_value": row[7],
                "ip_address": row[8],
                "status": row[9],
                "timestamp": row[10],
                "details": details,  # Constructed from old/new values
            })

        return {
            "logs": logs,
            "total": total,
            "limit": limit,
            "offset": offset
        }

    @router.get("/me")
    async def get_my_audit_logs(
            limit: int = Query(50, ge=1, le=500),
            offset: int = Query(0, ge=0),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """
        Get current user's audit logs

        Query parameters:
        - limit: Number of records to return (1-500, default 50)
        - offset: Number of records to skip (default 0)
        """
        query = """
                SELECT al.id, \
                       al.user_id, \
                       u.username, \
                       al.action, \
                       al.entity_type, \
                       al.entity_id, \
                       al.old_value, \
                       al.new_value, \
                       al.ip_address, \
                       al.status, \
                       al.timestamp
                FROM audit_logs al
                         LEFT JOIN users u ON al.user_id = u.id
                WHERE al.user_id = ?
                ORDER BY al.timestamp DESC LIMIT ? \
                OFFSET ? \
                """

        cursor = await db.execute(query, (current_user["id"], limit, offset))
        rows = await cursor.fetchall()

        logs = []
        for row in rows:
            # Create details from old_value and new_value
            details = None
            if row[6] or row[7]:  # old_value or new_value
                if row[6] and row[7]:
                    details = f"Changed from '{row[6]}' to '{row[7]}'"
                elif row[7]:
                    details = str(row[7])
                elif row[6]:
                    details = str(row[6])

            logs.append({
                "id": row[0],
                "user_id": row[1],
                "username": row[2],
                "action": row[3],
                "entity_type": row[4],
                "entity_id": row[5],
                "old_value": row[6],
                "new_value": row[7],
                "ip_address": row[8],
                "status": row[9],
                "timestamp": row[10],
                "details": details,
            })

        # Get total count
        count_cursor = await db.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE user_id = ?",
            (current_user["id"],)
        )
        count_row = await count_cursor.fetchone()
        total = count_row[0] if count_row else 0

        return {
            "logs": logs,
            "total": total,
            "limit": limit,
            "offset": offset
        }

    @router.get("/my-activity")
    async def get_my_activity(
            days: int = Query(7, ge=1, le=90),
            limit: int = Query(50, ge=1, le=500),
            offset: int = Query(0, ge=0),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """
        Get current user's activity logs (alias for /me with time filtering)

        Query parameters:
        - days: Number of days to look back (1-90, default 7)
        - limit: Number of records to return (1-500, default 50)
        - offset: Number of records to skip (default 0)
        """
        query = """
                SELECT al.id, \
                       al.user_id, \
                       u.username, \
                       al.action, \
                       al.entity_type, \
                       al.entity_id, \
                       al.old_value, \
                       al.new_value, \
                       al.ip_address, \
                       al.status, \
                       al.timestamp
                FROM audit_logs al
                         LEFT JOIN users u ON al.user_id = u.id
                WHERE al.user_id = ?
                AND al.timestamp >= datetime('now', '-' || ? || ' days')
                ORDER BY al.timestamp DESC LIMIT ? \
                OFFSET ? \
                """

        cursor = await db.execute(query, (current_user["id"], days, limit, offset))
        rows = await cursor.fetchall()

        logs = []
        for row in rows:
            # Create details from old_value and new_value
            details = None
            if row[6] or row[7]:  # old_value or new_value
                if row[6] and row[7]:
                    details = f"Changed from '{row[6]}' to '{row[7]}'"
                elif row[7]:
                    details = str(row[7])
                elif row[6]:
                    details = str(row[6])

            logs.append({
                "id": row[0],
                "user_id": row[1],
                "username": row[2],
                "action": row[3],
                "entity_type": row[4],
                "entity_id": row[5],
                "old_value": row[6],
                "new_value": row[7],
                "ip_address": row[8],
                "status": row[9],
                "timestamp": row[10],
                "details": details,
            })

        # Get total count (within days range)
        count_cursor = await db.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE user_id = ? AND timestamp >= datetime('now', '-' || ? || ' days')",
            (current_user["id"], days)
        )
        count_row = await count_cursor.fetchone()
        total = count_row[0] if count_row else 0

        return {
            "logs": logs,
            "total": total,
            "limit": limit,
            "offset": offset,
            "days": days
        }

    @router.get("/user/{user_id}")
    async def get_user_audit_logs(
            user_id: int,
            limit: int = Query(50, ge=1, le=500),
            offset: int = Query(0, ge=0),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """
        Get specific user's audit logs (Admin/Super Admin only, or own logs)

        Path parameters:
        - user_id: ID of the user

        Query parameters:
        - limit: Number of records to return (1-500, default 50)
        - offset: Number of records to skip (default 0)
        """
        # Check permission
        if user_id != current_user["id"]:
            if not AuthService.check_permission(current_user["role"], "admin"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Not authorized to view other users' audit logs"
                )

        query = """
                SELECT al.id, \
                       al.user_id, \
                       u.username, \
                       al.action, \
                       al.entity_type, \
                       al.entity_id, \
                       al.old_value, \
                       al.new_value, \
                       al.ip_address, \
                       al.status, \
                       al.timestamp
                FROM audit_logs al
                         LEFT JOIN users u ON al.user_id = u.id
                WHERE al.user_id = ?
                ORDER BY al.timestamp DESC LIMIT ? \
                OFFSET ? \
                """

        cursor = await db.execute(query, (user_id, limit, offset))
        rows = await cursor.fetchall()

        logs = []
        for row in rows:
            # Create details from old_value and new_value
            details = None
            if row[6] or row[7]:  # old_value or new_value
                if row[6] and row[7]:
                    details = f"Changed from '{row[6]}' to '{row[7]}'"
                elif row[7]:
                    details = str(row[7])
                elif row[6]:
                    details = str(row[6])

            logs.append({
                "id": row[0],
                "user_id": row[1],
                "username": row[2],
                "action": row[3],
                "entity_type": row[4],
                "entity_id": row[5],
                "old_value": row[6],
                "new_value": row[7],
                "ip_address": row[8],
                "status": row[9],
                "timestamp": row[10],
                "details": details,
            })

        # Get total count
        count_cursor = await db.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE user_id = ?",
            (user_id,)
        )
        count_row = await count_cursor.fetchone()
        total = count_row[0] if count_row else 0

        return {
            "logs": logs,
            "total": total,
            "limit": limit,
            "offset": offset
        }

    @router.get("/stats")
    async def get_audit_stats(
            days: int = Query(7, ge=1, le=90),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """
        Get audit statistics (Admin/Super Admin only)

        Query parameters:
        - days: Number of days to look back (1-90, default 7)
        """
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to view audit statistics"
            )

        # Get activity counts by action
        query = """
                SELECT
                    action, COUNT (*) as count, SUM (CASE WHEN status = 'success' THEN 1 ELSE 0 END) as success_count, SUM (CASE WHEN status = 'failed' THEN 1 ELSE 0 END) as failed_count
                FROM audit_logs
                WHERE timestamp >= datetime('now', '-' || ? || ' days')
                GROUP BY action
                ORDER BY count DESC \
                """

        cursor = await db.execute(query, (days,))
        rows = await cursor.fetchall()

        action_stats = []
        for row in rows:
            action_stats.append({
                "action": row[0],
                "total": row[1],
                "success": row[2],
                "failed": row[3]
            })

        # Get total logs count
        total_cursor = await db.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE timestamp >= datetime('now', '-' || ? || ' days')",
            (days,)
        )
        total_row = await total_cursor.fetchone()
        total_logs = total_row[0] if total_row else 0

        # Get unique users count
        users_cursor = await db.execute(
            "SELECT COUNT(DISTINCT user_id) FROM audit_logs WHERE timestamp >= datetime('now', '-' || ? || ' days')",
            (days,)
        )
        users_row = await users_cursor.fetchone()
        unique_users = users_row[0] if users_row else 0

        return {
            "total_logs": total_logs,
            "unique_users": unique_users,
            "action_stats": action_stats,
            "days": days
        }

    @router.get("/export")
    async def export_audit_csv(
            action: Optional[str] = Query(None),
            user_id: Optional[int] = Query(None),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Export audit logs to CSV format (Lab User+ only)"""
        import csv
        import io
        
        # Check export_data permission
        if not AuthService.has_permission(current_user["role"], "export_data"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to export data"
            )
        
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to export audit logs"
            )

        # Build query
        query = """
            SELECT al.id, al.timestamp, u.username, al.action, 
                   al.entity_type, al.entity_id, al.status, 
                   al.old_value, al.new_value
            FROM audit_logs al
            LEFT JOIN users u ON al.user_id = u.id
            WHERE 1 = 1
        """
        params = []

        if action:
            query += " AND al.action = ?"
            params.append(action)

        if user_id is not None:
            query += " AND al.user_id = ?"
            params.append(user_id)

        query += " ORDER BY al.timestamp DESC LIMIT 1000"

        cursor = await db.execute(query, tuple(params))
        rows = await cursor.fetchall()

        # Generate CSV
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(['ID', 'Timestamp', 'User', 'Action', 'Entity Type', 'Entity ID', 'Status', 'Old Value', 'New Value'])

        for row in rows:
            writer.writerow(row)

        csv_content = output.getvalue()
        output.close()

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="audit_export",
            entity_type="audit",
            new_value=f"Exported {len(rows)} audit records",
            status="success"
        )

        return {
            "success": True,
            "count": len(rows),
            "csv": csv_content
        }

    @router.get("/export-pdf")
    async def export_audit_pdf(
            action: Optional[str] = Query(None),
            user_id: Optional[int] = Query(None),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user_dependency)
    ):
        """Export audit logs to PDF format (Lab User+ only)"""
        from ...utils.pdf_generator import PDFGenerator
        from fastapi.responses import Response
        from datetime import datetime
        
        # Check export_data permission
        if not AuthService.has_permission(current_user["role"], "export_data"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to export data"
            )
        
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to export audit logs"
            )

        # Build query
        query = """
            SELECT al.id, al.timestamp, u.username, al.action, 
                   al.entity_type, al.status
            FROM audit_logs al
            LEFT JOIN users u ON al.user_id = u.id
            WHERE 1 = 1
        """
        params = []

        if action:
            query += " AND al.action = ?"
            params.append(action)

        if user_id is not None:
            query += " AND al.user_id = ?"
            params.append(user_id)

        query += " ORDER BY al.timestamp DESC LIMIT 1000"

        cursor = await db.execute(query, tuple(params))
        rows = await cursor.fetchall()

        # Convert to list of dicts
        audits = []
        for row in rows:
            audits.append({
                "id": row[0],
                "timestamp": row[1],
                "user_name": row[2],
                "action": row[3],
                "entity_type": row[4],
                "status": row[5]
            })

        # Generate PDF
        pdf_gen = PDFGenerator("Audit Trail Report")
        pdf_bytes = pdf_gen.generate_audit_pdf(audits)

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="audit_export_pdf",
            entity_type="audit",
            new_value=f"Exported {len(rows)} audit records as PDF",
            status="success"
        )

        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f"attachment; filename=audit_trail_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
            }
        )

    return router