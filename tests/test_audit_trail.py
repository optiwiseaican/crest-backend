"""Audit trail: reason policy, redaction, change sets, hash chain, triggers, migration."""
import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import aiosqlite
import pytest

from app.infrastructure.database import Database
from app.services import audit_policies as policy
from app.services.audit_service import AuditService, ReasonError, set_request_context


def run(coro):
    return asyncio.run(coro)


# -- reason for change --------------------------------------------------------

@pytest.mark.parametrize("text", [None, "", "   "])
def test_reason_required(text):
    with pytest.raises(ReasonError, match="required"):
        policy.validate_reason(text)


def test_reason_length_limits():
    with pytest.raises(ReasonError, match="at least 10"):
        policy.validate_reason("too short")
    with pytest.raises(ReasonError, match="cannot exceed 500"):
        policy.validate_reason("x" * 501)
    assert policy.validate_reason("  ten chars!  ") == "ten chars!"
    assert len(policy.validate_reason("x" * 500)) == 500


# -- redaction ----------------------------------------------------------------

@pytest.mark.parametrize("text,secret", [
    ("username=bob; password=Hunter2!", "Hunter2!"),
    ('{"user": "bob", "password": "Hunter2!"}', "Hunter2!"),
    ("Authorization: Bearer abc.def.ghi", "abc.def.ghi"),
    ("link?token=abc123&x=1", "abc123"),
    ("temporary_password: Zx9$kk", "Zx9$kk"),
])
def test_redact_removes_secrets(text, secret):
    cleaned = policy.redact(text)
    assert secret not in cleaned and policy.REDACTED in cleaned


def test_redact_leaves_ordinary_text():
    text = "friendly_name=Tank 3; capture_timer=45"
    assert policy.redact(text) == text
    assert policy.redact(None) is None


# -- module / result ----------------------------------------------------------

def test_module_and_category():
    assert policy.module_for("login_failed", "user") == "AUTHENTICATION"
    assert policy.module_for("user_create", "user") == "USER_MANAGEMENT"
    assert policy.module_for("sensor_rename", "sensor") == "DEVICE_MANAGEMENT"
    assert policy.module_for("anything", "weird") == "GENERAL"
    assert policy.module_for("x", "user", module="backup_restore") == "BACKUP_RESTORE"
    assert policy.category_for("CALIBRATION", "calibration_export_pdf") == "REPORT_PRINT_EXPORT"
    assert policy.category_for("CALIBRATION", "calibration_start") == "CALIBRATION"


def test_result_cannot_hide_a_denial():
    assert policy.normalize_result("success", "login") == "SUCCESS"
    assert policy.normalize_result("failed", "login_failed") == "FAILED"
    assert policy.normalize_result("success", "permission_denied") == "DENIED"
    assert policy.normalize_result("success", "login_blocked") == "BLOCKED"
    assert policy.normalize_result("success", "calibration_cancel") == "CANCELLED"


# -- change set ---------------------------------------------------------------

def test_change_set_from_pairs_lists_only_changed_fields():
    changes = policy.build_change_set("min=6.0; max=8.0; enabled=1", "min=6.5; max=8.0; enabled=1")
    assert changes == [{"field": "min", "old": "6.0", "new": "6.5"}]


def test_change_set_free_text_and_explicit():
    assert policy.build_change_set("Tank A", "Tank B") == [
        {"field": "value", "old": "Tank A", "new": "Tank B"}]
    assert policy.build_change_set(None, None) == []
    explicit = policy.build_change_set(None, None, changes={"ph": (7.0, 7.02), "same": (1, 1)}, unit="pH")
    assert explicit == [{"field": "ph", "old": "7.0", "new": "7.02", "unit": "pH"}]


# -- clock --------------------------------------------------------------------

class FakeTime:
    def __init__(self):
        self.wall = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.mono = 100.0

    def advance(self, seconds, wall_jump=0):
        self.mono += seconds
        self.wall += timedelta(seconds=seconds + wall_jump)


def test_trusted_clock_flags_clock_changes():
    t = FakeTime()
    clock = policy.TrustedClock(wall=lambda: t.wall, monotonic=lambda: t.mono)
    assert clock.now().integrity == "OK"
    t.advance(60)
    assert clock.now().integrity == "OK"
    t.advance(10, wall_jump=-6 * 60)                     # clock put back 6 minutes
    reading = clock.now()
    assert reading.integrity == "WARNING" and reading.time_source == "MONOTONIC_UTC"
    assert reading.utc > t.wall                          # the untampered time is recorded
    t.advance(10, wall_jump=3600)                        # clock moved an hour
    reading = clock.now()
    assert reading.integrity == "CRITICAL" and reading.time_source == "SYSTEM_UTC_REANCHORED"
    t.advance(10)
    assert clock.now().integrity == "OK"                 # re-anchored


