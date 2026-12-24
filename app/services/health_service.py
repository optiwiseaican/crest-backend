"""System health: one status per component, an overall status, and an audit record
whenever a component's status changes (so repeated checks do not repeat alerts)."""
import asyncio
import json
import os
import shutil
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import aiosqlite

from . import backup_service, calibration_compliance
from .audit_policies import TrustedClock
from .audit_service import AuditService
from .auth_service import local_now_str

HEALTHY, WARNING, CRITICAL, OFFLINE = "Healthy", "Warning", "Critical", "Offline"
_RANK = {HEALTHY: 0, WARNING: 1, CRITICAL: 2, OFFLINE: 3}     # Offline outranks Critical

STORAGE_WARNING = (10.0, 1024 ** 3)             # percent free, bytes free
STORAGE_CRITICAL = (5.0, 500 * 1024 ** 2)
_LEVELS_KEY = "health_last_levels"
_clock = TrustedClock()
_last_report: Dict[str, Any] = {}


def _component(key: str, name: str, status: str, message: str, **details) -> Dict[str, Any]:
    return {"key": key, "name": name, "status": status, "message": message, "details": details}


def storage_status(total: int, free: int) -> str:
    percent = free / total * 100 if total else 0.0
    if percent <= STORAGE_CRITICAL[0] or free <= STORAGE_CRITICAL[1]:
        return CRITICAL
    if percent <= STORAGE_WARNING[0] or free <= STORAGE_WARNING[1]:
        return WARNING
    return HEALTHY


def overall_status(components: List[Dict[str, Any]]) -> str:
    return max((c["status"] for c in components), key=_RANK.__getitem__, default=HEALTHY)


def _mb(value: int) -> str:
    return f"{value / 1024 ** 3:.1f} GB" if value >= 1024 ** 3 else f"{value / 1024 ** 2:.0f} MB"


