"""Alert management: thresholds per sensor (falling back to a global row), alert
creation with de-duplication, auto-resolution, and summaries.

The sensor loop calls `check_thresholds` / `auto_resolve_alerts` several times a
second, so threshold settings and the set of currently active alerts are cached
in memory and only re-read when something changes (or every few seconds).
All timestamps are local time, matching the table defaults.
"""
import json
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

import aiosqlite

from ..config import settings as app_settings

logger = logging.getLogger(__name__)

ALLOWED_MODES = ("Min Only", "Max Only", "Both")
ALLOWED_SEVERITIES = ("Info", "Warning", "Critical")
SENSOR_TYPES = ("ph", "temperature")
# Physically meaningful limits for threshold values.
VALUE_LIMITS = {"ph": (0.0, 14.0), "temperature": (-20.0, 150.0)}
MAX_LIST_LIMIT = 500

_BOOL_FIELDS = ("is_active", "acknowledged", "enabled")
_LOCAL_NOW_SQL = "STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')"
_CACHE_TTL_SECONDS = 5.0

# sensor_type -> {sensor_id or None -> settings row}
_settings_cache: Optional[Dict[str, Dict[Optional[str], Dict[str, Any]]]] = None
_settings_loaded_at = 0.0
# (sensor_type, sensor_id, alert_type) of alerts that are currently active
_active_cache: Optional[Set[Tuple[str, Optional[str], str]]] = None
_active_loaded_at = 0.0


def invalidate_alert_caches() -> None:
    global _settings_cache, _active_cache
    _settings_cache = None
    _active_cache = None


def normalise_sensor_id(sensor_id: Optional[str]) -> Optional[str]:
    """'PH-1' -> 'PH-001'. Returns the id unchanged when it is already canonical."""
    if not sensor_id:
        return None
    match = re.fullmatch(r"([A-Za-z]+)-(\d+)", sensor_id.strip())
    if not match:
        return sensor_id.strip()
    return f"{match.group(1).upper()}-{int(match.group(2)):03d}"


def _clean_row(row) -> Dict[str, Any]:
    """Row -> dict with real booleans and parsed metadata."""
    data = dict(row)
    for key in _BOOL_FIELDS:
        if key in data and data[key] is not None:
            data[key] = bool(data[key])
    if "metadata" in data:
        raw = data["metadata"]
        if raw:
            try:
                data["metadata"] = json.loads(raw)
            except (TypeError, ValueError):
                data["metadata"] = {}
        else:
            data["metadata"] = {}
    return data


def _out_of_range(mode: str, min_val: float, max_val: float, value: float) -> Optional[Tuple[str, float]]:
    """(alert_type, threshold) when `value` violates the setting, else None."""
    if mode in ("Min Only", "Both") and value < min_val:
        return "below_minimum", min_val
    if mode in ("Max Only", "Both") and value > max_val:
        return "above_maximum", max_val
    return None


