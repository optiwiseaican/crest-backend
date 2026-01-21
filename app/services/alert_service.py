"""
Alert Service - Business logic for alert management with multi-sensor support

Enhanced with:
- Auto-resolution when sensor values return to normal
- Alert summary statistics for dashboard
- Unacknowledged alert tracking
- Improved sensor-specific filtering
"""
import aiosqlite
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any
import json
import logging

logger = logging.getLogger(__name__)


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

    async def get_sensor_alert_settings(
            self,
            sensor_type: str,
            sensor_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Get alert settings for specific sensor
        
        Args:
            sensor_type: Type of sensor ('ph', 'temperature')
            sensor_id: Optional specific sensor ID (e.g., 'PH-1', 'PH-2')
        
        Returns:
            Dictionary with alert settings or None if not found
        """
        if sensor_id:
            # Get settings for specific sensor
            cursor = await self.db.execute(
                "SELECT * FROM alert_settings WHERE sensor_type = ? AND sensor_id = ?",
                (sensor_type, sensor_id)
            )
        else:
            # Get general settings (sensor_id IS NULL)
            cursor = await self.db.execute(
                "SELECT * FROM alert_settings WHERE sensor_type = ? AND sensor_id IS NULL",
                (sensor_type,)
            )
        
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def save_alert_settings(
            self,
            settings: dict,
            user_id: int,
            sensor_id: Optional[str] = None
    ) -> None:
        """
        Save alert threshold settings
        
        Args:
            settings: Dictionary with sensor_type as key and config as value
            user_id: ID of user saving the settings
            sensor_id: Optional sensor ID for per-sensor configuration
        """
        for sensor_type, config in settings.items():
            # Extract sensor_id from config if provided
            config_sensor_id = config.get('sensor_id', sensor_id)
            
            # Check if settings exist
            existing = await self.get_sensor_alert_settings(sensor_type, config_sensor_id)

            if existing:
                # Update existing settings
                await self.db.execute("""
                    UPDATE alert_settings
                    SET mode = ?,
                        min_value = ?,
                        max_value = ?,
                        enabled = ?,
                        severity = ?,
                        escalation_enabled = ?,
                        escalation_time_minutes = ?,
                        escalation_severity = ?,
                        rate_limit_minutes = ?,
                        auto_acknowledge_minutes = ?,
                        updated_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime'),
                        updated_by = ?
                    WHERE sensor_type = ? AND (sensor_id = ? OR (sensor_id IS NULL AND ? IS NULL))
                """, (
                    config['mode'],
                    config['min_value'],
                    config['max_value'],
                    config['enabled'],
                    config['severity'],
                    config.get('escalation_enabled', False),
                    config.get('escalation_time_minutes', 30),
                    config.get('escalation_severity', 'Critical'),
                    config.get('rate_limit_minutes', 5),
                    config.get('auto_acknowledge_minutes', 0),
                    user_id,
                    sensor_type,
                    config_sensor_id,
                    config_sensor_id
                ))
            else:
                # Insert new settings
                await self.db.execute("""
                    INSERT INTO alert_settings (
                        sensor_type, sensor_id, mode, min_value, max_value,
                        enabled, severity, escalation_enabled,
                        escalation_time_minutes, escalation_severity,
                        rate_limit_minutes, auto_acknowledge_minutes, created_by
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    sensor_type,
                    config_sensor_id,
                    config['mode'],
                    config['min_value'],
                    config['max_value'],
                    config['enabled'],
                    config['severity'],
                    config.get('escalation_enabled', False),
                    config.get('escalation_time_minutes', 30),
                    config.get('escalation_severity', 'Critical'),
                    config.get('rate_limit_minutes', 5),
                    config.get('auto_acknowledge_minutes', 0),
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
        settings = await self.get_sensor_alert_settings(sensor_type, sensor_id)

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

    async def auto_resolve_alerts(
            self,
            sensor_type: str,
            current_value: float,
            sensor_id: Optional[str] = None
    ) -> List[int]:
        """
        Auto-resolve active alerts when sensor values return to normal range
        
        Returns:
            List of resolved alert IDs
        """
        settings = await self.get_sensor_alert_settings(sensor_type)
        
        if not settings or not settings['enabled']:
            return []
        
        mode = settings['mode']
        min_val = settings['min_value']
        max_val = settings['max_value']
        
        # Check if current value is within normal range
        is_normal = True
        if mode == 'Min Only':
            is_normal = current_value >= min_val
        elif mode == 'Max Only':
            is_normal = current_value <= max_val
        elif mode == 'Both':
            is_normal = min_val <= current_value <= max_val
        
        if not is_normal:
            return []  # Value still out of range, don't resolve
        
        # Find active alerts for this sensor that should be auto-resolved
        if sensor_id:
            cursor = await self.db.execute("""
                SELECT id FROM alerts
                WHERE sensor_type = ?
                AND is_active = ?
                AND sensor_id = ?
                AND alert_type IN ('above_maximum', 'below_minimum')
            """, (sensor_type, True, sensor_id))
        else:
            cursor = await self.db.execute("""
                SELECT id FROM alerts
                WHERE sensor_type = ?
                AND is_active = ?
                AND alert_type IN ('above_maximum', 'below_minimum')
            """, (sensor_type, True))
        
        alert_ids = [row[0] for row in await cursor.fetchall()]
        
        # Auto-resolve these alerts
        resolved_ids = []
        for alert_id in alert_ids:
            await self.db.execute("""
                UPDATE alerts
                SET is_active = ?,
                    resolved_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime'),
                    acknowledged = ?
                WHERE id = ?
            """, (False, True, alert_id))
            resolved_ids.append(alert_id)
        
        if resolved_ids:
            await self.db.commit()
            logger.info(f"Auto-resolved {len(resolved_ids)} alerts for {sensor_type} (sensor_id={sensor_id})")
        
        return resolved_ids

    async def get_alert_summary(self) -> Dict[str, Any]:
        """
        Get alert summary for dashboard widget
        
        Returns:
            Dictionary with alert counts and statistics
        """
        # Total active alerts
        cursor = await self.db.execute(
            "SELECT COUNT(*) FROM alerts WHERE is_active = ?",
            (True,)
        )
        total_active = (await cursor.fetchone())[0]
        
        # Critical alerts
        cursor = await self.db.execute(
            "SELECT COUNT(*) FROM alerts WHERE is_active = ? AND severity = ?",
            (True, 'critical')
        )
        critical_count = (await cursor.fetchone())[0]
        
        # Warning alerts
        cursor = await self.db.execute(
            "SELECT COUNT(*) FROM alerts WHERE is_active = ? AND severity = ?",
            (True, 'warning')
        )
        warning_count = (await cursor.fetchone())[0]
        
        # Info alerts
        cursor = await self.db.execute(
            "SELECT COUNT(*) FROM alerts WHERE is_active = ? AND severity = ?",
            (True, 'info')
        )
        info_count = (await cursor.fetchone())[0]
        
        # Unacknowledged alerts
        cursor = await self.db.execute(
            "SELECT COUNT(*) FROM alerts WHERE is_active = ? AND acknowledged = ?",
            (True, False)
        )
        unacknowledged_count = (await cursor.fetchone())[0]
        
        # Alerts by sensor
        cursor = await self.db.execute("""
            SELECT sensor_id, COUNT(*) as count
            FROM alerts
            WHERE is_active = ? AND sensor_id IS NOT NULL
            GROUP BY sensor_id
        """, (True,))
        by_sensor = {row[0]: row[1] for row in await cursor.fetchall()}
        
        # Alerts in last 24 hours
        yesterday = datetime.now() - timedelta(days=1)
        cursor = await self.db.execute(
            "SELECT COUNT(*) FROM alerts WHERE created_at >= ?",
            (yesterday.strftime('%Y-%m-%d %H:%M:%S'),)
        )
        last_24h = (await cursor.fetchone())[0]
        
        return {
            "total_active": total_active,
            "critical": critical_count,
            "warning": warning_count,
            "info": info_count,
            "unacknowledged": unacknowledged_count,
            "by_sensor": by_sensor,
            "last_24_hours": last_24h
        }

    async def get_unacknowledged_alerts(self, limit: int = 50) -> List[Dict[str, Any]]:
        """
        Get all unacknowledged active alerts
        
        Returns:
            List of unacknowledged alert dictionaries
        """
        cursor = await self.db.execute("""
            SELECT * FROM alerts
            WHERE is_active = ? AND acknowledged = ?
            ORDER BY created_at DESC
            LIMIT ?
        """, (True, False, limit))
        
        rows = await cursor.fetchall()
        
        alerts = []
        for row in rows:
            alert = dict(row)
            if alert.get('metadata'):
                try:
                    alert['metadata'] = json.loads(alert['metadata'])
                except:
                    alert['metadata'] = {}
            alerts.append(alert)
        
        return alerts

    async def bulk_acknowledge_alerts(self, alert_ids: List[int], user_id: int) -> int:
        """
        Acknowledge multiple alerts at once
        
        Returns:
            Number of alerts acknowledged
        """
        if not alert_ids:
            return 0
        
        placeholders = ','.join(['?'] * len(alert_ids))
        query = f"""
            UPDATE alerts
            SET acknowledged = ?,
                acknowledged_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime'),
                acknowledged_by = ?
            WHERE id IN ({placeholders})
        """
        
        cursor = await self.db.execute(query, [True, user_id] + alert_ids)
        await self.db.commit()
        
        return cursor.rowcount