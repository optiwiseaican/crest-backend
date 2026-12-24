import asyncio
import json
from datetime import date, datetime, timedelta
from typing import Callable, List, Literal, Optional, Tuple

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from ...deps import client_info, get_current_user, require_permission
from ...infrastructure.database import get_db
from ...services import audit_policies
from ...services import file_service as files
from ...services.audit_service import AuditService
from ...utils import audit_export

MAX_PAGE_SIZE = 500
MAX_EXPORT_ROWS = 100_000
MAX_PDF_ROWS = 20_000
MAX_SELECTED = 500
MAX_CONCURRENT_EXPORTS = 2  # building a large file is heavy work for a Pi

_ORDER = {
    "time": "al.timestamp DESC, al.id DESC",
    "sequence_asc": "al.id ASC",
    "sequence_desc": "al.id DESC",
}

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


def _split(text: Optional[str]) -> List[str]:
    return [part.strip() for part in (text or "").split(",") if part.strip()]


def _filters(action: Optional[str] = None, user_id: Optional[int] = None,
             days: Optional[int] = None, module: Optional[str] = None,
             category: Optional[str] = None, result: Optional[str] = None,
             entity_type: Optional[str] = None, entity_id: Optional[str] = None,
             sensor_id: Optional[str] = None, date_from: Optional[date] = None,
             date_to: Optional[date] = None, search: Optional[str] = None,
             role: Optional[str] = None, record_id: Optional[str] = None,
             record_exact: Optional[bool] = None, probe_id: Optional[str] = None,
             sequence: Optional[int] = None, ids: Optional[str] = None) -> Tuple[str, list]:
    clauses, params = [], []
    for column, value in (("al.module", module and module.upper()),
                          ("al.result", result and result.upper()),
                          ("al.performed_by_role", role),
                          ("al.entity_type", entity_type), ("al.entity_id", entity_id),
                          ("al.id", sequence)):
        if value not in (None, ""):
            clauses.append(f"{column} = ?")
            params.append(value)
    for column, chosen in (("al.category", [c.upper() for c in _split(category)]), ("al.id", _split(ids))):
        if chosen:
            clauses.append(f"{column} IN ({', '.join('?' * len(chosen))})")
            params.extend(int(c) if column == "al.id" else c for c in chosen)
    if sensor_id:
        clauses.append("(al.sensor_id = ? OR (al.entity_type IN ('sensor', 'device') AND al.entity_id = ?))")
        params.extend([sensor_id, sensor_id])
    if probe_id:
        # Calibrations and measurements name their probe as `probe_id=<id>` in the values.
        named = _like(f"probe_id={probe_id}")
        clauses.append("((al.entity_type = 'probe' AND al.entity_id = ?)" + "".join(
            f" OR {column} || ';' LIKE ? ESCAPE '\\'" for column in ("al.old_value", "al.new_value")) + ")")
        params.extend([probe_id, f"{named[:-1]};%", f"{named[:-1]};%"])
    if record_id and record_id.strip():
        if record_exact:
            clauses.append("al.entity_id = ? COLLATE NOCASE")
            params.append(record_id.strip())
        else:
            clauses.append("al.entity_id LIKE ? ESCAPE '\\'")
            params.append(_like(record_id.strip()))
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
        category: Optional[str] = Query(None, max_length=200, description="One or more, comma-separated"),
        result: Optional[str] = Query(None, max_length=30),
        entity_type: Optional[str] = Query(None, max_length=60),
        entity_id: Optional[str] = Query(None, max_length=120),
        sensor_id: Optional[str] = Query(None, max_length=60),
        date_from: Optional[date] = Query(None, description="First local day, YYYY-MM-DD"),
        date_to: Optional[date] = Query(None, description="Last local day, YYYY-MM-DD"),
        search: Optional[str] = Query(None, max_length=120),
        role: Optional[str] = Query(None, max_length=60),
        record_id: Optional[str] = Query(None, max_length=120, description="Part of the record's id"),
        record_exact: Optional[bool] = Query(None, description="Match the whole record id"),
        probe_id: Optional[str] = Query(None, max_length=60),
        sequence: Optional[int] = Query(None, ge=1, le=2**62),
) -> dict:
    """Every audit filter, shared by the list and the exports so they always match."""
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="Start date cannot be after end date.")
    return {
        "action": action, "user_id": user_id, "days": days, "module": module,
        "category": category, "result": result, "entity_type": entity_type,
        "entity_id": entity_id, "sensor_id": sensor_id, "date_from": date_from,
        "date_to": date_to, "search": search, "role": role, "record_id": record_id,
        "record_exact": record_exact if record_id else None, "probe_id": probe_id,
        "sequence": sequence,
    }