class AlertService:
    def __init__(self, db: aiosqlite.Connection):
        self.db = db

    # -- alerts ------------------------------------------------------------

    async def create_alert(self, sensor_type: str, alert_type: str, severity: str, title: str,
                           message: str, current_value: float,
                           threshold_value: Optional[float] = None,
                           metadata: Optional[dict] = None,
                           sensor_id: Optional[str] = None) -> int:
        cursor = await self.db.execute("""
            INSERT INTO alerts (sensor_type, alert_type, severity, title, message,
                                current_value, threshold_value, metadata, sensor_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (sensor_type, alert_type, severity, title, message, current_value, threshold_value,
              json.dumps(metadata) if metadata else None, sensor_id))
        await self.db.commit()
        if _active_cache is not None:
            _active_cache.add((sensor_type, sensor_id, alert_type))
        return cursor.lastrowid

    async def get_alerts(self, active_only: Optional[bool] = None, severity: Optional[str] = None,
                         sensor_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        query = "SELECT * FROM alerts WHERE 1=1"
        params: list = []
        if active_only:
            query += " AND is_active = 1"
        if severity:
            query += " AND severity = ?"
            params.append(severity.lower())
        if sensor_id:
            query += " AND sensor_id = ?"
            params.append(sensor_id)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(int(limit), MAX_LIST_LIMIT)))
        cursor = await self.db.execute(query, params)
        return [_clean_row(row) for row in await cursor.fetchall()]

    async def get_active_alert_count(self, sensor_id: Optional[str] = None) -> int:
        if sensor_id:
            cursor = await self.db.execute(
                "SELECT COUNT(*) FROM alerts WHERE is_active = 1 AND sensor_id = ?", (sensor_id,))
        else:
            cursor = await self.db.execute("SELECT COUNT(*) FROM alerts WHERE is_active = 1")
        row = await cursor.fetchone()
        return row[0] if row else 0

    async def get_alert_by_id(self, alert_id: int) -> Optional[Dict[str, Any]]:
        cursor = await self.db.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,))
        row = await cursor.fetchone()
        return _clean_row(row) if row else None

    async def dismiss_alert(self, alert_id: int, user_id: int) -> bool:
        cursor = await self.db.execute(f"""
            UPDATE alerts
            SET is_active = 0, resolved_at = {_LOCAL_NOW_SQL}, resolved_by = ?, acknowledged = 1
            WHERE id = ?
        """, (user_id, alert_id))
        await self.db.commit()
        invalidate_alert_caches()
        return cursor.rowcount > 0

    async def acknowledge_alert(self, alert_id: int, user_id: int) -> bool:
        cursor = await self.db.execute(f"""
            UPDATE alerts
            SET acknowledged = 1, acknowledged_at = {_LOCAL_NOW_SQL}, acknowledged_by = ?
            WHERE id = ?
        """, (user_id, alert_id))
        await self.db.commit()
        return cursor.rowcount > 0

    async def bulk_acknowledge_alerts(self, alert_ids: List[int], user_id: int) -> int:
        if not alert_ids:
            return 0
        placeholders = ",".join("?" * len(alert_ids))
        cursor = await self.db.execute(f"""
            UPDATE alerts
            SET acknowledged = 1, acknowledged_at = {_LOCAL_NOW_SQL}, acknowledged_by = ?
            WHERE id IN ({placeholders})
        """, [user_id, *alert_ids])
        await self.db.commit()
        return cursor.rowcount

    async def delete_alert(self, alert_id: int) -> bool:
        cursor = await self.db.execute("DELETE FROM alerts WHERE id = ?", (alert_id,))
        await self.db.commit()
        invalidate_alert_caches()
        return cursor.rowcount > 0

    async def get_unacknowledged_alerts(self, limit: int = 50) -> List[Dict[str, Any]]:
        cursor = await self.db.execute("""
            SELECT * FROM alerts WHERE is_active = 1 AND acknowledged = 0
            ORDER BY created_at DESC LIMIT ?
        """, (max(1, min(int(limit), MAX_LIST_LIMIT)),))
        return [_clean_row(row) for row in await cursor.fetchall()]

    async def get_alert_history(self, days: int = 7, sensor_id: Optional[str] = None,
                                limit: int = MAX_LIST_LIMIT) -> List[Dict[str, Any]]:
        start = (datetime.now() - timedelta(days=max(1, min(int(days), 365)))).strftime("%Y-%m-%d %H:%M:%S")
        query = "SELECT * FROM alerts WHERE created_at >= ?"
        params: list = [start]
        if sensor_id:
            query += " AND sensor_id = ?"
            params.append(sensor_id)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(int(limit), 5000)))
        cursor = await self.db.execute(query, params)
        return [_clean_row(row) for row in await cursor.fetchall()]

    async def _counts(self, sensor_id: Optional[str]) -> Dict[str, Any]:
        where, params = ("WHERE sensor_id = ?", [sensor_id]) if sensor_id else ("", [])
        active_where = (where + " AND " if where else "WHERE ") + "is_active = 1"

        async def scalar(sql: str, args: list) -> int:
            cursor = await self.db.execute(sql, args)
            return (await cursor.fetchone())[0]

        async def grouped(column: str) -> Dict[str, int]:
            cursor = await self.db.execute(
                f"SELECT {column}, COUNT(*) FROM alerts {active_where} GROUP BY {column}", params)
            return {row[0]: row[1] for row in await cursor.fetchall()}

        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        day_where = (where + " AND " if where else "WHERE ") + "created_at >= ?"
        return {
            "total": await scalar(f"SELECT COUNT(*) FROM alerts {where}", params),
            "active": await scalar(f"SELECT COUNT(*) FROM alerts {active_where}", params),
            "unacknowledged": await scalar(
                f"SELECT COUNT(*) FROM alerts {active_where} AND acknowledged = 0", params),
            "by_severity": await grouped("severity"),
            "by_sensor_type": await grouped("sensor_type"),
            "last_24h": await scalar(f"SELECT COUNT(*) FROM alerts {day_where}", params + [yesterday]),
        }

    async def get_alert_statistics(self, sensor_id: Optional[str] = None) -> Dict[str, Any]:
        counts = await self._counts(sensor_id)
        result = {
            "total_alerts": counts["total"],
            "active_alerts": counts["active"],
            "resolved_alerts": counts["total"] - counts["active"],
            "by_severity": counts["by_severity"],
            "by_sensor": counts["by_sensor_type"],
            "last_24_hours": counts["last_24h"],
        }
        if sensor_id:
            result["sensor_id"] = sensor_id
        return result

    async def get_alert_summary(self) -> Dict[str, Any]:
        counts = await self._counts(None)
        cursor = await self.db.execute("""
            SELECT sensor_id, COUNT(*) FROM alerts
            WHERE is_active = 1 AND sensor_id IS NOT NULL GROUP BY sensor_id
        """)
        by_sensor = {row[0]: row[1] for row in await cursor.fetchall()}
        severities = counts["by_severity"]
        return {
            "total_active": counts["active"],
            "critical": severities.get("critical", 0),
            "warning": severities.get("warning", 0),
            "info": severities.get("info", 0),
            "unacknowledged": counts["unacknowledged"],
            "by_sensor": by_sensor,
            "last_24_hours": counts["last_24h"],
        }

    # -- threshold settings ------------------------------------------------

    async def _load_settings(self, force: bool = False) -> Dict[str, Dict[Optional[str], Dict[str, Any]]]:
        global _settings_cache, _settings_loaded_at
        now = time.monotonic()
        if force or _settings_cache is None or now - _settings_loaded_at > _CACHE_TTL_SECONDS:
            cursor = await self.db.execute("SELECT * FROM alert_settings ORDER BY id")
            cache: Dict[str, Dict[Optional[str], Dict[str, Any]]] = {}
            for row in await cursor.fetchall():
                data = _clean_row(row)
                cache.setdefault(data["sensor_type"], {})[data.get("sensor_id")] = data
            _settings_cache = cache
            _settings_loaded_at = now
        return _settings_cache

    async def get_alert_settings(self) -> Dict[str, Any]:
        """{sensor_type: global settings + {"sensors": {sensor_id: per-sensor settings}}}."""
        cache = await self._load_settings(force=True)
        result: Dict[str, Any] = {}
        for sensor_type, rows in cache.items():
            entry = dict(rows.get(None) or {})
            entry.pop("sensor_type", None)
            entry["sensors"] = {sid: dict(row) for sid, row in rows.items() if sid is not None}
            result[sensor_type] = entry
        return result

    async def get_sensor_alert_settings(self, sensor_type: str,
                                        sensor_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """The row stored for exactly this sensor (or the global row when sensor_id is None)."""
        cache = await self._load_settings(force=True)
        row = cache.get(sensor_type, {}).get(normalise_sensor_id(sensor_id))
        return dict(row) if row else None

    async def resolve_settings(self, sensor_type: str, sensor_id: Optional[str] = None,
                               fresh: bool = False) -> Optional[Dict[str, Any]]:
        """Settings that apply to a sensor: its own row, else the global row for the type."""
        cache = await self._load_settings(force=fresh)
        rows = cache.get(sensor_type, {})
        sensor_id = normalise_sensor_id(sensor_id)
        if sensor_id and sensor_id in rows:
            return {**rows[sensor_id], "inherited": False}
        if None in rows:
            return {**rows[None], "inherited": sensor_id is not None}
        return None

    async def save_alert_settings(self, settings: Dict[str, Dict[str, Any]], user_id: int,
                                  sensor_id: Optional[str] = None) -> None:
        """Insert or update threshold rows. `settings` must already be validated
        (see `validate_setting`); raises ValueError otherwise."""
        for sensor_type, config in settings.items():
            target_sensor = normalise_sensor_id(config.get("sensor_id", sensor_id))
            clean = validate_setting(sensor_type, config, target_sensor)
            cursor = await self.db.execute(
                "SELECT id FROM alert_settings WHERE sensor_type = ? AND sensor_id IS ?",
                (sensor_type, target_sensor))
            existing = await cursor.fetchone()
            if existing:
                await self.db.execute(f"""
                    UPDATE alert_settings
                    SET mode = ?, min_value = ?, max_value = ?, enabled = ?, severity = ?,
                        updated_at = {_LOCAL_NOW_SQL}, updated_by = ?
                    WHERE id = ?
                """, (clean["mode"], clean["min_value"], clean["max_value"], clean["enabled"],
                      clean["severity"], user_id, existing[0]))
            else:
                await self.db.execute("""
                    INSERT INTO alert_settings (sensor_type, sensor_id, mode, min_value, max_value,
                                                enabled, severity, created_by, updated_by)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (sensor_type, target_sensor, clean["mode"], clean["min_value"], clean["max_value"],
                      clean["enabled"], clean["severity"], user_id, user_id))
        await self.db.commit()
        invalidate_alert_caches()

    # -- sensor-loop checks ------------------------------------------------

    async def _active_keys(self) -> Set[Tuple[str, Optional[str], str]]:
        global _active_cache, _active_loaded_at
        now = time.monotonic()
        if _active_cache is None or now - _active_loaded_at > _CACHE_TTL_SECONDS:
            cursor = await self.db.execute(
                "SELECT DISTINCT sensor_type, sensor_id, alert_type FROM alerts WHERE is_active = 1")
            _active_cache = {(row[0], row[1], row[2]) for row in await cursor.fetchall()}
            _active_loaded_at = now
        return _active_cache

    async def check_thresholds(self, sensor_type: str, current_value: float,
                               temperature: Optional[float],
                               sensor_id: Optional[str] = None) -> Optional[int]:
        """Create an alert when the value violates its threshold and no alert for the same
        condition is already active. Returns the new alert id, or None."""
        config = await self.resolve_settings(sensor_type, sensor_id)
        if not config or not config["enabled"]:
            return None
        violation = _out_of_range(config["mode"], config["min_value"], config["max_value"], current_value)
        if violation is None:
            return None
        alert_type, threshold = violation
        key = (sensor_type, sensor_id, alert_type)
        if key in await self._active_keys():
            return None  # already alerted and not yet resolved

        return await self.create_alert(
            sensor_type=sensor_type,
            alert_type=alert_type,
            severity=str(config["severity"]).lower(),
            title=self._generate_alert_title(sensor_type, alert_type, sensor_id),
            message=self._generate_alert_message(sensor_type, current_value, threshold),
            current_value=current_value,
            threshold_value=threshold,
            sensor_id=sensor_id,
            metadata={"temperature": temperature, "mode": config["mode"]},
        )

    async def auto_resolve_alerts(self, sensor_type: str, current_value: float,
                                  sensor_id: Optional[str] = None) -> List[int]:
        """Resolve this sensor's threshold alerts once the value is back inside the range
        defined by the same settings that raised them. Returns resolved alert ids."""
        active = await self._active_keys()
        if not any(k[0] == sensor_type and k[1] == sensor_id for k in active):
            return []
        config = await self.resolve_settings(sensor_type, sensor_id)
        if not config or not config["enabled"]:
            return []
        if _out_of_range(config["mode"], config["min_value"], config["max_value"], current_value):
            return []

        cursor = await self.db.execute("""
            SELECT id FROM alerts
            WHERE sensor_type = ? AND is_active = 1 AND sensor_id IS ?
              AND alert_type IN ('above_maximum', 'below_minimum')
        """, (sensor_type, sensor_id))
        ids = [row[0] for row in await cursor.fetchall()]
        if ids:
            placeholders = ",".join("?" * len(ids))
            await self.db.execute(f"""
                UPDATE alerts SET is_active = 0, resolved_at = {_LOCAL_NOW_SQL}, acknowledged = 1
                WHERE id IN ({placeholders})
            """, ids)
            await self.db.commit()
            logger.info("Auto-resolved %d alert(s) for %s (sensor_id=%s)", len(ids), sensor_type, sensor_id)
        for key in [k for k in active if k[0] == sensor_type and k[1] == sensor_id]:
            active.discard(key)
        return ids

    @staticmethod
    def _generate_alert_title(sensor_type: str, alert_type: str, sensor_id: Optional[str] = None) -> str:
        name = "Temperature" if sensor_type == "temperature" else sensor_type.upper()
        prefix = f"[{sensor_id}] " if sensor_id else ""
        if alert_type == "above_maximum":
            return f"{prefix}{name} value exceeds maximum threshold"
        if alert_type == "below_minimum":
            return f"{prefix}{name} value below minimum threshold"
        return f"{prefix}{name} threshold alert"

    @staticmethod
    def _generate_alert_message(sensor_type: str, current_value: float,
                                threshold_value: Optional[float]) -> str:
        unit = "pH" if sensor_type == "ph" else "°C"
        if threshold_value is None:
            return f"Current: {current_value:.2f} {unit}"
        return f"Current: {current_value:.2f} {unit}  Threshold: {threshold_value:.2f} {unit}"


