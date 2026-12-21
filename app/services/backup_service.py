"""Backup and restore.

A backup is one ZIP (`BR-<time>-<id>.labbackup.zip`) holding a consistent snapshot of the
database, the runtime state file, every managed file and a `manifest.json` that lists each
entry with its SHA-256. The package's own SHA-256 is written next to it (`.sha256`).

A backup only counts once the snapshot passed SQLite's integrity checks and the audit
trail's hash chain verified inside it.

Restore verifies the package, takes a safety backup of the current data, then copies the
snapshot over the live database through SQLite's online backup API (no file swapping, so
open connections stay valid). If the restored data fails verification the safety backup is
put back.

Nothing is encrypted: protect the backup folder with file permissions.
"""
import asyncio
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiosqlite

from .audit_service import AuditService
from .auth_service import local_now_str

logger = logging.getLogger(__name__)

FORMAT_VERSION = "1.0"
SUFFIX = ".labbackup.zip"
MANUAL, SCHEDULED, PRE_RESTORE = "FULL_MANUAL", "FULL_SCHEDULED", "PRE_RESTORE_SAFETY"
SAFETY_FOLDER = "pre_restore_safety"
MIN_FREE_BYTES = 25 * 1024 * 1024
DB_ENTRY = "database/app_database.db"
STATE_ENTRY = "state/data_store.json"
FILES_PREFIX = "managed_files/"

FREQUENCIES = ("DAILY", "WEEKLY", "MONTHLY")
_PREFIX = "backup_"
SCHEDULE_DEFAULTS: Dict[str, Any] = {
    "enabled": False, "frequency": "DAILY", "start_time": "02:00", "keep_count": 7, "directory": "",
}

_busy = {"backup": False, "restore": False}


class BackupError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message, self.status_code = message, status_code


def restore_active() -> bool:
    return _busy["restore"]


def backup_active() -> bool:
    return _busy["backup"]


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
async def database_path(db: aiosqlite.Connection) -> Path:
    row = await (await db.execute("PRAGMA database_list")).fetchone()
    return Path(row[2]).resolve()


def _coerce_setting(key: str, raw: Any) -> Any:
    if key == "enabled":
        if isinstance(raw, bool):
            return raw
        if str(raw).strip().lower() in ("true", "1"):
            return True
        if str(raw).strip().lower() in ("false", "0"):
            return False
        raise BackupError("enabled must be true or false")
    if key == "frequency":
        value = str(raw).strip().upper()
        if value not in FREQUENCIES:
            raise BackupError(f"frequency must be one of: {', '.join(FREQUENCIES)}")
        return value
    if key == "start_time":
        try:
            return datetime.strptime(str(raw).strip(), "%H:%M").strftime("%H:%M")
        except ValueError:
            raise BackupError("start_time must be a 24-hour time like 02:00")
    if key == "keep_count":
        try:
            if isinstance(raw, bool):
                raise ValueError
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            raise BackupError("keep_count must be a whole number")
        if not 1 <= value <= 999:
            raise BackupError("keep_count must be between 1 and 999")
        return value
    if key == "directory":
        return str(raw or "").strip()
    raise BackupError(f"Unknown backup setting: {key}")


async def load_schedule(db: aiosqlite.Connection) -> Dict[str, Any]:
    keys = [_PREFIX + key for key in SCHEDULE_DEFAULTS]
    cursor = await db.execute(
        f"SELECT key, value FROM system_settings WHERE key IN ({', '.join('?' for _ in keys)})", keys)
    values = dict(SCHEDULE_DEFAULTS)
    for row in await cursor.fetchall():
        key = row[0][len(_PREFIX):]
        try:
            values[key] = _coerce_setting(key, row[1])
        except BackupError:
            continue
    return values


async def _put_setting(db: aiosqlite.Connection, key: str, value: Any, updated_by: Optional[int]) -> None:
    stored = ("true" if value else "false") if isinstance(value, bool) else str(value)
    await db.execute(
        "INSERT INTO system_settings (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
        "updated_at = excluded.updated_at, updated_by = excluded.updated_by",
        (_PREFIX + key, stored, local_now_str(), updated_by))


