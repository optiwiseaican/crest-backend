"""The audit trail writer.

Every row is append-only (database triggers refuse UPDATE and DELETE) and carries the
SHA-256 of its own content plus the hash of the row before it, so a removed, inserted
or altered row breaks the chain and is found by `verify_integrity`.

Writing a row together with the change it describes:

    await db.execute("UPDATE ...")            # the change, NOT committed yet
    await AuditService.log_action(db, ...)    # commits both, or raises and neither is kept

`log_action` commits by default. If it raises, nothing it wrote is kept and the caller's
uncommitted work is rolled back when the connection is returned to the pool.
"""
import contextvars
import logging
from typing import Any, Dict, Mapping, Optional, Tuple

import aiosqlite

from . import audit_policies as policy
from .audit_policies import ReasonError  # re-exported for callers

logger = logging.getLogger(__name__)

__all__ = ["AuditService", "ReasonError", "set_request_context", "request_context"]

# Who is calling, filled in once per request by `deps.get_current_user` so that every
# audit row gets the caller's address and session without each route passing them.
_request_context: contextvars.ContextVar[Dict[str, Any]] = contextvars.ContextVar(
    "audit_request_context", default={})

_clock = policy.TrustedClock()

_INSERT_COLUMNS = (
    "timestamp", "timestamp_utc", "user_id", "performed_by_username", "performed_by_name",
    "performed_by_role", "module", "category", "action", "entity_type", "entity_id",
    "old_value", "new_value", "reason", "result", "status", "error_message", "ip_address",
    "user_agent", "session_id", "sensor_id", "event_id", "change_set", "time_source",
    "clock_integrity", "previous_hash", "record_hash",
)
_INSERT_SQL = (
    f"INSERT INTO audit_logs ({', '.join(_INSERT_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in _INSERT_COLUMNS)})"
)
VERIFY_COLUMNS = ("id", "record_hash") + policy.HASHED_FIELDS


def set_request_context(**values: Any) -> None:
    """Merge caller details (ip_address, user_agent, session_id) into this request's context."""
    current = dict(_request_context.get())
    current.update({k: v for k, v in values.items() if v})
    _request_context.set(current)


def request_context() -> Dict[str, Any]:
    return dict(_request_context.get())


def _clean(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value)
    return text if text != "" else None