async def _database(db: aiosqlite.Connection) -> Dict[str, Any]:
    try:
        await (await db.execute("SELECT 1")).fetchone()
        quick = (await (await db.execute("PRAGMA quick_check")).fetchone())[0]
        schema = (await (await db.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations")).fetchone())[0]
        size = (await backup_service.database_path(db)).stat().st_size
    except Exception as exc:
        return _component("database", "Database", CRITICAL, f"The database is not responding: {exc}")
    if quick != "ok":
        return _component("database", "Database", CRITICAL, f"Integrity check failed: {quick}")
    return _component("database", "Database", HEALTHY, "Responding and consistent.",
                      sqlite_version=sqlite3.sqlite_version, schema_version=schema, size=_mb(size))


async def _storage(db: aiosqlite.Connection) -> Dict[str, Any]:
    usage = shutil.disk_usage((await backup_service.database_path(db)).parent)
    status = storage_status(usage.total, usage.free)
    percent = usage.free / usage.total * 100 if usage.total else 0.0
    message = {HEALTHY: "Enough free space.", WARNING: "Free space is running low.",
               CRITICAL: "Free space is critically low. Records may fail to save."}[status]
    return _component("storage", "Storage", status, message, total=_mb(usage.total),
                      free=_mb(usage.free), percent_free=round(percent, 1))


async def _audit_trail(db: aiosqlite.Connection) -> Dict[str, Any]:
    check = await AuditService.verify_integrity(db)
    if not check.valid:
        return _component("audit_trail", "Audit trail", CRITICAL,
                          f"Integrity failure at record {check.failed_record_id}: {check.reason}",
                          verified_records=check.verified_records)
    return _component("audit_trail", "Audit trail", HEALTHY,
                      f"{check.verified_records} records verified.", verified_records=check.verified_records)


async def _backup(db: aiosqlite.Connection) -> List[Dict[str, Any]]:
    schedule = await backup_service.load_schedule(db)
    folder = await backup_service.backup_directory(db)
    if not folder.exists():
        device = _component("backup_storage", "Backup storage", WARNING,
                            "The backup folder does not exist yet. It is created by the first backup.",
                            path=str(folder))
    elif not os.access(folder, os.R_OK | os.W_OK):
        device = _component("backup_storage", "Backup storage", CRITICAL,
                            "The backup folder cannot be read or written.", path=str(folder))
    else:
        device = _component("backup_storage", "Backup storage", HEALTHY, "Available.", path=str(folder),
                            free=_mb(shutil.disk_usage(folder).free))

    row = await (await db.execute(
        "SELECT action, timestamp, error_message FROM audit_logs WHERE action IN "
        "('backup_completed', 'backup_failed') ORDER BY id DESC LIMIT 1")).fetchone()
    last_ok = await (await db.execute(
        "SELECT timestamp FROM audit_logs WHERE action = 'backup_completed' ORDER BY id DESC LIMIT 1")).fetchone()
    details = {"scheduled": schedule["enabled"], "frequency": schedule["frequency"],
               "start_time": schedule["start_time"], "keep_count": schedule["keep_count"],
               "last_successful_backup": last_ok[0] if last_ok else None}
    if row and row["action"] == "backup_failed":
        backup = _component("backup", "Backup", CRITICAL,
                            f"The last backup failed: {row['error_message'] or 'unknown error'}", **details)
    elif not last_ok:
        backup = _component("backup", "Backup", WARNING, "No backup has been made yet.", **details)
    else:
        limit = {"DAILY": 2, "WEEKLY": 9, "MONTHLY": 35}[schedule["frequency"]]
        try:
            age = datetime.now() - datetime.fromisoformat(str(last_ok[0]))
        except ValueError:
            age = timedelta(0)
        if age > timedelta(days=limit):
            backup = _component("backup", "Backup", WARNING,
                                f"The last successful backup is {age.days} days old.", **details)
        elif not schedule["enabled"]:
            backup = _component("backup", "Backup", WARNING,
                                "Scheduled backups are switched off.", **details)
        else:
            backup = _component("backup", "Backup", HEALTHY, "Backups are up to date.", **details)
    return [backup, device]


async def _sensors(db: aiosqlite.Connection, store: Any) -> Dict[str, Any]:
    readings = await store.get_all_sensors() if store is not None else {}
    cursor = await db.execute("SELECT sensor_id FROM sensors WHERE is_active = 1 ORDER BY sensor_id")
    sensor_ids = [row[0] for row in await cursor.fetchall()]
    if not sensor_ids:
        return _component("sensors", "Sensors", WARNING, "No sensors are configured.")
    online = [sid for sid in sensor_ids
              if (readings.get(sid) or {}).get("status") not in (None, "OFFLINE")]
    fitness = await calibration_compliance.sensor_statuses(db, sensor_ids)
    unfit = [sid for sid in online if not fitness[sid]["usable"]]
    details = {"configured": len(sensor_ids), "online": len(online), "offline": len(sensor_ids) - len(online),
               "not_fit_for_use": unfit}
    if not online:
        return _component("sensors", "Sensors", OFFLINE, "No sensor is responding.", **details)
    if len(online) < len(sensor_ids) or unfit:
        parts = []
        if len(online) < len(sensor_ids):
            parts.append(f"{len(sensor_ids) - len(online)} of {len(sensor_ids)} sensors offline")
        if unfit:
            parts.append(f"{', '.join(unfit)} not fit for measurement (probe or calibration)")
        return _component("sensors", "Sensors", WARNING, "; ".join(parts) + ".", **details)
    return _component("sensors", "Sensors", HEALTHY, "All sensors online and fit for use.", **details)


def _time() -> Dict[str, Any]:
    reading = _clock.now()
    status = {"OK": HEALTHY, "WARNING": WARNING}.get(reading.integrity, CRITICAL)
    message = {HEALTHY: "The system clock is steady.",
               WARNING: "The system clock has drifted from elapsed time.",
               CRITICAL: "The system clock was changed while the system was running."}[status]
    return _component("time", "System time", status, message, drift_seconds=round(reading.drift_seconds, 1),
                      local_time=datetime.now().isoformat(sep=" ", timespec="seconds"))


async def run_checks(db: aiosqlite.Connection, store: Any = None, *, trigger: str = "manual",
                     user_id: Optional[int] = None) -> Dict[str, Any]:
    """Check every component, audit status changes, and return the report."""
    from ..app import API_VERSION

    components = [_component("application", "Application", HEALTHY, "Running.", version=API_VERSION,
                             restore_in_progress=backup_service.restore_active())]
    for check in (_database(db), _storage(db), _audit_trail(db)):
        components.append(await _safely(check))
    components += await _safely(_backup(db), many=True)
    components.append(await _safely(_sensors(db, store)))
    components.append(_time())

    await _record_changes(db, components, user_id)
    overall = overall_status(components)
    report = {
        "overall": overall,
        "affected": [c["name"] for c in components if c["status"] != HEALTHY],
        "issue_count": sum(1 for c in components if c["status"] != HEALTHY),
        "components": components,
        "checked_at": local_now_str(),
        "trigger": trigger,
    }
    _last_report.clear()
    _last_report.update(report)
    return report


async def _safely(check, many: bool = False):
    try:
        return await check
    except Exception as exc:                       # a broken check is itself a finding
        failed = _component("check_error", "Health check", CRITICAL, f"A health check failed to run: {exc}")
        return [failed] if many else failed


def last_report() -> Dict[str, Any]:
    return dict(_last_report)


async def _record_changes(db: aiosqlite.Connection, components: List[Dict[str, Any]],
                          user_id: Optional[int]) -> None:
    try:
        row = await (await db.execute(
            "SELECT value FROM system_settings WHERE key = ?", (_LEVELS_KEY,))).fetchone()
        previous = json.loads(row[0]) if row else {}
    except Exception:
        previous = {}
    current = {c["key"]: c["status"] for c in components}
    changed = False
    for component in components:
        before, now = previous.get(component["key"], HEALTHY), component["status"]
        if before == now:
            continue
        changed = True
        await AuditService.log_action(
            db=db, user_id=None, module="SYSTEM_HEALTH",
            action=f"system_health_{component['key']}_{'normal' if now == HEALTHY else now.lower()}",
            entity_type="system", entity_id=f"SYSTEM_{component['key'].upper()}",
            old_value=f"status={before}", new_value=f"status={now}",
            error_message=None if now == HEALTHY else component["message"],
            status="success" if now == HEALTHY else "warning", best_effort=True)
    if changed or not previous:
        try:
            await db.execute(
                "INSERT INTO system_settings (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (_LEVELS_KEY, json.dumps(current), local_now_str(), user_id))
            await db.commit()
        except Exception:
            await db.rollback()


async def monitor_forever(get_connection, return_connection, store: Any, interval_sec: int = 300) -> None:
    """Check periodically so problems are recorded even when nobody is looking."""
    while True:
        await asyncio.sleep(interval_sec)
        try:
            db = await get_connection()
            try:
                await run_checks(db, store, trigger="periodic")
            finally:
                await return_connection(db)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
