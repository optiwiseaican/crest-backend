"""File manager (/api/files).

Permissions: `file_manager_view` to list and inspect, `file_manager_download` to take a
copy, `file_manager_manage` to archive, restore or delete. Download and the manage
actions also need a reason and a password confirmation in the last few minutes.
"""
from typing import Optional

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from ...deps import require_permission, require_recent_reauth
from ...infrastructure.database import get_db
from ...services import file_service as files
from ...services.audit_policies import ReasonError, validate_reason
from ...services.audit_service import AuditService
from ...services.esignature_service import ESignatureService
from ...services.file_service import FileError


class FileActionRequest(BaseModel):
    reason: str = Field(max_length=500)


def get_router() -> APIRouter:
    router = APIRouter(prefix="/api/files", tags=["file-manager"])
    can_view = require_permission("file_manager_view")
    can_download = require_permission("file_manager_download")
    can_manage = require_permission("file_manager_manage")
    confirmed = require_recent_reauth()

    def _reason(text: Optional[str]) -> str:
        try:
            return validate_reason(text)
        except ReasonError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    async def _audit(db, user, action: str, record: dict, *, status: str = "success",
                     error: Optional[str] = None, reason: Optional[str] = None,
                     old: Optional[str] = None, new: Optional[str] = None, best_effort=False) -> None:
        await AuditService.log_action(
            db=db, user_id=user["id"], module="FILE_MANAGER", action=action, entity_type="file",
            entity_id=record.get("file_id"), sensor_id=record.get("sensor_id"),
            old_value=old, new_value=new or f"file_name={record.get('file_name')}; version={record.get('version')}",
            reason=reason, status=status, error_message=error, best_effort=best_effort)

    async def _stage(db, file_id: str) -> dict:
        signatures = await ESignatureService.history(db, "file", file_id)
        return {**ESignatureService.stage_of(signatures), "signatures": signatures}

    @router.get("")
    async def list_files(
            category: Optional[str] = Query(None), status: Optional[str] = Query(None),
            search: Optional[str] = Query(None, max_length=100),
            related_record_id: Optional[str] = Query(None, max_length=120),
            include_deleted: bool = Query(False),
            limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        result = await files.list_files(
            db, category=category, status=status, search=search, related_record_id=related_record_id,
            include_deleted=include_deleted, limit=limit, offset=offset)
        result["categories"] = [{"key": key, "label": label} for key, (_, label) in files.CATEGORIES.items()]
        result["statuses"] = [files.ACTIVE, files.ARCHIVED, files.SUPERSEDED, files.DELETED]
        return result

    @router.get("/verify")
    async def verify_files(db: aiosqlite.Connection = Depends(get_db),
                           current_user: dict = Depends(can_view)):
        """Check every stored file against its checksum."""
        verdict = await files.verify_all(db)
        await AuditService.log_action(
            db=db, user_id=current_user["id"], module="FILE_MANAGER",
            action="file_integrity_verified" if verdict["valid"] else "file_integrity_failed",
            entity_type="file",
            new_value=f"verified_files={verdict['verified_files']}; failed={len(verdict['failed_file_ids'])}",
            error_message=None if verdict["valid"] else "Changed or missing: " + ", ".join(
                verdict["failed_file_ids"][:20]),
            status="success" if verdict["valid"] else "failed", best_effort=True)
        return verdict

    @router.get("/{file_id}")
    async def get_file(file_id: str, db: aiosqlite.Connection = Depends(get_db),
                       current_user: dict = Depends(can_view)):
        try:
            record = await files.get_file(db, file_id)
        except FileError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message)
        review = await _stage(db, file_id)
        await _audit(db, current_user, "file_viewed", record, best_effort=True)
        return {"file": record, "versions": await files.versions(db, record),
                "review_stage": review["stage"], "review_stage_label": review["stage_label"],
                "signatures": review["signatures"]}

    @router.get("/{file_id}/download")
    async def download_file(
            file_id: str, reason: str = Query(..., max_length=500),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_download),
            _confirmed: dict = Depends(confirmed),
    ):
        """A copy of the file, after its checksum has been verified."""
        reason = _reason(reason)
        try:
            record, content = await files.read_verified(db, file_id)
        except FileError as exc:
            if exc.integrity:
                await _audit(db, current_user, "file_download_integrity_failed", {"file_id": file_id},
                             status="failed", error=exc.message, best_effort=True)
            raise HTTPException(status_code=exc.status_code, detail=exc.message)
        if record["file_status"] == files.DELETED:
            raise HTTPException(status_code=409, detail="A deleted file cannot be downloaded. Restore it first.")
        await _audit(db, current_user, "file_downloaded", record, reason=reason,
                     new=f"file_name={record['file_name']}; version={record['version']}; "
                         f"sha256={record['checksum']}")
        return Response(content=content, media_type=files.APPROVED_TYPES[record["file_type"]], headers={
            "Content-Disposition": f'attachment; filename="{record["file_name"]}"',
            "X-File-Id": record["file_id"], "X-Checksum-SHA256": record["checksum"]})

    async def _change(file_id: str, action: str, audit_action: str, payload: FileActionRequest,
                      db, user: dict) -> dict:
        reason = _reason(payload.reason)
        try:
            await files.read_verified(db, file_id)          # never act on a damaged file silently
            if action == "delete" and (await _stage(db, file_id))["stage"] == "APPROVED":
                raise FileError("An approved file cannot be deleted. Archive it instead.", 409)
            before = await files.change_status(db, file_id, action, reason, user)
            after = await files.get_file(db, file_id)
            await _audit(db, user, audit_action, after, reason=reason,
                         old=f"file_status={before['file_status']}", new=f"file_status={after['file_status']}")
        except FileError as exc:
            await db.rollback()
            await _audit(db, user, f"{audit_action}_blocked", {"file_id": file_id}, status="failed",
                         error=exc.message, best_effort=True)
            raise HTTPException(status_code=exc.status_code, detail=exc.message)
        return {"message": f"File is now {after['file_status']}", "file": after}

    @router.post("/{file_id}/archive")
    async def archive_file(file_id: str, payload: FileActionRequest,
                           db: aiosqlite.Connection = Depends(get_db),
                           current_user: dict = Depends(can_manage), _c: dict = Depends(confirmed)):
        return await _change(file_id, "archive", "file_archived", payload, db, current_user)

    @router.post("/{file_id}/restore")
    async def restore_file(file_id: str, payload: FileActionRequest,
                           db: aiosqlite.Connection = Depends(get_db),
                           current_user: dict = Depends(can_manage), _c: dict = Depends(confirmed)):
        return await _change(file_id, "restore", "file_restored", payload, db, current_user)

    @router.post("/{file_id}/delete")
    async def delete_file(file_id: str, payload: FileActionRequest,
                          db: aiosqlite.Connection = Depends(get_db),
                          current_user: dict = Depends(can_manage), _c: dict = Depends(confirmed)):
        """Hide a file. Nothing is erased; it can be restored."""
        return await _change(file_id, "delete", "file_soft_deleted", payload, db, current_user)

    return router