# -- database -----------------------------------------------------------------

@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "audit.db"
    run(Database(db_path=path).init_database())
    return path


async def _connect(path) -> aiosqlite.Connection:
    conn = await aiosqlite.connect(path)
    conn.row_factory = aiosqlite.Row
    return conn


def test_rows_are_chained_and_verify(db_path):
    async def scenario():
        db = await _connect(db_path)
        try:
            admin = (await (await db.execute("SELECT id FROM users WHERE username='admin'")).fetchone())[0]
            first = await AuditService.log_action(db, "login", "user", user_id=admin)
            second = await AuditService.log_action(
                db, "sensor_rename", "sensor", entity_id="PH-001", user_id=admin,
                old_value="Tank A", new_value="Tank B", reason="Renamed after tank swap")
            rows = await (await db.execute(
                "SELECT * FROM audit_logs WHERE id IN (?, ?) ORDER BY id", (first, second))).fetchall()
            assert rows[1]["previous_hash"] == rows[0]["record_hash"]
            assert rows[0]["performed_by_username"] == "admin"
            assert rows[0]["module"] == "AUTHENTICATION" and rows[0]["result"] == "SUCCESS"
            assert rows[1]["sensor_id"] == "PH-001" and rows[1]["reason"] == "Renamed after tank swap"
            assert rows[1]["timestamp_utc"] and rows[1]["clock_integrity"] == "OK"
            assert '"field":"value"' in rows[1]["change_set"]
            check = await AuditService.verify_integrity(db)
            assert check.valid and check.verified_records >= 2
        finally:
            await db.close()
    run(scenario())


def test_update_and_delete_are_refused(db_path):
    async def scenario():
        db = await _connect(db_path)
        try:
            row_id = await AuditService.log_action(db, "login", "user")
            for sql in ("UPDATE audit_logs SET action = 'x' WHERE id = ?",
                        "DELETE FROM audit_logs WHERE id = ?"):
                with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                    await db.execute(sql, (row_id,))
                await db.rollback()
            assert (await AuditService.verify_integrity(db)).valid
        finally:
            await db.close()
    run(scenario())


def test_tampering_is_detected(db_path):
    async def scenario():
        db = await _connect(db_path)
        try:
            ids = [await AuditService.log_action(db, f"event_{i}", "system") for i in range(4)]
            # Someone with file access removes the triggers and edits a row.
            await db.execute("DROP TRIGGER prevent_audit_logs_update")
            await db.execute("DROP TRIGGER prevent_audit_logs_delete")
            await db.execute("UPDATE audit_logs SET new_value = 'forged' WHERE id = ?", (ids[1],))
            await db.commit()
            check = await AuditService.verify_integrity(db)
            assert not check.valid and check.failed_record_id == ids[1]
            assert "modified" in check.reason

            await db.execute("UPDATE audit_logs SET new_value = NULL WHERE id = ?", (ids[1],))
            await db.execute("DELETE FROM audit_logs WHERE id = ?", (ids[2],))
            await db.commit()
            check = await AuditService.verify_integrity(db)
            assert not check.valid and check.failed_record_id == ids[3]
            assert "removed" in check.reason
        finally:
            await db.close()
    run(scenario())


def test_reason_enforced_and_secrets_never_stored(db_path):
    async def scenario():
        db = await _connect(db_path)
        try:
            with pytest.raises(ReasonError):
                await AuditService.log_action(db, "user_update", "user", require_reason=True, reason="short")
            with pytest.raises(ReasonError):   # not even best_effort skips a required reason
                await AuditService.log_action(db, "user_update", "user", require_reason=True,
                                              best_effort=True)
            row_id = await AuditService.log_action(
                db, "password_reset", "user", new_value="password=Secret#123; must_change=1",
                require_reason=True, reason="User forgot the password")
            row = await (await db.execute("SELECT * FROM audit_logs WHERE id = ?", (row_id,))).fetchone()
            assert "Secret#123" not in (row["new_value"] + row["change_set"])
        finally:
            await db.close()
    run(scenario())


def test_event_id_is_idempotent_and_context_is_used(db_path):
    async def scenario():
        db = await _connect(db_path)
        try:
            set_request_context(ip_address="10.0.0.9", user_agent="pytest", session_id="abc123")
            first = await AuditService.log_action(db, "alarm_triggered", "alert", event_id="ALM-1:TRIGGERED")
            again = await AuditService.log_action(db, "alarm_triggered", "alert", event_id="ALM-1:TRIGGERED")
            assert first == again
            row = await (await db.execute("SELECT * FROM audit_logs WHERE id = ?", (first,))).fetchone()
            assert (row["ip_address"], row["session_id"]) == ("10.0.0.9", "abc123")
            assert row["performed_by_username"] == "SYSTEM"
        finally:
            await db.close()
    run(scenario())


