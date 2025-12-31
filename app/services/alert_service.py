"""
Alert Service - Business logic for alert management with multi-sensor support
"""
import aiosqlite
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any
import json


class AlertService:
    def __init__(self, db: aiosqlite.Connection):
        self.db = db

    async def create_alert(
            self,
            sensor_type: str,
            alert_type: str,
            severity: str,
            title: str,
            message: str,
            current_value: float,
            threshold_value: Optional[float] = None,
            metadata: Optional[dict] = None,
            sensor_id: Optional[str] = None  # NEW: Link alert to specific sensor
    ) -> int:
        """Create a new alert"""
        metadata_json = json.dumps(metadata) if metadata else None

        cursor = await self.db.execute("""
            INSERT INTO alerts (
                sensor_type, alert_type, severity, title, message,
                current_value, threshold_value, metadata, sensor_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            sensor_type, alert_type, severity, title, message,
            current_value, threshold_value, metadata_json, sensor_id
        ))

        await self.db.commit()
        return cursor.lastrowid

    async def get_alerts(
            self,
            active_only: Optional[bool] = None,
            severity: Optional[str] = None,
            sensor_id: Optional[str] = None,  # NEW: Filter by sensor
            limit: int = 50
    ) -> List[Dict[str, Any]]:
        """Get alerts with optional filters"""
        query = "SELECT * FROM alerts WHERE 1=1"
        params = []

        if active_only:
            query += " AND is_active = ?"
            params.append(True)

        if severity:
            query += " AND severity = ?"
            params.append(severity)

        if sensor_id:
            query += " AND sensor_id = ?"
            params.append(sensor_id)

        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)

        cursor = await self.db.execute(query, params)
        rows = await cursor.fetchall()

        alerts = []
        for row in rows:
            alert = dict(row)
            # Parse metadata if exists
            if alert.get('metadata'):
                try:
                    alert['metadata'] = json.loads(alert['metadata'])
                except:
                    alert['metadata'] = {}
            alerts.append(alert)

        return alerts

    async def get_active_alert_count(self, sensor_id: Optional[str] = None) -> int:
        """Get count of active alerts, optionally filtered by sensor"""
        if sensor_id:
            cursor = await self.db.execute(
                "SELECT COUNT(*) FROM alerts WHERE is_active = ? AND sensor_id = ?",
                (True, sensor_id)
            )
        else:
            cursor = await self.db.execute(
                "SELECT COUNT(*) FROM alerts WHERE is_active = ?",
                (True,)
            )
        result = await cursor.fetchone()
        return result[0] if result else 0

    async def get_alert_by_id(self, alert_id: int) -> Optional[Dict[str, Any]]:
        """Get alert by ID"""
        cursor = await self.db.execute(
            "SELECT * FROM alerts WHERE id = ?",
            (alert_id,)
        )
        row = await cursor.fetchone()

        if row:
            alert = dict(row)
            if alert.get('metadata'):
                try:
                    alert['metadata'] = json.loads(alert['metadata'])
                except:
                    alert['metadata'] = {}
            return alert
        return None

    async def dismiss_alert(self, alert_id: int, user_id: int) -> bool:
        """Dismiss/resolve an alert"""
        cursor = await self.db.execute("""
            UPDATE alerts
            SET is_active = ?,
                resolved_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime'),
                resolved_by = ?,
                acknowledged = ?
            WHERE id = ?
        """, (False, user_id, True, alert_id))

        await self.db.commit()
        return cursor.rowcount > 0

    async def acknowledge_alert(self, alert_id: int, user_id: int) -> bool:
        """Acknowledge an alert without dismissing"""
        cursor = await self.db.execute("""
            UPDATE alerts
            SET acknowledged = ?,
                acknowledged_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime'),
                acknowledged_by = ?
            WHERE id = ?
        """, (True, user_id, alert_id))

        await self.db.commit()
        return cursor.rowcount > 0

    async def delete_alert(self, alert_id: int) -> bool:
        """Delete an alert permanently"""
        cursor = await self.db.execute("DELETE FROM alerts WHERE id = ?", (alert_id,))
        await self.db.commit()
        return cursor.rowcount > 0

    # Alert Settings Methods

    async def get_alert_settings(self) -> Dict[str, Any]:
        """Get all alert threshold settings"""
        cursor = await self.db.execute("SELECT * FROM alert_settings")
        rows = await cursor.fetchall()

        settings = {}
        for row in rows:
            row_dict = dict(row)
            sensor_type = row_dict.pop('sensor_type')
            settings[sensor_type] = row_dict

        return settings

    async def get_sensor_alert_settings(self, sensor_type: str) -> Optional[Dict[str, Any]]:
        """Get alert settings for specific sensor"""
        cursor = await self.db.execute(
            "SELECT * FROM alert_settings WHERE sensor_type = ?",
            (sensor_type,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def save_alert_settings(self, settings: dict, user_id: int) -> None:
        """Save alert threshold settings"""
        for sensor_type, config in settings.items():
            # Check if settings exist
            existing = await self.get_sensor_alert_settings(sensor_type)

            if existing:
                # Update existing settings
                await self.db.execute("""
                    UPDATE alert_settings
                    SET mode = ?,
                        min_value = ?,
                        max_value = ?,
                        enabled = ?,
                        severity = ?,
                        updated_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime'),
                        updated_by = ?
                    WHERE sensor_type = ?
                """, (
                    config['mode'],
                    config['min_value'],
                    config['max_value'],
                    config['enabled'],
                    config['severity'],
                    user_id,
                    sensor_type
                ))
            else:
                # Insert new settings
                await self.db.execute("""
                    INSERT INTO alert_settings (
                        sensor_type, mode, min_value, max_value,
                        enabled, severity, created_by
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (
                    sensor_type,
                    config['mode'],
                    config['min_value'],
                    config['max_value'],
                    config['enabled'],
                    config['severity'],
                    user_id
                ))

        await self.db.commit()

    async def get_alert_history(
            self,
            days: int = 7,
            sensor_id: Optional[str] = None  # NEW: Filter by sensor
    ) -> List[Dict[str, Any]]:
        """Get alert history for the past N days"""
        start_date = datetime.now() - timedelta(days=days)

        if sensor_id:
            cursor = await self.db.execute("""
                SELECT * FROM alerts
                WHERE created_at >= ? AND sensor_id = ?
                ORDER BY created_at DESC
            """, (start_date.strftime('%Y-%m-%d %H:%M:%S'), sensor_id))
        else:
            cursor = await self.db.execute("""
                SELECT * FROM alerts
                WHERE created_at >= ?
                ORDER BY created_at DESC
            """, (start_date.strftime('%Y-%m-%d %H:%M:%S'),))

        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def get_alert_statistics(self, sensor_id: Optional[str] = None) -> Dict[str, Any]:
        """Get alert statistics, optionally filtered by sensor"""
        where_clause = f"WHERE sensor_id = '{sensor_id}'" if sensor_id else ""

        # Total alerts
        cursor = await self.db.execute(f"SELECT COUNT(*) FROM alerts {where_clause}")
        total = (await cursor.fetchone())[0]

        # Active alerts
        active_where = f"WHERE is_active = 1 AND sensor_id = '{sensor_id}'" if sensor_id else "WHERE is_active = 1"
        cursor = await self.db.execute(f"SELECT COUNT(*) FROM alerts {active_where}")
        active = (await cursor.fetchone())[0]

        # By severity
        cursor = await self.db.execute(f"""
            SELECT severity, COUNT(*) as count
            FROM alerts
            {active_where}
            GROUP BY severity
        """)
        severity_counts = {row[0]: row[1] for row in await cursor.fetchall()}

        # By sensor type
        cursor = await self.db.execute(f"""
            SELECT sensor_type, COUNT(*) as count
            FROM alerts
            {active_where}
            GROUP BY sensor_type
        """)
        sensor_counts = {row[0]: row[1] for row in await cursor.fetchall()}

        # Alerts in last 24 hours
        yesterday = datetime.now() - timedelta(days=1)
        day_where = f"WHERE created_at >= ? AND sensor_id = ?" if sensor_id else "WHERE created_at >= ?"
        params = (yesterday.strftime('%Y-%m-%d %H:%M:%S'), sensor_id) if sensor_id else (
            yesterday.strftime('%Y-%m-%d %H:%M:%S'),)

        cursor = await self.db.execute(f"SELECT COUNT(*) FROM alerts {day_where}", params)
        last_24h = (await cursor.fetchone())[0]

        result = {
            "total_alerts": total,
            "active_alerts": active,
            "resolved_alerts": total - active,
            "by_severity": severity_counts,
            "by_sensor": sensor_counts,
            "last_24_hours": last_24h
        }

        if sensor_id:
            result["sensor_id"] = sensor_id

        return result

    # Alert checking logic (called from background task)
    async def check_thresholds(
            self,
            sensor_type: str,
            current_value: float,
            temperature: float,
            sensor_id: Optional[str] = None  # NEW: Associate alert with sensor
    ) -> None:
        """Check if current value exceeds thresholds and create alerts"""
        settings = await self.get_sensor_alert_settings(sensor_type)

        if not settings or not settings['enabled']:
            return

        mode = settings['mode']
        min_val = settings['min_value']
        max_val = settings['max_value']
        severity = settings['severity']

        # Check if alert should be created
        should_alert = False
        alert_type = None
        threshold_value = None

        if mode == 'Min Only' and current_value < min_val:
            should_alert = True
            alert_type = 'below_minimum'
            threshold_value = min_val
        elif mode == 'Max Only' and current_value > max_val:
            should_alert = True
            alert_type = 'above_maximum'
            threshold_value = max_val
        elif mode == 'Both':
            if current_value < min_val:
                should_alert = True
                alert_type = 'below_minimum'
                threshold_value = min_val
            elif current_value > max_val:
                should_alert = True
                alert_type = 'above_maximum'
                threshold_value = max_val

        if should_alert:
            # Check if similar alert already exists and is active for this sensor
            if sensor_id:
                cursor = await self.db.execute("""
                    SELECT id FROM alerts
                    WHERE sensor_type = ?
                    AND alert_type = ?
                    AND is_active = ?
                    AND sensor_id = ?
                    AND created_at > datetime('now', '-5 minutes')
                """, (sensor_type, alert_type, True, sensor_id))
            else:
                cursor = await self.db.execute("""
                    SELECT id FROM alerts
                    WHERE sensor_type = ?
                    AND alert_type = ?
                    AND is_active = ?
                    AND created_at > datetime('now', '-5 minutes')
                """, (sensor_type, alert_type, True))

            existing = await cursor.fetchone()

            # Only create alert if no similar active alert exists in last 5 minutes
            if not existing:
                title = self._generate_alert_title(sensor_type, alert_type, severity, sensor_id)
                message = self._generate_alert_message(
                    sensor_type, current_value, threshold_value, alert_type
                )

                await self.create_alert(
                    sensor_type=sensor_type,
                    alert_type=alert_type,
                    severity=severity.lower(),
                    title=title,
                    message=message,
                    current_value=current_value,
                    threshold_value=threshold_value,
                    sensor_id=sensor_id,
                    metadata={
                        'temperature': temperature,
                        'mode': mode
                    }
                )

    def _generate_alert_title(
            self,
            sensor_type: str,
            alert_type: str,
            severity: str,
            sensor_id: Optional[str] = None
    ) -> str:
        """Generate alert title"""
        sensor_name = sensor_type.upper() if sensor_type != 'temperature' else 'Temperature'

        # Add sensor ID to title if provided
        sensor_prefix = f"[{sensor_id}] " if sensor_id else ""

        if alert_type == 'above_maximum':
            return f"{sensor_prefix}{sensor_name} value exceeds maximum threshold"
        elif alert_type == 'below_minimum':
            return f"{sensor_prefix}{sensor_name} value below minimum threshold"
        else:
            return f"{sensor_prefix}{sensor_name} threshold alert"

    def _generate_alert_message(
            self,
            sensor_type: str,
            current_value: float,
            threshold_value: float,
            alert_type: str
    ) -> str:
        """Generate alert message"""
        unit = 'pH' if sensor_type == 'ph' else '°C'

        if alert_type == 'above_maximum':
            return f"Current: {current_value:.2f} {unit}  Threshold: {threshold_value:.2f} {unit}"
        elif alert_type == 'below_minimum':
            return f"Current: {current_value:.2f} {unit}  Threshold: {threshold_value:.2f} {unit}"
        else:
            return f"Current: {current_value:.2f} {unit}"