import asyncio
import csv
import io
import json
from datetime import date, datetime, timedelta
from typing import List, Optional, Tuple

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from ...deps import client_info, get_current_user, require_permission
from ...infrastructure.database import get_db
from ...services import audit_policies
from ...services import file_service as files
from ...services.audit_service import AuditService

MAX_PAGE_SIZE = 500
MAX_EXPORT_ROWS = 100_000

_SELECT = """
    SELECT al.id, al.user_id, u.username, al.action, al.entity_type, al.entity_id,
           al.old_value, al.new_value, al.ip_address, al.status, al.error_message, al.timestamp,
           al.timestamp_utc, al.performed_by_username, al.performed_by_name, al.performed_by_role,
           al.module, al.category, al.reason, al.result, al.session_id, al.sensor_id,
           al.change_set, al.time_source, al.clock_integrity, al.record_hash
    FROM audit_logs al
    LEFT JOIN users u ON al.user_id = u.id
"""
_SINCE_DAYS = "al.timestamp >= datetime('now', 'localtime', '-' || ? || ' days')"


def _details(old_value, new_value) -> Optional[str]:
    if old_value and new_value:
        return f"Changed from '{old_value}' to '{new_value}'"
    return str(new_value or old_value) if (new_value or old_value) else None


def _change_set(text: Optional[str]) -> list:
    try:
        return json.loads(text) if text else []
    except ValueError:
        return []


def _to_dict(row: aiosqlite.Row) -> dict:
    return {
        "id": row["id"],
        "sequence": audit_policies.sequence_label(row["id"]),
        "user_id": row["user_id"],
        # The name the person had when the row was written; the live name is the fallback.
        "username": row["performed_by_username"] or row["username"],
        "performed_by_name": row["performed_by_name"],
        "performed_by_role": row["performed_by_role"],
        "module": row["module"],
        "category": row["category"],
        "reason": row["reason"],
        "result": row["result"],
        "session_id": row["session_id"],
        "sensor_id": row["sensor_id"],
        "changes": _change_set(row["change_set"]),
        "timestamp_utc": row["timestamp_utc"],
        "time_source": row["time_source"],
        "clock_integrity": row["clock_integrity"],
        "integrity": "SEALED" if row["record_hash"] else "UNSEALED",
        "action": row["action"],
        "entity_type": row["entity_type"],
        "entity_id": row["entity_id"],
        "old_value": row["old_value"],
        "new_value": row["new_value"],
        "ip_address": row["ip_address"],
        "status": row["status"],
        "error_message": row["error_message"],
        "timestamp": row["timestamp"],
        "details": _details(row["old_value"], row["new_value"]),
    }


_SEARCH_COLUMNS = (
    "al.action", "al.module", "al.category", "al.entity_type", "al.entity_id", "al.reason",
    "al.result", "al.performed_by_username", "al.performed_by_name", "al.performed_by_role",
    "al.sensor_id", "al.old_value", "al.new_value", "CAST(al.id AS TEXT)",
)


def _like(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _filters(action: Optional[str] = None, user_id: Optional[int] = None,
             days: Optional[int] = None, module: Optional[str] = None,
             category: Optional[str] = None, result: Optional[str] = None,
             entity_type: Optional[str] = None, entity_id: Optional[str] = None,
             sensor_id: Optional[str] = None, date_from: Optional[date] = None,
             date_to: Optional[date] = None, search: Optional[str] = None) -> Tuple[str, list]:
    clauses, params = [], []
    for column, value in (("al.module", module and module.upper()),
                          ("al.category", category and category.upper()),
                          ("al.result", result and result.upper()),
                          ("al.entity_type", entity_type), ("al.entity_id", entity_id),
                          ("al.sensor_id", sensor_id)):
        if value:
            clauses.append(f"{column} = ?")
            params.append(value)
    # Dates are the instrument's local calendar days, like every other screen.
    if date_from is not None:
        clauses.append("al.timestamp >= ?")
        params.append(date_from.isoformat())
    if date_to is not None:
        clauses.append("al.timestamp < ?")
        params.append((date_to + timedelta(days=1)).isoformat())
    if search and search.strip():
        pattern = _like(search.strip())
        clauses.append("(" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in _SEARCH_COLUMNS) + ")")
        params.extend([pattern] * len(_SEARCH_COLUMNS))
    if action:
        clauses.append("al.action = ?")
        params.append(action)
    if user_id is not None:
        clauses.append("al.user_id = ?")
        params.append(user_id)
    if days is not None:
        clauses.append(_SINCE_DAYS)
        params.append(days)
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def audit_filters(
        action: Optional[str] = Query(None),
        user_id: Optional[int] = Query(None),
        days: Optional[int] = Query(None, ge=1, le=3650),
        module: Optional[str] = Query(None, max_length=60),
        category: Optional[str] = Query(None, max_length=60),
        result: Optional[str] = Query(None, max_length=30),
        entity_type: Optional[str] = Query(None, max_length=60),
        entity_id: Optional[str] = Query(None, max_length=120),
        sensor_id: Optional[str] = Query(None, max_length=60),
        date_from: Optional[date] = Query(None, description="First local day, YYYY-MM-DD"),
        date_to: Optional[date] = Query(None, description="Last local day, YYYY-MM-DD"),
        search: Optional[str] = Query(None, max_length=120),
) -> dict:
    """Every audit filter, shared by the list and the exports so they always match."""
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="Start date cannot be after end date.")
    return {
        "action": action, "user_id": user_id, "days": days, "module": module,
        "category": category, "result": result, "entity_type": entity_type,
        "entity_id": entity_id, "sensor_id": sensor_id, "date_from": date_from,
        "date_to": date_to, "search": search,
    }


