import aiosqlite
from typing import List, Dict, Optional
from datetime import datetime
import logging

logger = logging.getLogger(__name__)


class CalibrationHistoryStore:
    """Store for managing calibration history in database"""

    @staticmethod
    async def save_calibration(
        db: aiosqlite.Connection,
        device_id: str,
        mode: str,
        temperature: float,
        slope_average: float,
        points: List[Dict],
        user_id: Optional[int] = None,
        notes: Optional[str] = None,
        sensor_id: Optional[str] = None  # NEW: sensor_id parameter
    ) -> Dict:
        """Save a calibration to database"""
        try:
            # Generate calibration ID
            calibration_id = f"cal_{int(datetime.now().timestamp())}"

            # Insert calibration record with sensor_id
            cursor = await db.execute("""
                INSERT INTO calibrations (
                    calibration_id, device_id, mode, temperature, 
                    slope_average, performed_by, notes, status, sensor_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                calibration_id,
                device_id,
                mode,
                temperature,
                slope_average,
                user_id,
                notes,
                "completed",
                sensor_id  # NEW: Include sensor_id
            ))

            cal_id = cursor.lastrowid

            # Insert calibration points
            for point in points:
                await db.execute("""
                    INSERT INTO calibration_points (
                        calibration_id, step, buffer_ph, buffer_name,
                        captured_voltage, datetime
                    ) VALUES (?, ?, ?, ?, ?, ?)
                """, (
                    cal_id,
                    point["step"],
                    point["buffer_ph"],
                    point["buffer_name"],
                    point["captured_voltage"],
                    point["datetime"]
                ))

            await db.commit()

            logger.info(f"✅ Calibration saved: {calibration_id} by user {user_id}")

            return {
                "id": cal_id,
                "calibration_id": calibration_id,
                "device_id": device_id,
                "mode": mode,
                "temperature": temperature,
                "slope_average": slope_average,
                "timestamp": datetime.now().isoformat()
            }

        except Exception as e:
            logger.error(f"Failed to save calibration: {e}")
            await db.rollback()
            raise

    @staticmethod
    async def get_all_calibrations(
        db: aiosqlite.Connection,
        device_id: Optional[str] = None,
        sensor_id: Optional[str] = None,  # NEW: sensor_id filter
        user_id: Optional[int] = None,
        limit: int = 50
    ) -> List[Dict]:
        """Get all calibrations with optional filters"""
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

        if sensor_id:  # NEW: Filter by sensor_id
            query += " AND c.sensor_id = ?"
            params.append(sensor_id)

        if user_id:
            query += " AND c.performed_by = ?"
            params.append(user_id)

        query += " ORDER BY c.timestamp DESC LIMIT ?"
        params.append(limit)

        cursor = await db.execute(query, params)
        calibrations = await cursor.fetchall()

        if not calibrations:
            return []

        # Fetch all calibration points in one query (fix N+1 problem)
        cal_ids = [cal["id"] for cal in calibrations]
        points_query = """
            SELECT * FROM calibration_points 
            WHERE calibration_id IN ({})
            ORDER BY calibration_id, step
        """.format(','.join(['?'] * len(cal_ids)))
        
        points_cursor = await db.execute(points_query, cal_ids)
        all_points = await points_cursor.fetchall()
        
        # Group points by calibration_id
        points_by_cal_id = {}
        for point in all_points:
            cal_id = point["calibration_id"]
            if cal_id not in points_by_cal_id:
                points_by_cal_id[cal_id] = []
            points_by_cal_id[cal_id].append(dict(point))

        # Build result with points attached
        result = []
        for cal in calibrations:
            cal_dict = dict(cal)
            cal_dict["points"] = points_by_cal_id.get(cal_dict["id"], [])
            result.append(cal_dict)

        return result

    @staticmethod
    async def get_last_calibration(
        db: aiosqlite.Connection,
        device_id: Optional[str] = None,
        sensor_id: Optional[str] = None  # NEW: sensor_id filter
    ) -> Optional[Dict]:
        """Get the most recent calibration"""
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

        if sensor_id:  # NEW: Filter by sensor_id
            query += " AND c.sensor_id = ?"
            params.append(sensor_id)

        query += " ORDER BY c.timestamp DESC LIMIT 1"

        cursor = await db.execute(query, params)
        cal = await cursor.fetchone()

        if not cal:
            return None

        cal_dict = dict(cal)

        # Get calibration points
        points_cursor = await db.execute("""
            SELECT * FROM calibration_points 
            WHERE calibration_id = ?
            ORDER BY step
        """, (cal_dict["id"],))
        points = await points_cursor.fetchall()
        cal_dict["points"] = [dict(p) for p in points]

        return cal_dict

    @staticmethod
    async def delete_calibration(
        db: aiosqlite.Connection,
        calibration_id: int,
        user_id: int
    ) -> bool:
        """Delete a calibration (cascades to points)"""
        try:
            # Get calibration info for audit log
            cursor = await db.execute(
                "SELECT * FROM calibrations WHERE id = ?",
                (calibration_id,)
            )
            cal = await cursor.fetchone()

            if not cal:
                return False

            # Delete calibration (points cascade)
            await db.execute("DELETE FROM calibrations WHERE id = ?", (calibration_id,))
            await db.commit()

            logger.info(f"✅ Calibration {calibration_id} deleted by user {user_id}")
            return True

        except Exception as e:
            logger.error(f"Failed to delete calibration: {e}")
            await db.rollback()
            raise

    @staticmethod
    async def clear_all_history(db: aiosqlite.Connection) -> bool:
        """Clear all calibration history"""
        try:
            await db.execute("DELETE FROM calibration_points")
            await db.execute("DELETE FROM calibrations")
            await db.commit()

            logger.info("✅ All calibration history cleared")
            return True

        except Exception as e:
            logger.error(f"Failed to clear history: {e}")
            await db.rollback()
            raise

    @staticmethod
    async def get_calibration_stats(
        db: aiosqlite.Connection,
        device_id: Optional[str] = None
    ) -> Dict:
        """Get calibration statistics"""
        query_params = []
        where_clause = ""

        if device_id:
            where_clause = "WHERE device_id = ?"
            query_params.append(device_id)

        # Total calibrations
        cursor = await db.execute(
            f"SELECT COUNT(*) as total FROM calibrations {where_clause}",
            query_params
        )
        total = (await cursor.fetchone())["total"]

        # Average slope
        cursor = await db.execute(
            f"SELECT AVG(slope_average) as avg_slope FROM calibrations {where_clause}",
            query_params
        )
        avg_slope = (await cursor.fetchone())["avg_slope"]

        # Calibrations by user
        cursor = await db.execute(f"""
            SELECT 
                u.username,
                COUNT(*) as count
            FROM calibrations c
            JOIN users u ON c.performed_by = u.id
            {where_clause}
            GROUP BY u.username
            ORDER BY count DESC
        """, query_params)
        by_user = await cursor.fetchall()

        return {
            "total_calibrations": total,
            "average_slope": round(avg_slope, 2) if avg_slope else 0,
            "by_user": [dict(u) for u in by_user]
        }