async def update_schedule(db: aiosqlite.Connection, changes: Dict[str, Any],
                          updated_by: Optional[int]) -> Dict[str, Tuple[Any, Any]]:
    """Store schedule settings (no commit). Returns `{key: (old, new)}` for real changes."""
    current = await load_schedule(db)
    proposed = dict(current)
    for key, raw in changes.items():
        proposed[key] = _coerce_setting(key, raw)
    if proposed["directory"] != current["directory"] and proposed["directory"]:
        folder = Path(proposed["directory"]).expanduser()
        if not folder.is_absolute():
            raise BackupError("The backup folder must be an absolute path")
        try:
            folder.mkdir(parents=True, exist_ok=True)
            probe = folder / f".write-test-{uuid.uuid4().hex}"
            probe.write_bytes(b"ok")
            probe.unlink()
        except OSError as exc:
            raise BackupError(f"The backup folder cannot be written to: {exc.strerror or exc}")
    changed = {k: (current[k], v) for k, v in proposed.items() if v != current[k]}
    for key, (_, new) in changed.items():
        await _put_setting(db, key, new, updated_by)
    return changed


async def backup_directory(db: aiosqlite.Connection) -> Path:
    configured = (await load_schedule(db))["directory"]
    return Path(configured).expanduser() if configured else (await database_path(db)).parent / "backups"


def next_run(schedule: Dict[str, Any], last_run: Optional[datetime], now: Optional[datetime] = None
             ) -> Optional[datetime]:
    """When the next scheduled backup is due, or None when scheduling is off."""
    if not schedule["enabled"]:
        return None
    now = now or datetime.now()
    hour, minute = map(int, schedule["start_time"].split(":"))
    if last_run is None:
        # Never run yet: due at today's start time (already due if that has passed).
        return now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    base = last_run.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if schedule["frequency"] == "DAILY":
        step = base + timedelta(days=1)
    elif schedule["frequency"] == "WEEKLY":
        step = base + timedelta(days=7)
    else:
        year, month = (base.year + 1, 1) if base.month == 12 else (base.year, base.month + 1)
        day = min(base.day, 28)
        step = base.replace(year=year, month=month, day=day)
    return step


# ---------------------------------------------------------------------------
# Package helpers (blocking; run in a thread)
# ---------------------------------------------------------------------------
def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sidecar(package: Path) -> Path:
    return package.with_name(package.name + ".sha256")


def _read_manifest(package: Path) -> Optional[Dict[str, Any]]:
    try:
        with zipfile.ZipFile(package) as archive:
            return json.loads(archive.read("manifest.json"))
    except Exception:
        return None


def _describe(package: Path) -> Dict[str, Any]:
    manifest = _read_manifest(package) or {}
    sidecar = _sidecar(package)
    checksum = sidecar.read_text().split()[0] if sidecar.exists() else None
    stat = package.stat()
    return {
        "backup_id": manifest.get("backupId") or package.name[:-len(SUFFIX)],
        "file_name": package.name,
        "backup_type": manifest.get("backupType") or "UNKNOWN",
        "created_at": manifest.get("createdAt") or datetime.fromtimestamp(stat.st_mtime).isoformat(
            sep=" ", timespec="seconds"),
        "created_by": (manifest.get("createdBy") or {}).get("username"),
        "size_bytes": stat.st_size,
        "schema_version": manifest.get("schemaVersion"),
        "application_version": manifest.get("applicationVersion"),
        "file_count": len(manifest.get("files") or []),
        "record_counts": manifest.get("tableRecordCounts") or {},
        "checksum": checksum,
        "readable": bool(manifest),
        "status": manifest.get("operationStatus") or "UNREADABLE",
        "safety_copy": package.parent.name == SAFETY_FOLDER,
    }


def _list(folder: Path) -> List[Dict[str, Any]]:
    packages: List[Path] = []
    for place in (folder, folder / SAFETY_FOLDER):
        if place.is_dir():
            packages += [p for p in place.iterdir() if p.name.endswith(SUFFIX)]
    items = [_describe(p) for p in packages]
    return sorted(items, key=lambda item: (item["created_at"], item["file_name"]), reverse=True)


def _find(folder: Path, backup_id: str) -> Path:
    if not backup_id or "/" in backup_id or "\\" in backup_id or ".." in backup_id:
        raise BackupError("Backup not found", 404)
    for place in (folder, folder / SAFETY_FOLDER):
        candidate = place / f"{backup_id}{SUFFIX}"
        if candidate.is_file():
            return candidate
    raise BackupError("Backup not found", 404)