class AuditService:
    @staticmethod
    async def log_action(
        db: aiosqlite.Connection,
        action: str,
        entity_type: Optional[str] = None,
        entity_id: Optional[str] = None,
        user_id: Optional[int] = None,
        old_value: Optional[str] = None,
        new_value: Optional[str] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
        status: str = "success",
        error_message: Optional[str] = None,
        best_effort: bool = False,
        *,
        reason: Optional[str] = None,
        require_reason: bool = False,
        module: Optional[str] = None,
        result: Optional[str] = None,
        sensor_id: Optional[str] = None,
        session_id: Optional[str] = None,
        event_id: Optional[str] = None,
        changes: Optional[Mapping[str, Tuple[Any, Any]]] = None,
        unit: Optional[str] = None,
        actor: Optional[Mapping[str, Any]] = None,
        commit: bool = True,
    ) -> int:
        """Append one audit-trail row. Returns its id (the audit sequence number).

        A failure to write the audit trail is an error the caller must see, so it is
        raised. Pass `best_effort=True` only where the audited action has already
        happened and must not be reported as failed (the failure is then logged and
        -1 is returned).

        - `reason` / `require_reason`: with `require_reason=True` a reason of 10-500
          characters is mandatory (`ReasonError` otherwise, raised even if best_effort).
        - `changes`: `{field: (old, new)}` for a field-level change set. Without it the
          old/new strings are read as `field=value; field=value`.
        - `event_id`: idempotency key. A second row with the same id is not written and
          the id of the first is returned.
        - `actor`: `{"username", "full_name", "role"}` when the person is not `user_id`
          (or to save the lookup).
        - `commit=False`: leave the transaction open for the caller to commit.
        """
        if reason is None:
            reason = _request_context.get().get("reason")
        if require_reason:
            reason = policy.validate_reason(reason)
        elif reason is not None:
            reason = reason.strip()[:policy.REASON_MAX_LENGTH] or None

        started_transaction = False
        try:
            # Hold the write lock while the last hash is read and the new row is added,
            # so two requests can never chain onto the same previous row.
            if not db.in_transaction:
                await db.execute("BEGIN IMMEDIATE")
                started_transaction = True

            if event_id:
                existing = await (await db.execute(
                    "SELECT id FROM audit_logs WHERE event_id = ?", (event_id,))).fetchone()
                if existing:
                    if commit:
                        await db.commit()
                    return existing[0]

            context = _request_context.get()
            row = await AuditService._build_row(
                db,
                action=action, entity_type=entity_type, entity_id=entity_id, user_id=user_id,
                old_value=old_value, new_value=new_value,
                ip_address=ip_address or context.get("ip_address"),
                user_agent=user_agent or context.get("user_agent"),
                status=status, error_message=error_message, reason=reason, module=module,
                result=result, sensor_id=sensor_id,
                session_id=session_id or context.get("session_id"),
                event_id=event_id, changes=changes, unit=unit, actor=actor,
            )
            cursor = await db.execute(_INSERT_SQL, tuple(row[c] for c in _INSERT_COLUMNS))
            row_id = cursor.lastrowid
            if commit:
                await db.commit()
            return row_id
        except Exception:
            logger.exception("Failed to write audit log for action '%s' (user %s)", action, user_id)
            if best_effort or started_transaction:
                try:
                    await db.rollback()
                except Exception:
                    pass
            if best_effort:
                return -1
            raise

    @staticmethod
    async def _build_row(db: aiosqlite.Connection, *, action, entity_type, entity_id, user_id,
                         old_value, new_value, ip_address, user_agent, status, error_message,
                         reason, module, result, sensor_id, session_id, event_id, changes,
                         unit, actor) -> Dict[str, Any]:
        if actor is None and user_id is not None:
            found = await (await db.execute(
                "SELECT username, full_name, role FROM users WHERE id = ?", (user_id,))).fetchone()
            actor = {"username": found[0], "full_name": found[1], "role": found[2]} if found else {}
        actor = actor or {}
        if user_id is None and not actor:
            actor = {"username": "SYSTEM", "full_name": "System", "role": "SYSTEM"}

        old_value = policy.redact(_clean(old_value))
        new_value = policy.redact(_clean(new_value))
        resolved_module = policy.module_for(action, entity_type, module)

        if sensor_id is None and (entity_type or "").lower() == "sensor":
            sensor_id = entity_id

        reading = _clock.now()
        last = await (await db.execute(
            "SELECT timestamp_utc, record_hash FROM audit_logs ORDER BY id DESC LIMIT 1")).fetchone()
        timestamp_utc = policy.format_utc(reading.utc)
        timestamp_local = policy.format_local(reading.utc)
        time_source = reading.time_source
        if last and last[0] and timestamp_utc < last[0]:
            # The clock went backwards: keep the trail in order and say so.
            time_source = f"{time_source};CHRONOLOGY_ADJUSTED(resolved={timestamp_utc})"
            timestamp_utc = last[0]

        row: Dict[str, Any] = {
            "timestamp": timestamp_local,
            "timestamp_utc": timestamp_utc,
            "user_id": user_id,
            "performed_by_username": _clean(actor.get("username")),
            "performed_by_name": _clean(actor.get("full_name")),
            "performed_by_role": _clean(actor.get("role")),
            "module": resolved_module,
            "category": policy.category_for(resolved_module, action),
            "action": action,
            "entity_type": _clean(entity_type),
            "entity_id": policy.redact(_clean(entity_id)),
            "old_value": old_value,
            "new_value": new_value,
            "reason": policy.redact(_clean(reason)),
            "result": policy.normalize_result(status, action, result),
            "status": status,
            "error_message": policy.redact(_clean(error_message)),
            "ip_address": _clean(ip_address),
            "user_agent": _clean(user_agent),
            "session_id": _clean(session_id),
            "sensor_id": _clean(sensor_id),
            "event_id": _clean(event_id),
            "change_set": policy.encode_change_set(
                policy.build_change_set(old_value, new_value, changes, unit)) or None,
            "time_source": time_source,
            "clock_integrity": reading.integrity,
            "previous_hash": (last[1] if last and last[1] else policy.GENESIS),
        }
        row["record_hash"] = policy.record_hash(row)
        return row

    @staticmethod
    async def verify_integrity(db: aiosqlite.Connection, batch_size: int = 2000) -> policy.ChainVerification:
        """Walk the whole trail and check every row against the hash chain."""
        columns = ", ".join(VERIFY_COLUMNS)
        previous = policy.GENESIS
        total = 0
        first_id = last_id = None
        after = 0
        while True:
            cursor = await db.execute(
                f"SELECT {columns} FROM audit_logs WHERE id > ? ORDER BY id LIMIT ?", (after, batch_size))
            rows = await cursor.fetchall()
            if not rows:
                break
            check = policy.verify_chain(rows, previous)
            total += check.verified_records
            if first_id is None:
                first_id = check.first_id
            if not check.valid:
                return policy.ChainVerification(
                    False, total, first_id, check.last_id or last_id, check.failed_record_id, check.reason)
            last_id = check.last_id
            previous = rows[-1]["record_hash"]
            after = rows[-1]["id"]
        return policy.ChainVerification(True, total, first_id, last_id)