def _describe(filters: dict) -> str:
    """`module=CALIBRATION, days=7` - the applied filters, for reports and the audit row."""
    used = [f"{key}={value}" for key, value in filters.items() if value not in (None, "")]
    return ", ".join(used) if used else "none"


async def _page(db: aiosqlite.Connection, where: str, params: list, limit: int, offset: int) -> dict:
    total = (await (await db.execute(
        f"SELECT COUNT(*) FROM audit_logs al{where}", params)).fetchone())[0]
    cursor = await db.execute(
        f"{_SELECT}{where} ORDER BY al.timestamp DESC, al.id DESC LIMIT ? OFFSET ?",
        [*params, limit, offset])
    return {
        "logs": [_to_dict(row) for row in await cursor.fetchall()],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def _csv_cell(value) -> str:
    """Text that a spreadsheet will not run as a formula."""
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def get_router(get_current_user_dependency=get_current_user) -> APIRouter:
    """Audit trail routes, mounted under /api (so: /api/audit/...).

    The parameter is kept for compatibility with the other routers; permissions are
    enforced with `deps.require_permission`.
    """
    router = APIRouter(prefix="/audit", tags=["audit"])
    # Administrators, and independent reviewers (the Auditor role) who manage nothing.
    view_everyone = require_permission("manage_users", "audit_trail_view_all")
    export_data = require_permission("export_data")

    @router.get("/all")
    async def get_all_audit_logs(
            limit: int = Query(50, ge=1, le=MAX_PAGE_SIZE),
            offset: int = Query(0, ge=0),
            filters: dict = Depends(audit_filters),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(view_everyone),
    ):
        """Everyone's audit logs, newest first. `total` is the full match count for paging."""
        where, params = _filters(**filters)
        return await _page(db, where, params, limit, offset)

    @router.get("/filters")
    async def get_filter_values(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(view_everyone),
    ):
        """The modules, categories, results and actions present in the trail, for filter lists."""
        values = {}
        for key, name in (("module", "modules"), ("category", "categories"),
                          ("result", "results"), ("action", "actions")):
            cursor = await db.execute(
                f"SELECT DISTINCT {key} FROM audit_logs WHERE {key} IS NOT NULL ORDER BY {key}")
            values[name] = [row[0] for row in await cursor.fetchall()]
        return values

    @router.get("/verify")
    async def verify_audit_trail(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(view_everyone),
    ):
        """Check every record against the hash chain. The check itself is recorded."""
        check = await AuditService.verify_integrity(db)
        await AuditService.log_action(
            db=db, user_id=current_user["id"], entity_type="audit",
            action="audit_integrity_verified" if check.valid else "audit_integrity_failed",
            entity_id=str(check.failed_record_id) if check.failed_record_id else None,
            new_value=f"verified_records={check.verified_records}",
            error_message=check.reason, status="success" if check.valid else "failed")
        return {
            **check.as_dict(),
            "failed_sequence": (audit_policies.sequence_label(check.failed_record_id)
                                if check.failed_record_id else None),
            "checked_at": datetime.now().isoformat(timespec="seconds"),
        }

    @router.get("/me")
    async def get_my_audit_logs(
            limit: int = Query(50, ge=1, le=MAX_PAGE_SIZE),
            offset: int = Query(0, ge=0),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """The logged-in user's own audit logs."""
        where, params = _filters(user_id=current_user["id"])
        return await _page(db, where, params, limit, offset)

    @router.get("/my-activity")
    async def get_my_activity(
            days: int = Query(7, ge=1, le=3650),
            limit: int = Query(50, ge=1, le=MAX_PAGE_SIZE),
            offset: int = Query(0, ge=0),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """The logged-in user's own audit logs from the last `days` days."""
        where, params = _filters(user_id=current_user["id"], days=days)
        result = await _page(db, where, params, limit, offset)
        result["days"] = days
        return result

    @router.get("/user/{user_id}")
    async def get_user_audit_logs(
            user_id: int,
            limit: int = Query(50, ge=1, le=MAX_PAGE_SIZE),
            offset: int = Query(0, ge=0),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(view_everyone),
    ):
        """One user's audit logs (use /me for your own)."""
        where, params = _filters(user_id=user_id)
        return await _page(db, where, params, limit, offset)

    @router.get("/stats")
    async def get_audit_stats(
            days: int = Query(7, ge=1, le=3650),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(view_everyone),
    ):
        """Counts per action for the last `days` days."""
        where, params = _filters(days=days)
        cursor = await db.execute(f"""
            SELECT al.action,
                   COUNT(*) AS total,
                   SUM(CASE WHEN al.status = 'success' THEN 1 ELSE 0 END) AS success,
                   SUM(CASE WHEN al.status = 'failed' THEN 1 ELSE 0 END) AS failed
            FROM audit_logs al{where}
            GROUP BY al.action
            ORDER BY total DESC
        """, params)
        action_stats = [dict(row) for row in await cursor.fetchall()]
        totals = await (await db.execute(
            f"SELECT COUNT(*), COUNT(DISTINCT al.user_id) FROM audit_logs al{where}", params)).fetchone()
        return {
            "total_logs": totals[0],
            "unique_users": totals[1],
            "action_stats": action_stats,
            "days": days,
        }

    async def _export_rows(db, filters, max_rows) -> List[aiosqlite.Row]:
        where, params = _filters(**filters)
        cursor = await db.execute(
            f"{_SELECT}{where} ORDER BY al.timestamp DESC, al.id DESC LIMIT ?", [*params, max_rows])
        return await cursor.fetchall()

    @router.get("/export")
    async def export_audit_csv(
            request: Request,
            filters: dict = Depends(audit_filters),
            max_rows: int = Query(MAX_EXPORT_ROWS, ge=1, le=MAX_EXPORT_ROWS),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(view_everyone),
            _: dict = Depends(export_data),
    ):
        """Audit logs as a CSV file download (needs manage_users and export_data)."""
        rows = await _export_rows(db, filters, max_rows)

        output = io.StringIO()
        writer = csv.writer(output)
        # The first ten columns are unchanged from earlier versions; new ones follow.
        writer.writerow(["ID", "Timestamp", "User", "Action", "Entity Type", "Entity ID",
                         "Status", "Old Value", "New Value", "IP Address",
                         "Sequence", "Timestamp (UTC)", "Name", "Role", "Module", "Category",
                         "Result", "Reason", "Sensor ID", "Session", "Clock Integrity"])
        for row in rows:
            writer.writerow([_csv_cell(v) for v in (
                row["id"], row["timestamp"], row["performed_by_username"] or row["username"],
                row["action"], row["entity_type"],
                row["entity_id"], row["status"], row["old_value"], row["new_value"],
                row["ip_address"],
                audit_policies.sequence_label(row["id"]), row["timestamp_utc"],
                row["performed_by_name"], row["performed_by_role"], row["module"],
                row["category"], row["result"], row["reason"], row["sensor_id"],
                row["session_id"], row["clock_integrity"])])

        await files.register(
            db, content=("\ufeff" + output.getvalue()).encode("utf-8"), base_name="audit_trail", extension="csv", category=files.AUDIT_EXPORT,
            report_type="audit_trail_csv", user=current_user, filters=_describe(filters))
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="audit_export", entity_type="audit",
            new_value=f"records={len(rows)}; format=CSV; filters=[{_describe(filters)}]",
            status="success",
            **client_info(request))

        filename = f"audit_trail_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        return Response(
            content="\ufeff" + output.getvalue(),  # BOM so Excel reads UTF-8
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Record-Count": str(len(rows)),
            },
        )

    @router.get("/export-pdf")
    async def export_audit_pdf(
            request: Request,
            filters: dict = Depends(audit_filters),
            max_rows: int = Query(5000, ge=1, le=20000),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(view_everyone),
            _: dict = Depends(export_data),
    ):
        """Audit logs as a PDF download (needs manage_users and export_data)."""
        from ...utils.pdf_generator import PDFGenerator

        rows = await _export_rows(db, filters, max_rows)
        audits = [{
            "id": row["id"],
            "timestamp": row["timestamp"],
            "user_name": row["performed_by_username"] or row["username"],
            "action": row["action"],
            "entity_type": row["entity_type"],
            "status": row["status"],
        } for row in rows]

        # Building a PDF is slow; keep it off the event loop (and the sensor loop).
        pdf_bytes = await asyncio.to_thread(
            lambda: PDFGenerator("Audit Trail Report").generate_audit_pdf(audits))

        await files.register(
            db, content=pdf_bytes, base_name="audit_trail", extension="pdf", category=files.AUDIT_EXPORT,
            report_type="audit_trail_pdf", user=current_user, filters=_describe(filters))
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="audit_export_pdf", entity_type="audit",
            new_value=f"records={len(rows)}; format=PDF; filters=[{_describe(filters)}]",
            status="success",
            **client_info(request))

        filename = f"audit_trail_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Record-Count": str(len(rows)),
            },
        )

    return router