def _verify(package: Path) -> Dict[str, Any]:
    """Check the package checksum and every entry against the manifest."""
    problems: List[str] = []
    sidecar = _sidecar(package)
    if sidecar.exists():
        if sidecar.read_text().split()[0] != _sha256_file(package):
            problems.append("The package does not match its recorded SHA-256 checksum.")
    else:
        problems.append("The package has no .sha256 checksum file next to it.")
    manifest = _read_manifest(package)
    if not manifest:
        problems.append("The package has no readable manifest.")
        return {"valid": False, "problems": problems, "manifest": None}
    if manifest.get("formatVersion") != FORMAT_VERSION:
        problems.append(f"Unsupported backup format: {manifest.get('formatVersion')}.")
    if manifest.get("operationStatus") != "SUCCESS_VALIDATED":
        problems.append("The backup was not completed and validated when it was made.")
    try:
        with zipfile.ZipFile(package) as archive:
            names = set(archive.namelist())
            listed = {entry["path"] for entry in manifest.get("files", [])}
            if DB_ENTRY not in listed:
                problems.append("The package does not contain the database.")
            for extra in sorted(names - listed - {"manifest.json"}):
                problems.append(f"Unlisted entry in package: {extra}")
            for entry in manifest.get("files", []):
                if entry["path"] not in names:
                    problems.append(f"Missing entry: {entry['path']}")
                    continue
                digest = hashlib.sha256()
                with archive.open(entry["path"]) as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
                if digest.hexdigest() != entry["sha256"]:
                    problems.append(f"Checksum mismatch: {entry['path']}")
    except zipfile.BadZipFile:
        problems.append("The package is not a valid ZIP file.")
    return {"valid": not problems, "problems": problems[:50], "manifest": manifest}


def _snapshot(live: Path, target: Path) -> Dict[str, Any]:
    """Copy the live database consistently and check the copy."""
    source = sqlite3.connect(live, timeout=30)
    snapshot = sqlite3.connect(target)
    try:
        source.backup(snapshot)
        # Sessions are not part of a backup: nobody is logged in after a restore.
        snapshot.execute("DELETE FROM sessions")
        snapshot.commit()
        snapshot.execute("VACUUM")
        integrity = snapshot.execute("PRAGMA integrity_check").fetchone()[0]
        violations = len(snapshot.execute("PRAGMA foreign_key_check").fetchall())
        tables = [r[0] for r in snapshot.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        counts = {t: snapshot.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}
        schema = snapshot.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0]
    finally:
        snapshot.close()
        source.close()
    return {"integrity": integrity, "foreign_key_violations": violations, "counts": counts,
            "schema_version": schema}


