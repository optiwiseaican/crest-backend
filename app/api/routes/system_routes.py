"""Backup, restore and system health.

/api/backup needs `backup_restore_data`. Restore, download and delete also need a reason
and a password confirmation in the last few minutes. /api/system/health needs
`view_system_logs`.
"""
import asyncio
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ... import background
from ...config import settings
from ...deps import require_permission, require_recent_reauth
from ...infrastructure.database import db_instance, get_db, resolve_path
from ...infrastructure.json_store import get_store
from ...services import backup_service as backups
from ...services import health_service as health
from ...services.audit_policies import ReasonError, validate_reason
from ...services.audit_service import AuditService
from ...services.backup_service import BackupError

logger = logging.getLogger(__name__)
_LAST_RUN_KEY = "backup_last_scheduled_at"
RETRY_DELAY_SEC = 15 * 60
MAX_RETRIES = 2


class ReasonRequest(BaseModel):
    reason: str = Field(max_length=500)


class ScheduleRequest(BaseModel):
    reason: str = Field(max_length=500)
    settings: dict


def _state_file() -> Path:
    return resolve_path(settings.DATA_STORE_PATH)


async def _last_scheduled(db: aiosqlite.Connection) -> Optional[datetime]:
    row = await (await db.execute(
        "SELECT value FROM system_settings WHERE key = ?", (_LAST_RUN_KEY,))).fetchone()
    try:
        return datetime.fromisoformat(row[0]) if row else None
    except ValueError:
        return None


async def _schedule_view(db: aiosqlite.Connection) -> dict:
    schedule = await backups.load_schedule(db)
    last = await _last_scheduled(db)
    due = backups.next_run(schedule, last)
    return {**schedule, "effective_directory": str(await backups.backup_directory(db)),
            "last_scheduled_run": last.isoformat(sep=" ", timespec="seconds") if last else None,
            "next_run": due.isoformat(sep=" ", timespec="seconds") if due else None,
            "frequencies": list(backups.FREQUENCIES)}


async def scheduled_backups_forever(interval_sec: int = 60) -> None:
    """Run the scheduled backup when it falls due; retry a failed run twice."""
    failures = 0
    retry_at: Optional[datetime] = None
    while True:
        await asyncio.sleep(interval_sec)
        try:
            db = await db_instance.get_connection()
            try:
                schedule = await backups.load_schedule(db)
                due = backups.next_run(schedule, await _last_scheduled(db))
                now = datetime.now()
                if due is None or now < due or (retry_at and now < retry_at):
                    continue
                if backups.backup_active() or backups.restore_active():
                    continue                                   # deferred to the next pass
                try:
                    await backups.create_backup(db, backup_type=backups.SCHEDULED, user=None,
                                                state_file=_state_file())
                    failures, retry_at, finished = 0, None, True
                except BackupError as exc:
                    failures += 1
                    finished = failures > MAX_RETRIES
                    retry_at = None if finished else datetime.fromtimestamp(now.timestamp() + RETRY_DELAY_SEC)
                    await AuditService.log_action(
                        db=db, module="BACKUP_RESTORE", action="scheduled_backup_retry_or_failure",
                        entity_type="backup", new_value=f"attempt={failures}; max_retries={MAX_RETRIES}",
                        error_message=exc.message, status="failed", best_effort=True)
                    if finished:
                        failures = 0
                if finished:
                    await db.execute(
                        "INSERT INTO system_settings (key, value, updated_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                        (_LAST_RUN_KEY, now.isoformat(sep=" ", timespec="seconds"),
                         now.isoformat(sep=" ", timespec="seconds")))
                    await db.commit()
            finally:
                await db_instance.return_connection(db)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Scheduled backup pass failed")