def validate_setting(sensor_type: str, config: Dict[str, Any], sensor_id: Optional[str]) -> Dict[str, Any]:
    """Check one threshold setting. Returns the cleaned values or raises ValueError."""
    if sensor_type not in SENSOR_TYPES:
        raise ValueError(f"Unknown sensor type '{sensor_type}' (expected one of {', '.join(SENSOR_TYPES)})")
    if sensor_id is not None:
        if sensor_type != "ph":
            raise ValueError("Per-sensor thresholds are only supported for pH sensors")
        if sensor_id not in app_settings.SENSOR_IDS:
            raise ValueError(f"Unknown sensor '{sensor_id}'")
    missing = [k for k in ("mode", "min_value", "max_value", "enabled", "severity") if k not in config]
    if missing:
        raise ValueError(f"Missing setting(s): {', '.join(missing)}")
    mode = config["mode"]
    if mode not in ALLOWED_MODES:
        raise ValueError(f"Mode must be one of: {', '.join(ALLOWED_MODES)}")
    severity = str(config["severity"]).capitalize()
    if severity not in ALLOWED_SEVERITIES:
        raise ValueError(f"Severity must be one of: {', '.join(ALLOWED_SEVERITIES)}")
    try:
        min_value = float(config["min_value"])
        max_value = float(config["max_value"])
    except (TypeError, ValueError):
        raise ValueError("Minimum and maximum must be numbers")
    low, high = VALUE_LIMITS[sensor_type]
    if not (low <= min_value <= high) or not (low <= max_value <= high):
        raise ValueError(f"Thresholds for {sensor_type} must be between {low:g} and {high:g}")
    if mode == "Both" and min_value >= max_value:
        raise ValueError("Minimum must be lower than maximum")
    return {"mode": mode, "min_value": min_value, "max_value": max_value,
            "enabled": bool(config["enabled"]), "severity": severity}