def _build_package(final: Path, snapshot: Path, state_file: Optional[Path], files_root: Path,
                   manifest: Dict[str, Any]) -> str:
    entries: List[Tuple[str, Path]] = [(DB_ENTRY, snapshot)]
    if state_file and state_file.is_file():
        entries.append((STATE_ENTRY, state_file))
    if files_root.is_dir():
        for path in sorted(p for p in files_root.rglob("*") if p.is_file()):
            entries.append((FILES_PREFIX + path.relative_to(files_root).as_posix(), path))
    manifest["files"] = [{"path": name, "bytes": path.stat().st_size, "sha256": _sha256_file(path)}
                         for name, path in entries]
    working = final.with_name(final.name + ".finalizing")
    try:
        with zipfile.ZipFile(working, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, path in entries:
                archive.write(path, name)
            archive.writestr("manifest.json", json.dumps(manifest, indent=2, sort_keys=True))
        os.replace(working, final)
    finally:
        if working.exists():
            working.unlink()
    checksum = _sha256_file(final)
    _sidecar(final).write_text(f"{checksum}  {final.name}\n")
    for path in (final, _sidecar(final)):
        os.chmod(path, 0o440)
    return checksum


async def _audit_chain(snapshot: Path) -> Dict[str, Any]:
    db = await aiosqlite.connect(snapshot)
    db.row_factory = aiosqlite.Row
    try:
        columns = [row[1] for row in await (await db.execute("PRAGMA table_info(audit_logs)")).fetchall()]
        if "record_hash" not in columns:
            return {"valid": True, "records": None, "note": "Made before the audit hash chain existed"}
        check = await AuditService.verify_integrity(db)
        return {"valid": check.valid, "records": check.verified_records, "note": check.reason}
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Backup
# ---------------------------------------------------------------------------
async def create_backup(db: aiosqlite.Connection, *, backup_type: str, user: Optional[Dict[str, Any]],
                        state_file: Optional[Path] = None, folder: Optional[Path] = None,
                        allow_during_restore: bool = False) -> Dict[str, Any]:
    """Create and verify a full backup. Audits the outcome and applies retention."""
    if _busy["backup"]:
        raise BackupError("A backup is already in progress.", 409)
    if _busy["restore"] and not allow_during_restore:
        raise BackupError("A restore is in progress.", 409)
    _busy["backup"] = True
    user = user or {}
    try:
        live = await database_path(db)
        folder = folder or await backup_directory(db)
        if backup_type == PRE_RESTORE:
            folder = folder / SAFETY_FOLDER
        now = datetime.now()
        backup_id = f"BR-{now:%Y%m%d%H%M%S}-{uuid.uuid4().hex[:8]}"
        final = folder / f"{backup_id}{SUFFIX}"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.chmod(folder, 0o750)
            needed = live.stat().st_size * 2 + MIN_FREE_BYTES
            if shutil.disk_usage(folder).free < needed:
                raise BackupError("Not enough free space in the backup folder.", 507)
            await db.execute("PRAGMA wal_checkpoint(FULL)")
            with tempfile.TemporaryDirectory(prefix="crest-backup-") as work:
                snapshot = Path(work) / "snapshot.db"
                facts = await asyncio.to_thread(_snapshot, live, snapshot)
                if facts["integrity"] != "ok" or facts["foreign_key_violations"]:
                    raise BackupError(
                        f"The database failed its integrity check ({facts['integrity']}; "
                        f"{facts['foreign_key_violations']} relationship errors). No backup was made.", 500)
                chain = await _audit_chain(snapshot)
                if not chain["valid"]:
                    raise BackupError(f"The audit trail failed verification: {chain['note']}. "
                                      "No backup was made.", 500)
                from ..app import API_VERSION
                manifest = {
                    "backupId": backup_id, "backupType": backup_type, "formatVersion": FORMAT_VERSION,
                    "createdAt": now.isoformat(sep=" ", timespec="seconds"),
                    "createdAtUtc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "createdBy": {"id": user.get("id"), "username": user.get("username") or "SYSTEM",
                                  "role": user.get("role")},
                    "application": "CREST backend", "applicationVersion": API_VERSION,
                    "schemaVersion": facts["schema_version"], "checksumAlgorithm": "SHA-256",
                    "encrypted": False, "tableRecordCounts": facts["counts"],
                    "databaseIntegrity": {"integrityCheck": facts["integrity"],
                                          "foreignKeyViolationCount": facts["foreign_key_violations"]},
                    "auditTrail": chain, "sessionsIncluded": False,
                    "operationStatus": "SUCCESS_VALIDATED",
                }
                checksum = await asyncio.to_thread(
                    _build_package, final, snapshot, state_file, live.parent / "managed_files", manifest)
            verdict = await asyncio.to_thread(_verify, final)
            if not verdict["valid"]:
                raise BackupError("The finished package failed verification: "
                                  + " ".join(verdict["problems"][:3]), 500)
        except Exception as exc:
            for leftover in (final, _sidecar(final)):
                if leftover.exists():
                    leftover.unlink()
            message = exc.message if isinstance(exc, BackupError) else str(exc)
            await AuditService.log_action(
                db=db, user_id=user.get("id"), module="BACKUP_RESTORE", action="backup_failed",
                entity_type="backup", entity_id=backup_id, new_value=f"backup_type={backup_type}",
                error_message=message, status="failed", best_effort=True)
            if isinstance(exc, BackupError):
                raise
            logger.error("Backup failed: %s", exc, exc_info=True)
            raise BackupError("The backup could not be created.", 500)

        item = await asyncio.to_thread(_describe, final)
        await AuditService.log_action(
            db=db, user_id=user.get("id"), module="BACKUP_RESTORE", action="backup_completed",
            entity_type="backup", entity_id=backup_id,
            new_value=(f"backup_type={backup_type}; file={final.name}; size={item['size_bytes']}; "
                       f"sha256={checksum}; files={item['file_count']}; "
                       f"schema_version={item['schema_version']}; encrypted=False"),
            status="success", best_effort=True)
        if backup_type != PRE_RESTORE:
            await apply_retention(db, keep_file=final.name, user=user)
        return item
    finally:
        _busy["backup"] = False


