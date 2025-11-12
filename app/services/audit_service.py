import aiosqlite
from typing import Optional
from datetime import datetime
import logging

logger = logging.getLogger(__name__)


class AuditService:
    @staticmethod
    async def log_action(
        db: aiosqlite.Connection,
        action: str,
        entity_type: Optional[str] = None,
        entity_id: Optional[str] = None,
        user_id: Optional[int] = None,
        old_value: Optional[str] = None,
        new_value: Optional[str] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
        status: str = "success",
        error_message: Optional[str] = None
    ) -> int:
        """Log an action to audit trail"""
        try:
            cursor = await db.execute("""
                INSERT INTO audit_logs (
                    user_id, action, entity_type, entity_id,
                    old_value, new_value, ip_address, user_agent,
                    status, error_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                user_id, action, entity_type, entity_id,
                old_value, new_value, ip_address, user_agent,
                status, error_message
            ))

            await db.commit()
            logger.info(f"Audit log: {action} by user {user_id} - {status}")
            return cursor.lastrowid

        except Exception as e:
            logger.error(f"Failed to log audit action: {e}")
            return -1

    @staticmethod
    async def get_audit_logs(
        db: aiosqlite.Connection,
        user_id: Optional[int] = None,
        action: Optional[str] = None,
        entity_type: Optional[str] = None,
        limit: int = 100,
        offset: int = 0
    ) -> list:
        """Get audit logs with filters"""
        query = """
            SELECT 
                al.*,
                u.username,
                u.full_name
            FROM audit_logs al
            LEFT JOIN users u ON al.user_id = u.id
            WHERE 1=1
        """
        params = []

        if user_id:
            query += " AND al.user_id = ?"
            params.append(user_id)

        if action:
            query += " AND al.action = ?"
            params.append(action)

        if entity_type:
            query += " AND al.entity_type = ?"
            params.append(entity_type)

        query += " ORDER BY al.timestamp DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        cursor = await db.execute(query, params)
        logs = await cursor.fetchall()

        return [dict(log) for log in logs]

    @staticmethod
    async def get_user_activity(
        db: aiosqlite.Connection,
        user_id: int,
        days: int = 7
    ) -> dict:
        """Get user activity summary"""
        cursor = await db.execute("""
            SELECT 
                action,
                COUNT(*) as count,
                MAX(timestamp) as last_action
            FROM audit_logs
            WHERE user_id = ?
            AND timestamp >= datetime('now', '-' || ? || ' days')
            GROUP BY action
            ORDER BY count DESC
        """, (user_id, days))

        activities = await cursor.fetchall()

        return {
            "user_id": user_id,
            "days": days,
            "activities": [dict(act) for act in activities]
        }

    @staticmethod
    async def get_calibration_history_with_user(
        db: aiosqlite.Connection,
        device_id: Optional[str] = None,
        limit: int = 50
    ) -> list:
        """Get calibration history with user information"""
        query = """
            SELECT 
                c.*,
                u.username as performed_by_username,
                u.full_name as performed_by_name
            FROM calibrations c
            LEFT JOIN users u ON c.performed_by = u.id
            WHERE 1=1
        """
        params = []

        if device_id:
            query += " AND c.device_id = ?"
            params.append(device_id)

        query += " ORDER BY c.timestamp DESC LIMIT ?"
        params.append(limit)

        cursor = await db.execute(query, params)
        calibrations = await cursor.fetchall()

        return [dict(cal) for cal in calibrations]



