"""Password policy, history, expiry and lockout."""
import asyncio
from datetime import datetime, timedelta

import aiosqlite
import pytest

from app.infrastructure.database import Database
from app.services import account_security as security
from app.services.account_security import PasswordPolicy, PolicyError
from app.services.auth_service import AuthService


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "accounts.db"
    run(Database(db_path=path).init_database())
    return path


async def _connect(path):
    conn = await aiosqlite.connect(path)
    conn.row_factory = aiosqlite.Row
    return conn


async def _admin(db):
    return await (await db.execute("SELECT * FROM users WHERE username = 'admin'")).fetchone()


@pytest.mark.parametrize("password,fragment", [
    ("Ab1!", "at least 8"),
    ("lowercase1!", "uppercase"),
    ("UPPERCASE1!", "lowercase"),
    ("NoDigits!!", "number"),
    ("NoSpecial11", "special"),
    ("        ", "only spaces"),
])
def test_complexity_rules(password, fragment):
    assert fragment in security.complexity_problem(password, PasswordPolicy())


def test_complexity_accepts_and_can_be_relaxed():
    assert security.complexity_problem("Str0ng!Pass", PasswordPolicy()) is None
    relaxed = PasswordPolicy(password_require_special=False, password_require_uppercase=False)
    assert security.complexity_problem("plainpass1", relaxed) is None


def test_policy_is_stored_validated_and_reports_changes(db_path):
    async def scenario():
        db = await _connect(db_path)
        try:
            assert (await security.load_policy(db)) == PasswordPolicy()
            changed = await security.update_policy(
                db, {"password_history_count": 5, "lock_attempt_threshold": "3",
                     "password_min_length": 8}, updated_by=1)
            assert changed == {"password_history_count": (3, 5), "lock_attempt_threshold": (5, 3)}
            policy = await security.load_policy(db)
            assert policy.password_history_count == 5 and policy.lock_attempt_threshold == 3
            for bad in ({"password_min_length": 4}, {"nonsense": 1},
                        {"password_require_digit": "maybe"},
                        {"password_expiry_days": 5, "password_expiry_warning_days": 9}):
                with pytest.raises(PolicyError):
                    await security.update_policy(db, bad, updated_by=1)
        finally:
            await db.close()
    run(scenario())


def test_history_blocks_reuse_and_temporary_passwords_expire(db_path):
    async def scenario():
        db = await _connect(db_path)
        try:
            admin = await _admin(db)
            await security.set_password(db, admin["id"], "First#Pass1", set_by=admin["id"], temporary=False)
            await security.set_password(db, admin["id"], "Second#Pass2", set_by=admin["id"], temporary=False)
            with pytest.raises(PolicyError, match="cannot reuse"):
                await security.set_password(db, admin["id"], "First#Pass1", set_by=admin["id"],
                                            temporary=False)
            with pytest.raises(PolicyError, match="uppercase"):
                await security.set_password(db, admin["id"], "weak#pass1", set_by=admin["id"],
                                            temporary=False)

            row = await _admin(db)
            assert not row["must_change_password"] and row["temp_password_expires_at"] is None
            policy = PasswordPolicy()
            assert security.password_state(row, policy).expires_in_days in (364, 365)

            await security.set_password(db, admin["id"], "Temp#Pass33", set_by=None, temporary=True)
            row = await _admin(db)
            state = security.password_state(row, policy)
            assert state.change_required and not state.temporary_expired
            later = datetime.now() + timedelta(hours=25)
            assert security.password_state(row, policy, now=later).temporary_expired
            assert await AuthService.verify_password_async("Temp#Pass33", row["password_hash"])
        finally:
            await db.close()
    run(scenario())


def test_expiry_warning_and_expired_state():
    policy = PasswordPolicy()
    now = datetime(2026, 6, 1, 12, 0)
    user = {"must_change_password": 0, "temp_password_expires_at": None,
            "password_expires_at": "2026-06-04 12:00:00.000"}
    state = security.password_state(user, policy, now=now)
    assert not state.expired and state.expires_in_days == 3 and "3 day" in state.warning
    state = security.password_state(user, policy, now=now + timedelta(days=4))
    assert state.expired and state.change_required
    far = dict(user, password_expires_at="2027-06-01 12:00:00.000")
    assert security.password_state(far, policy, now=now).warning is None


def test_minimum_age_applies_only_when_asked(db_path):
    async def scenario():
        db = await _connect(db_path)
        try:
            admin = await _admin(db)
            policy = PasswordPolicy(password_minimum_age_days=2)
            await security.set_password(db, admin["id"], "First#Pass1", set_by=1, temporary=False,
                                        policy=policy)
            with pytest.raises(PolicyError, match="minimum password age"):
                await security.set_password(db, admin["id"], "Second#Pass2", set_by=1, temporary=False,
                                            policy=policy, enforce_minimum_age=True)
            await security.set_password(db, admin["id"], "Second#Pass2", set_by=1, temporary=True,
                                        policy=policy)   # an administrator reset is not held back
        finally:
            await db.close()
    run(scenario())


def test_lockout_counts_locks_and_unlocks(db_path):
    async def scenario():
        db = await _connect(db_path)
        try:
            policy = PasswordPolicy(lock_attempt_threshold=3, lockout_duration_minutes=10)
            for expected in (1, 2):
                attempts, until = await security.register_failed_login(db, await _admin(db), policy)
                assert (attempts, until) == (expected, None)
            attempts, until = await security.register_failed_login(db, await _admin(db), policy)
            assert attempts == 3 and until
            row = await _admin(db)
            assert security.is_locked(row, policy) and not security.lock_has_lapsed(row, policy)

            after = datetime.now() + timedelta(minutes=11)
            assert security.lock_has_lapsed(row, policy, now=after)
            manual_only = PasswordPolicy(automatic_unlock_enabled=False)
            assert security.is_locked(row, manual_only, now=after)     # stays locked until an admin acts

            await security.clear_lock(db, row, "Identity confirmed by phone", performed_by=row["id"])
            row = await _admin(db)
            assert not security.is_locked(row, policy) and row["failed_login_attempts"] == 0
            events = await (await db.execute(
                "SELECT event_type, attempt_count, reason FROM account_lock_events ORDER BY id")).fetchall()
            assert [tuple(e) for e in events] == [
                ("LOCKED", 3, "Too many failed login attempts"),
                ("UNLOCKED", 3, "Identity confirmed by phone")]
        finally:
            await db.close()
    run(scenario())


def test_failed_attempts_outside_the_window_start_again(db_path):
    async def scenario():
        db = await _connect(db_path)
        try:
            policy = PasswordPolicy(lock_attempt_threshold=3, failed_attempt_monitoring_minutes=15)
            await security.register_failed_login(db, await _admin(db), policy)
            await security.register_failed_login(db, await _admin(db), policy)
            old = (datetime.now() - timedelta(minutes=20)).isoformat(sep=" ", timespec="milliseconds")
            await db.execute("UPDATE users SET failed_login_window_started_at = ?", (old,))
            attempts, until = await security.register_failed_login(db, await _admin(db), policy)
            assert (attempts, until) == (1, None)
        finally:
            await db.close()
    run(scenario())