async def apply_retention(db: aiosqlite.Connection, *, keep_file: str, user: Dict[str, Any]) -> List[str]:
    """Delete the oldest verified backups beyond the configured number. Safety copies,
    unreadable packages and the one just made are never touched."""
    keep = (await load_schedule(db))["keep_count"]
    folder = await backup_directory(db)
    items = [i for i in await asyncio.to_thread(_list, folder)
             if not i["safety_copy"] and i["status"] == "SUCCESS_VALIDATED"]
    removed: List[str] = []
    for item in items[keep:]:
        if item["file_name"] == keep_file:
            continue
        package = folder / item["file_name"]
        try:
            for path in (package, _sidecar(package)):
                if path.exists():
                    os.chmod(path, 0o640)
                    path.unlink()
            removed.append(item["backup_id"])
            await AuditService.log_action(
                db=db, user_id=user.get("id"), module="BACKUP_RESTORE", action="backup_retention_deleted",
                entity_type="backup", entity_id=item["backup_id"],
                new_value=f"keep_count={keep}; file={item['file_name']}", status="success",
                best_effort=True)
        except OSError as exc:
            await AuditService.log_action(
                db=db, user_id=user.get("id"), module="BACKUP_RESTORE",
                action="backup_retention_delete_failed", entity_type="backup",
                entity_id=item["backup_id"], error_message=str(exc), status="failed", best_effort=True)
    return removed


async def list_backups(db: aiosqlite.Connection) -> List[Dict[str, Any]]:
    return await asyncio.to_thread(_list, await backup_directory(db))


async def verify_backup(db: aiosqlite.Connection, backup_id: str) -> Dict[str, Any]:
    package = _find(await backup_directory(db), backup_id)
    verdict = await asyncio.to_thread(_verify, package)
    verdict.pop("manifest", None)
    return {"backup_id": backup_id, **verdict}


async def package_path(db: aiosqlite.Connection, backup_id: str) -> Path:
    return _find(await backup_directory(db), backup_id)


async def delete_backup(db: aiosqlite.Connection, backup_id: str) -> Dict[str, Any]:
    package = _find(await backup_directory(db), backup_id)
    item = await asyncio.to_thread(_describe, package)
    for path in (package, _sidecar(package)):
        if path.exists():
            os.chmod(path, 0o640)
            path.unlink()
    return item


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------
def _copy_database(source: Path, live: Path) -> None:
    """Replace the live database's contents through SQLite itself."""
    src = sqlite3.connect(source)
    dst = sqlite3.connect(live, timeout=60)
    try:
        src.backup(dst)
        dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        dst.close()
        src.close()


def _extract(package: Path, work: Path) -> Path:
    with zipfile.ZipFile(package) as archive:
        archive.extract(DB_ENTRY, work)
    return work / DB_ENTRY


def _restore_files(package: Path, files_root: Path) -> int:
    """Put back managed files that are missing. Existing files are never overwritten."""
    restored = 0
    with zipfile.ZipFile(package) as archive:
        for name in archive.namelist():
            if not name.startswith(FILES_PREFIX) or name.endswith("/"):
                continue
            target = (files_root / name[len(FILES_PREFIX):]).resolve()
            if files_root.resolve() not in target.parents or target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(name) as source, open(target, "xb") as out:
                shutil.copyfileobj(source, out)
            os.chmod(target, 0o440)
            restored += 1
    return restored


async def _check_live(live: Path) -> Optional[str]:
    """Problems with the live database after a restore, or None."""
    db = await aiosqlite.connect(live)
    db.row_factory = aiosqlite.Row
    try:
        integrity = (await (await db.execute("PRAGMA integrity_check")).fetchone())[0]
        if integrity != "ok":
            return f"Integrity check failed: {integrity}"
        check = await AuditService.verify_integrity(db)
        if not check.valid:
            return f"Audit trail verification failed: {check.reason}"
        return None
    finally:
        await db.close()