def export_filters(
        filters: dict = Depends(audit_filters),
        ids: Optional[str] = Query(None, max_length=10_000,
                                   description="Only these record ids, comma-separated"),
) -> dict:
    """The list filters, optionally narrowed to the rows the user selected."""
    chosen = _split(ids)
    if len(chosen) > MAX_SELECTED:
        raise HTTPException(status_code=422, detail=f"Select at most {MAX_SELECTED} records.")
    if not all(part.isascii() and part.isdigit() and len(part) < 19 for part in chosen):
        raise HTTPException(status_code=422, detail="Record ids must be whole numbers.")
    return {**filters, "ids": ",".join(chosen) or None}


def _describe(filters: dict) -> str:
    """`module=CALIBRATION, days=7` - the applied filters, for reports and the audit row."""
    used = [f"{key}={value}" for key, value in filters.items() if key != "ids" and value not in (None, "")]
    return ", ".join(used) if used else "none"


async def _page(db: aiosqlite.Connection, where: str, params: list, limit: int, offset: int,
                sort: str = "time") -> dict:
    total = (await (await db.execute(
        f"SELECT COUNT(*) FROM audit_logs al{where}", params)).fetchone())[0]
    cursor = await db.execute(
        f"{_SELECT}{where} ORDER BY {_ORDER[sort]} LIMIT ? OFFSET ?",
        [*params, limit, offset])
    return {
        "logs": [_to_dict(row) for row in await cursor.fetchall()],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def get_router(get_current_user_dependency=get_current_user) -> APIRouter:
    """Audit trail routes, mounted under /api (so: /api/audit/...).

    The parameter is kept for compatibility with the other routers; permissions are
    enforced with `deps.require_permission`.
    """
    router = APIRouter(prefix="/audit", tags=["audit"])
    # Administrators, and independent reviewers (the Auditor role) who manage nothing.
    view_everyone = require_permission("manage_users", "audit_trail_view_all")
    export_data = require_permission("export_data")
    print_reports = require_permission("print_reports")
    exports_running = 0

    @router.get("/all")
    async def get_all_audit_logs(
            limit: int = Query(50, ge=1, le=MAX_PAGE_SIZE),
            offset: int = Query(0, ge=0),
            sort: Literal["time", "sequence_asc", "sequence_desc"] = Query("time"),
            filters: dict = Depends(audit_filters),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(view_everyone),
    ):
        """Everyone's audit logs, newest first. `total` is the full match count for paging;
        `category_counts` counts every category under the other filters, for the tabs."""
        where, params = _filters(**filters)
        page = await _page(db, where, params, limit, offset, sort)
        where, params = _filters(**{**filters, "category": None})
        cursor = await db.execute(
            f"SELECT COALESCE(al.category, 'GENERAL'), COUNT(*) FROM audit_logs al{where} GROUP BY 1", params)
        page["category_counts"] = {row[0]: row[1] for row in await cursor.fetchall()}
        return page

    @router.get("/filters")
    async def get_filter_values(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(view_everyone),
    ):
        """The values present in the trail, for filter lists."""
        values = {}
        for key, name in (("module", "modules"), ("category", "categories"),
                          ("result", "results"), ("action", "actions"),
                          ("performed_by_role", "roles")):
            cursor = await db.execute(
                f"SELECT DISTINCT {key} FROM audit_logs WHERE {key} IS NOT NULL ORDER BY {key}")
            values[name] = [row[0] for row in await cursor.fetchall()]
        # Removed sensors and probes stay in the lists as long as the trail mentions them.
        for name, sql in (
                ("sensors", "SELECT sensor_id FROM sensors UNION SELECT sensor_id FROM audit_logs "
                            "WHERE COALESCE(sensor_id, '') <> '' ORDER BY 1"),
                ("probes", "SELECT probe_id FROM probes UNION SELECT entity_id FROM audit_logs "
                           "WHERE entity_type = 'probe' AND COALESCE(entity_id, '') <> '' ORDER BY 1")):
            values[name] = [row[0] for row in await (await db.execute(sql)).fetchall()]
        cursor = await db.execute(
            "SELECT al.user_id, COALESCE(u.username, MAX(al.performed_by_username)) AS username "
            "FROM audit_logs al LEFT JOIN users u ON u.id = al.user_id "
            "WHERE al.user_id IS NOT NULL GROUP BY al.user_id ORDER BY 2 COLLATE NOCASE")
        values["users"] = [{"id": row[0], "username": row[1]} for row in await cursor.fetchall()]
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

    async def _export(request: Request, db: aiosqlite.Connection, user: dict, filters: dict, max_rows: int,
                      *, extension: str, media_type: str, action: str,
                      build: Callable[[list, audit_export.Manifest], bytes]) -> Response:
        """Build one file, keep it in the file manager and record the export."""
        nonlocal exports_running
        if exports_running >= MAX_CONCURRENT_EXPORTS:
            raise HTTPException(status_code=429, detail="Other audit exports are still running. "
                                                        "Please try again shortly.")
        exports_running += 1
        try:
            where, params = _filters(**filters)
            total = (await (await db.execute(
                f"SELECT COUNT(*) FROM audit_logs al{where}", params)).fetchone())[0]
            if not total:
                raise HTTPException(status_code=404, detail="No audit records match the filters.")
            rows = list(await (await db.execute(
                f"{_SELECT}{where} ORDER BY {_ORDER['time']} LIMIT ?", [*params, max_rows])).fetchall())
            now = datetime.now()
            manifest = audit_export.Manifest(
                format="Print" if action == "audit_printed" else extension.upper(),
                exported_by=f"{user.get('full_name') or user.get('username')} ({user.get('username')})",
                exported_at=now.strftime("%Y-%m-%d %H:%M:%S"),
                filters=_describe(filters), selected_only=bool(filters.get("ids")),
                record_count=len(rows), omitted=max(0, total - len(rows)),
                fingerprint=audit_export.fingerprint(rows))
            # Building a file is slow; keep it off the event loop (and the sensor loop).
            content = await asyncio.to_thread(build, rows, manifest)
        finally:
            exports_running -= 1

        await files.register(
            db, content=content, base_name="audit_trail", extension=extension,
            category=files.AUDIT_EXPORT, report_type=f"audit_trail_{extension}", user=user,
            filters=manifest.filters)
        await AuditService.log_action(
            db=db, user_id=user["id"], action=action, entity_type="audit",
            new_value=f"records={len(rows)}; omitted={manifest.omitted}; format={manifest.format}; "
                      f"selected_only={manifest.selected_only}; fingerprint={manifest.fingerprint}; "
                      f"filters=[{manifest.filters}]",
            status="success", **client_info(request))
        return Response(content=content, media_type=media_type, headers={
            "Content-Disposition": f'attachment; filename="audit_trail_{now:%Y%m%d_%H%M%S}.{extension}"',
            "X-Record-Count": str(len(rows)),
            "X-Omitted-Count": str(manifest.omitted),
        })

    @router.get("/export")
    async def export_audit_csv(
            request: Request,
            filters: dict = Depends(export_filters),
            max_rows: int = Query(MAX_EXPORT_ROWS, ge=1, le=MAX_EXPORT_ROWS),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(view_everyone),
            _: dict = Depends(export_data),
    ):
        """Audit logs as a CSV file download (needs export_data)."""
        return await _export(request, db, current_user, filters, max_rows, extension="csv",
                             media_type="text/csv; charset=utf-8", action="audit_export",
                             build=audit_export.build_csv)

    @router.get("/export-xlsx")
    async def export_audit_xlsx(
            request: Request,
            filters: dict = Depends(export_filters),
            max_rows: int = Query(MAX_EXPORT_ROWS, ge=1, le=MAX_EXPORT_ROWS),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(view_everyone),
            _: dict = Depends(export_data),
    ):
        """Audit logs as an Excel workbook (needs export_data)."""
        return await _export(request, db, current_user, filters, max_rows, extension="xlsx",
                             media_type=audit_export.XLSX_MEDIA_TYPE, action="audit_export_xlsx",
                             build=audit_export.build_xlsx)

    @router.get("/export-pdf")
    async def export_audit_pdf(
            request: Request,
            filters: dict = Depends(export_filters),
            max_rows: int = Query(MAX_PDF_ROWS, ge=1, le=MAX_PDF_ROWS),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(view_everyone),
            _: dict = Depends(export_data),
    ):
        """Audit logs as a PDF download (needs export_data)."""
        return await _export(request, db, current_user, filters, max_rows, extension="pdf",
                             media_type="application/pdf", action="audit_export_pdf",
                             build=audit_export.build_pdf)

    @router.get("/print")
    async def print_audit(
            request: Request,
            filters: dict = Depends(export_filters),
            max_rows: int = Query(MAX_PDF_ROWS, ge=1, le=MAX_PDF_ROWS),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(view_everyone),
            _: dict = Depends(print_reports),
    ):
        """The PDF for the print dialog, recorded as a print (needs print_reports)."""
        return await _export(request, db, current_user, filters, max_rows, extension="pdf",
                             media_type="application/pdf", action="audit_printed",
                             build=audit_export.build_pdf)

    return router
