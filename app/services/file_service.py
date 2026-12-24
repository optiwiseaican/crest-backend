"""Managed files: every report and export the system produces is kept as a read-only
copy with a SHA-256 checksum, a file ID and a version.

* A file's bytes are never changed. Regenerating a report for the same record stores a
  new version and marks the earlier ones SUPERSEDED.
* The checksum is verified before a file is handed out. A mismatch blocks the action
  and is audited.
* Files are never erased from here: "delete" hides a file (status DELETED) and can be
  undone.
"""
import asyncio
import hashlib
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiosqlite

from .audit_policies import format_local, format_utc
from .audit_service import AuditService

CALIBRATION_REPORT = "CALIBRATION_REPORT"
MEASUREMENT_REPORT = "MEASUREMENT_REPORT"
AUDIT_EXPORT = "AUDIT_EXPORT"
SYSTEM_EXPORT = "SYSTEM_EXPORT"
CATEGORIES = {
    CALIBRATION_REPORT: ("CAL", "Calibration report"),
    MEASUREMENT_REPORT: ("MEAS", "Measurement report"),
    AUDIT_EXPORT: ("AUD", "Audit trail export"),
    SYSTEM_EXPORT: ("SYS", "System export"),
}
ACTIVE, ARCHIVED, DELETED, SUPERSEDED = "ACTIVE", "ARCHIVED", "DELETED", "SUPERSEDED"
APPROVED_TYPES = {"pdf": "application/pdf", "csv": "text/csv; charset=utf-8",
                  "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}


class FileError(Exception):
    def __init__(self, message: str, status_code: int = 400, integrity: bool = False):
        super().__init__(message)
        self.message, self.status_code, self.integrity = message, status_code, integrity


async def storage_root(db: aiosqlite.Connection) -> Path:
    """The managed-files folder, next to the database file this connection uses."""
    row = await (await db.execute("PRAGMA database_list")).fetchone()
    return Path(row[2]).resolve().parent / "managed_files"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_read_only(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # 'x': never overwrite an existing managed file.
    with open(path, "xb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(path, 0o440)


async def register(db: aiosqlite.Connection, *, content: bytes, base_name: str, extension: str,
                   category: str, report_type: str, user: Dict[str, Any],
                   related_record_id: Optional[str] = None, sensor_id: Optional[str] = None,
                   filters: Optional[str] = None) -> Dict[str, Any]:
    """Store a generated file and its audit record. Does NOT commit: the caller's own
    audit entry commits both, so a file is never registered without its export record."""
    extension = extension.lower().lstrip(".")
    if extension not in APPROVED_TYPES:
        raise FileError(f"File type is not approved: {extension}")
    if category not in CATEGORIES:
        raise FileError(f"Unknown file category: {category}")
    now = datetime.now(timezone.utc)
    local = now.astimezone()
    version = 1
    if related_record_id:
        row = await (await db.execute(
            "SELECT COALESCE(MAX(version), 0) FROM managed_files WHERE category = ? AND report_type = ? "
            "AND related_record_id = ?", (category, report_type, related_record_id))).fetchone()
        version = row[0] + 1
    file_id = f"{CATEGORIES[category][0]}-{local:%Y%m%d%H%M%S}{local.microsecond // 1000:03d}-{uuid.uuid4().hex[:8]}"
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", base_name).strip("_") or "file"
    file_name = f"{safe}_v{version}.{extension}"
    relative = f"{category.lower()}/{file_id}_{file_name}"
    root = await storage_root(db)
    await asyncio.to_thread(_write_read_only, root / relative, content)

    if version > 1:
        await db.execute(
            "UPDATE managed_files SET file_status = ?, status_reason = ?, status_changed_at = ?, "
            "status_changed_by = ? WHERE category = ? AND report_type = ? AND related_record_id = ? "
            "AND file_status IN (?, ?)",
            (SUPERSEDED, f"Superseded by version {version}", format_local(now), user.get("username"),
             category, report_type, related_record_id, ACTIVE, ARCHIVED))
    checksum = _sha256(content)
    await db.execute(
        "INSERT INTO managed_files (file_id, file_name, file_type, category, report_type, storage_path, "
        "file_size, checksum, created_by, created_by_username, created_by_role, created_at, "
        "created_at_utc, related_record_id, sensor_id, filters, version, file_status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (file_id, file_name, extension, category, report_type, relative, len(content), checksum,
         user["id"], user.get("username"), user.get("role"), format_local(now), format_utc(now),
         related_record_id, sensor_id, filters, version, ACTIVE))
    await AuditService.log_action(
        db=db, user_id=user["id"], module="FILE_MANAGER",
        action="file_version_registered" if version > 1 else "file_registered",
        entity_type="file", entity_id=file_id, sensor_id=sensor_id,
        new_value=(f"file_name={file_name}; category={category}; report_type={report_type}; "
                   f"version={version}; size={len(content)}; sha256={checksum}; "
                   f"related_record_id={related_record_id or ''}"),
        status="success", commit=False)
    return await get_file(db, file_id)


def _public(row: Any) -> Dict[str, Any]:
    item = dict(row)
    item.pop("storage_path", None)
    item["category_label"] = CATEGORIES.get(item["category"], ("", item["category"]))[1]
    return item


async def get_file(db: aiosqlite.Connection, file_id: str, raw: bool = False) -> Dict[str, Any]:
    row = await (await db.execute("SELECT * FROM managed_files WHERE file_id = ?", (file_id,))).fetchone()
    if row is None:
        raise FileError("File not found", 404)
    return dict(row) if raw else _public(row)


async def list_files(db: aiosqlite.Connection, *, category: Optional[str] = None,
                     status: Optional[str] = None, search: Optional[str] = None,
                     related_record_id: Optional[str] = None, include_deleted: bool = False,
                     limit: int = 100, offset: int = 0) -> Dict[str, Any]:
    clauses, params = [], []
    for column, value in (("category", category), ("file_status", status),
                          ("related_record_id", related_record_id)):
        if value:
            clauses.append(f"{column} = ?")
            params.append(value)
    if not status and not include_deleted:
        clauses.append("file_status != 'DELETED'")
    if search and search.strip():
        like = "%" + search.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        clauses.append("(file_name LIKE ? ESCAPE '\\' OR file_id LIKE ? ESCAPE '\\' "
                       "OR related_record_id LIKE ? ESCAPE '\\' OR created_by_username LIKE ? ESCAPE '\\')")
        params += [like] * 4
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    total = (await (await db.execute(f"SELECT COUNT(*) FROM managed_files {where}", params)).fetchone())[0]
    cursor = await db.execute(
        f"SELECT * FROM managed_files {where} ORDER BY id DESC LIMIT ? OFFSET ?", [*params, limit, offset])
    return {"files": [_public(row) for row in await cursor.fetchall()], "total": total}


async def versions(db: aiosqlite.Connection, record: Dict[str, Any]) -> List[Dict[str, Any]]:
    if not record.get("related_record_id"):
        return [record]
    cursor = await db.execute(
        "SELECT * FROM managed_files WHERE category = ? AND report_type = ? AND related_record_id = ? "
        "ORDER BY version DESC",
        (record["category"], record["report_type"], record["related_record_id"]))
    return [_public(row) for row in await cursor.fetchall()]


async def read_verified(db: aiosqlite.Connection, file_id: str) -> tuple:
    """(record, bytes) after checking the stored checksum. Raises FileError on any mismatch."""
    record = await get_file(db, file_id, raw=True)
    path = (await storage_root(db)) / record["storage_path"]
    try:
        content = await asyncio.to_thread(path.read_bytes)
    except OSError:
        raise FileError("The stored file is missing. Integrity check failed.", 409, integrity=True)
    if _sha256(content) != record["checksum"] or len(content) != record["file_size"]:
        raise FileError("The stored file does not match its checksum. Integrity check failed.",
                        409, integrity=True)
    return record, content


async def verify_all(db: aiosqlite.Connection) -> Dict[str, Any]:
    cursor = await db.execute("SELECT file_id FROM managed_files ORDER BY id")
    checked, failed = 0, []
    for (file_id,) in await cursor.fetchall():
        checked += 1
        try:
            await read_verified(db, file_id)
        except FileError:
            failed.append(file_id)
    return {"valid": not failed, "verified_files": checked, "failed_file_ids": failed[:100]}


_STATUS_RULES = {
    # action: (allowed current statuses, new status)
    "archive": ((ACTIVE, SUPERSEDED), ARCHIVED),
    "restore": ((ARCHIVED, DELETED), ACTIVE),
    "delete": ((ACTIVE, ARCHIVED, SUPERSEDED), DELETED),
}


async def change_status(db: aiosqlite.Connection, file_id: str, action: str, reason: str,
                        user: Dict[str, Any]) -> Dict[str, Any]:
    """Archive, restore or hide a file (no commit). Returns the record as it was."""
    record = await get_file(db, file_id, raw=True)
    allowed, new_status = _STATUS_RULES[action]
    if record["file_status"] not in allowed:
        raise FileError(f"A file that is {record['file_status']} cannot be {action}d here.", 409)
    if action == "restore" and record.get("related_record_id"):
        newer = await (await db.execute(
            "SELECT 1 FROM managed_files WHERE category = ? AND report_type = ? AND related_record_id = ? "
            "AND version > ?", (record["category"], record["report_type"], record["related_record_id"],
                                record["version"]))).fetchone()
        if newer:
            new_status = SUPERSEDED
    await db.execute(
        "UPDATE managed_files SET file_status = ?, status_reason = ?, status_changed_at = ?, "
        "status_changed_by = ? WHERE file_id = ?",
        (new_status, reason, format_local(datetime.now(timezone.utc)), user.get("username"), file_id))
    return record