def get_router() -> APIRouter:
    router = APIRouter(tags=["system"])
    can_backup = require_permission("backup_restore_data")
    can_view_health = require_permission("view_system_logs")
    confirmed = require_recent_reauth()

    def _reason(text: Optional[str]) -> str:
        try:
            return validate_reason(text)
        except ReasonError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    def _refuse(exc: BackupError) -> HTTPException:
        return HTTPException(status_code=exc.status_code, detail=exc.message)

    @router.get("/api/backup")
    async def list_backups(db: aiosqlite.Connection = Depends(get_db),
                           current_user: dict = Depends(can_backup)):
        return {"backups": await backups.list_backups(db), "schedule": await _schedule_view(db),
                "backup_in_progress": backups.backup_active(),
                "restore_in_progress": backups.restore_active(), "encrypted": False}

    @router.post("/api/backup")
    async def create_backup(db: aiosqlite.Connection = Depends(get_db),
                            current_user: dict = Depends(can_backup)):
        """Create and verify a full backup now."""
        try:
            item = await backups.create_backup(db, backup_type=backups.MANUAL, user=current_user,
                                               state_file=_state_file())
        except BackupError as exc:
            raise _refuse(exc)
        return {"message": "Backup created and verified", "backup": item}

    @router.put("/api/backup/schedule")
    async def update_schedule(payload: ScheduleRequest, db: aiosqlite.Connection = Depends(get_db),
                              current_user: dict = Depends(can_backup)):
        """Change the backup schedule, the number of backups kept or the folder. Needs a reason."""
        reason = _reason(payload.reason)
        try:
            changed = await backups.update_schedule(db, payload.settings, current_user["id"])
        except BackupError as exc:
            await db.rollback()
            raise _refuse(exc)
        if changed:
            await AuditService.log_action(
                db=db, user_id=current_user["id"], module="BACKUP_RESTORE",
                action="backup_schedule_updated", entity_type="settings", entity_id="backup_schedule",
                old_value="; ".join(f"{k}={old}" for k, (old, _) in changed.items()),
                new_value="; ".join(f"{k}={new}" for k, (_, new) in changed.items()),
                changes=changed, reason=reason, require_reason=True, status="success")
        return {"message": "Backup schedule updated" if changed else "No changes made",
                "schedule": await _schedule_view(db)}

    @router.get("/api/backup/{backup_id}/verify")
    async def verify_backup(backup_id: str, db: aiosqlite.Connection = Depends(get_db),
                            current_user: dict = Depends(can_backup)):
        """Check a backup package against its checksums."""
        try:
            verdict = await backups.verify_backup(db, backup_id)
        except BackupError as exc:
            raise _refuse(exc)
        await AuditService.log_action(
            db=db, user_id=current_user["id"], module="BACKUP_RESTORE",
            action="backup_verified" if verdict["valid"] else "backup_verification_failed",
            entity_type="backup", entity_id=backup_id,
            error_message=None if verdict["valid"] else " ".join(verdict["problems"][:5]),
            status="success" if verdict["valid"] else "failed", best_effort=True)
        return verdict

    @router.get("/api/backup/{backup_id}/download")
    async def download_backup(backup_id: str, reason: str = Query(..., max_length=500),
                              db: aiosqlite.Connection = Depends(get_db),
                              current_user: dict = Depends(can_backup), _c: dict = Depends(confirmed)):
        reason = _reason(reason)
        try:
            path = await backups.package_path(db, backup_id)
        except BackupError as exc:
            raise _refuse(exc)
        await AuditService.log_action(
            db=db, user_id=current_user["id"], module="BACKUP_RESTORE", action="backup_downloaded",
            entity_type="backup", entity_id=backup_id, new_value=f"file={path.name}; encrypted=False",
            reason=reason, status="success")
        return FileResponse(path, media_type="application/zip", filename=path.name)

    @router.post("/api/backup/{backup_id}/delete")
    async def delete_backup(backup_id: str, payload: ReasonRequest,
                            db: aiosqlite.Connection = Depends(get_db),
                            current_user: dict = Depends(can_backup), _c: dict = Depends(confirmed)):
        """Permanently delete a backup package. Needs a reason and password confirmation."""
        reason = _reason(payload.reason)
        try:
            item = await backups.delete_backup(db, backup_id)
        except BackupError as exc:
            raise _refuse(exc)
        await AuditService.log_action(
            db=db, user_id=current_user["id"], module="BACKUP_RESTORE", action="backup_deleted",
            entity_type="backup", entity_id=backup_id,
            old_value=f"file={item['file_name']}; size={item['size_bytes']}; type={item['backup_type']}",
            new_value="deleted=True", reason=reason, require_reason=True, status="success")
        return {"message": "Backup deleted"}

    @router.post("/api/backup/{backup_id}/restore")
    async def restore_backup(backup_id: str, payload: ReasonRequest,
                             db: aiosqlite.Connection = Depends(get_db),
                             current_user: dict = Depends(can_backup), _c: dict = Depends(confirmed)):
        """Replace all current data with a backup. A safety backup of the current data is
        made first, and put back if the restore fails. Everyone is signed out afterwards."""
        reason = _reason(payload.reason)
        if get_store().get("calibration_active"):
            raise HTTPException(status_code=409, detail="Finish or cancel the calibration in progress first.")
        try:
            result = await backups.restore_backup(db, backup_id, reason=reason, user=current_user,
                                                  state_file=_state_file())
        except BackupError as exc:
            raise _refuse(exc)
        background.invalidate_caches()
        return result

    @router.get("/api/system/health")
    async def system_health(refresh: bool = Query(True, description="Run the checks now"),
                            db: aiosqlite.Connection = Depends(get_db),
                            current_user: dict = Depends(can_view_health)):
        """The status of each part of the system. `refresh=false` returns the last report."""
        if not refresh and health.last_report():
            return health.last_report()
        return await health.run_checks(db, get_store(), trigger="manual", user_id=current_user["id"])

    return router