def test_audit_row_and_change_commit_or_fail_together(db_path):
    async def scenario():
        db = await _connect(db_path)
        try:
            await db.execute("UPDATE users SET full_name = 'Changed' WHERE username = 'admin'")
            with pytest.raises(ReasonError):
                await AuditService.log_action(db, "user_update", "user", require_reason=True)
            await db.rollback()   # what returning the connection to the pool does
            name = (await (await db.execute(
                "SELECT full_name FROM users WHERE username = 'admin'")).fetchone())[0]
            assert name != "Changed"

            await db.execute("UPDATE users SET full_name = 'Changed' WHERE username = 'admin'")
            await AuditService.log_action(db, "user_update", "user", require_reason=True,
                                          reason="Corrected the display name")
            assert not db.in_transaction
        finally:
            await db.close()
    run(scenario())


def test_concurrent_writers_keep_one_chain(db_path):
    async def scenario():
        async def writer(n):
            db = await _connect(db_path)
            await db.execute("PRAGMA busy_timeout = 5000")
            try:
                for i in range(10):
                    await AuditService.log_action(db, f"w{n}_{i}", "system")
            finally:
                await db.close()
        await asyncio.gather(*(writer(n) for n in range(4)))
        db = await _connect(db_path)
        try:
            check = await AuditService.verify_integrity(db, batch_size=7)
            assert check.valid and check.verified_records >= 40
        finally:
            await db.close()
    run(scenario())


def test_migration_seals_rows_written_by_older_versions(tmp_path):
    path = tmp_path / "old.db"
    run(Database(db_path=path).init_database())
    raw = sqlite3.connect(path)
    # Rewind to schema version 5: no triggers, no chain, three old-style rows.
    raw.executescript("""
        DROP TRIGGER prevent_audit_logs_update;
        DROP TRIGGER prevent_audit_logs_delete;
        DROP INDEX idx_audit_previous_hash;
        DELETE FROM audit_logs;
        DELETE FROM schema_migrations WHERE version = 6;
        INSERT INTO audit_logs (timestamp, user_id, action, entity_type, status)
            VALUES ('2026-01-05 10:00:00.000', 1, 'login', 'user', 'success'),
                   ('2026-01-05 10:05:00.000', NULL, 'login_failed', 'user', 'failed'),
                   ('2026-01-05 10:06:00.000', 1, 'sensor_rename', 'sensor', 'success');
    """)
    raw.commit()
    raw.close()

    run(Database(db_path=path).init_database())

    async def scenario():
        db = await _connect(path)
        try:
            rows = await (await db.execute("SELECT * FROM audit_logs ORDER BY id")).fetchall()
            assert [r["module"] for r in rows] == ["AUTHENTICATION", "AUTHENTICATION", "DEVICE_MANAGEMENT"]
            assert rows[0]["previous_hash"] == policy.GENESIS
            assert rows[1]["result"] == "FAILED" and rows[1]["performed_by_username"] == "SYSTEM"
            assert all(r["time_source"] == "LEGACY_LOCAL" and r["timestamp_utc"] for r in rows)
            assert (await AuditService.verify_integrity(db)).valid
            with pytest.raises(sqlite3.IntegrityError):
                await db.execute("DELETE FROM audit_logs")
        finally:
            await db.close()
    run(scenario())


def test_denied_actions_are_recorded_and_escalated(db_path):
    from types import SimpleNamespace
    from app.deps import record_denied_access

    async def scenario():
        db = await _connect(db_path)
        try:
            admin = (await (await db.execute("SELECT id FROM users WHERE username='admin'")).fetchone())[0]
            request = SimpleNamespace(method="DELETE", url=SimpleNamespace(path="/api/logs/temporary"))
            for _ in range(3):
                await record_denied_access(db, {"id": admin}, request, ("delete_logs",))
            rows = await (await db.execute(
                "SELECT action, result, module, entity_id, new_value FROM audit_logs "
                "WHERE module = 'SECURITY' ORDER BY id")).fetchall()
            assert [r["action"] for r in rows] == [
                "permission_denied", "permission_denied", "unauthorized_access_escalated"]
            assert {r["result"] for r in rows} == {"DENIED"}
            assert rows[0]["entity_id"] == "DELETE /api/logs/temporary"
            assert "required=delete_logs" in rows[2]["new_value"]
        finally:
            await db.close()
    run(scenario())