async def restore_backup(db: aiosqlite.Connection, backup_id: str, *, reason: str,
                         user: Dict[str, Any], state_file: Optional[Path] = None) -> Dict[str, Any]:
    """Replace the live data with a backup. Everyone is signed out afterwards."""
    from ..infrastructure.database import MIGRATIONS, Database

    if _busy["restore"] or _busy["backup"]:
        raise BackupError("Another backup or restore is in progress.", 409)
    folder = await backup_directory(db)
    package = _find(folder, backup_id)
    live = await database_path(db)

    async def audit(action: str, status: str = "success", error: Optional[str] = None,
                    detail: str = "", who: Optional[int] = user.get("id")) -> None:
        await AuditService.log_action(
            db=db, user_id=who, module="BACKUP_RESTORE", action=action, entity_type="backup",
            entity_id=backup_id, new_value=detail or None, reason=reason, error_message=error,
            status=status, best_effort=True,
            actor=None if who else {"username": user.get("username"), "full_name": user.get("full_name"),
                                    "role": user.get("role")})

    verdict = await asyncio.to_thread(_verify, package)
    manifest = verdict["manifest"] or {}
    newest = max(version for version, _, _ in MIGRATIONS)
    problems = list(verdict["problems"])
    if manifest and (manifest.get("schemaVersion") or 0) > newest:
        problems.append("The backup was made by a newer version of this software.")
    if problems:
        await audit("restore_blocked", "failed", " ".join(problems[:5]))
        raise BackupError("This backup cannot be restored. " + " ".join(problems[:3]), 409)

    _busy["restore"] = True
    try:
        with tempfile.TemporaryDirectory(prefix="crest-restore-") as work:
            snapshot = await asyncio.to_thread(_extract, package, Path(work))
            check = sqlite3.connect(snapshot)
            try:
                integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                check.close()
            chain = await _audit_chain(snapshot)
            if integrity != "ok" or not chain["valid"]:
                message = (f"The database inside the backup failed verification "
                           f"(integrity: {integrity}; audit trail: {chain['note'] or 'ok'}).")
                await audit("restore_blocked", "failed", message)
                raise BackupError(message, 409)

            safety = await create_backup(db, backup_type=PRE_RESTORE, user=user, state_file=state_file,
                                         folder=folder, allow_during_restore=True)
            await audit("restore_started", detail=f"safety_backup={safety['backup_id']}; "
                                                  f"backup_created_at={manifest.get('createdAt')}")
            await db.commit()
            try:
                await asyncio.to_thread(_copy_database, snapshot, live)
                await Database(db_path=live).init_database()       # apply newer migrations
                problem = await _check_live(live)
                if problem:
                    raise BackupError(problem, 500)
                restored_files = await asyncio.to_thread(
                    _restore_files, package, live.parent / "managed_files")
            except Exception as exc:
                logger.critical("Restore of %s failed (%s); putting the previous data back", backup_id, exc)
                safety_package = folder / SAFETY_FOLDER / safety["file_name"]
                rollback = await asyncio.to_thread(_extract, safety_package, Path(work) / "rollback")
                await asyncio.to_thread(_copy_database, rollback, live)
                await Database(db_path=live).init_database()
                message = exc.message if isinstance(exc, BackupError) else str(exc)
                await audit("restore_failed_rolled_back", "failed", message,
                            detail=f"safety_backup={safety['backup_id']}")
                raise BackupError("The restore failed and the previous data was put back. " + message, 500)

        # The user who restored may not exist in the restored data.
        exists = await (await db.execute("SELECT 1 FROM users WHERE id = ?", (user.get("id"),))).fetchone()
        await audit("restore_completed", who=user.get("id") if exists else None,
                    detail=(f"backup_created_at={manifest.get('createdAt')}; "
                            f"backup_schema_version={manifest.get('schemaVersion')}; "
                            f"safety_backup={safety['backup_id']}; managed_files_restored={restored_files}; "
                            f"restored_by={user.get('username')}; sessions_ended=True"))
        return {"backup_id": backup_id, "safety_backup_id": safety["backup_id"],
                "managed_files_restored": restored_files,
                "message": "Restore completed. Everyone has been signed out; log in again."}
    finally:
        _busy["restore"] = False
