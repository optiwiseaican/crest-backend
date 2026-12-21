"""Electronic signatures: workflow order, who may sign, immutability."""
import asyncio
import sqlite3

import aiosqlite
import pytest

from app.infrastructure.database import Database
from app.services import esignature_service as esign
from app.services.audit_service import AuditService
from app.services.auth_service import AuthService
from app.services.esignature_service import (
    APPROVED_BY, PREPARED_BY, REJECTED_BY, REVIEWED_BY, ESignatureService, RecordType, SignatureError,
)

PASSWORD = "Sign#Pass1"
RECORDS = {"DOC-1": {"ok_to_approve": True}, "DOC-2": {"ok_to_approve": False}}


async def _load(db, record_id):
    return RECORDS.get(record_id)


def _check(record, meaning):
    if meaning == APPROVED_BY and not record["ok_to_approve"]:
        return "Only passing records can be approved."
    return None


esign.register_record_type(RecordType(key="test_doc", label="Test document", load=_load, check=_check))


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def env(tmp_path):
    """A database with three administrators (alice, bob, carol) and a viewer (victor)."""
    path = tmp_path / "esign.db"
    run(Database(db_path=path).init_database())

    async def seed():
        db = await aiosqlite.connect(path)
        db.row_factory = aiosqlite.Row
        hashed = await AuthService.hash_password_async(PASSWORD)
        users = {}
        for name, role in (("alice", "admin"), ("bob", "admin"), ("carol", "admin"), ("victor", "viewer")):
            role_id = (await (await db.execute("SELECT id FROM roles WHERE name = ?", (role,))).fetchone())[0]
            cursor = await db.execute(
                "INSERT INTO users (username, email, password_hash, role, role_id, full_name, is_active) "
                "VALUES (?, ?, ?, ?, ?, ?, 1)", (name, f"{name}@example.com", hashed, role, role_id, name.title()))
            users[name] = {"id": cursor.lastrowid, "username": name}
        await db.commit()
        await db.close()
        return users

    return path, run(seed())


async def _sign(path, user, meaning, record_id="DOC-1", password=PASSWORD, identifier=None, remarks=None):
    db = await aiosqlite.connect(path)
    db.row_factory = aiosqlite.Row
    try:
        return await ESignatureService.sign(
            db, current_user=user, identifier=identifier or user["username"], password=password,
            meaning=meaning, record_type="test_doc", record_id=record_id, remarks=remarks)
    finally:
        await db.close()


def test_full_workflow_then_locked(env):
    path, users = env

    async def scenario():
        assert (await _sign(path, users["alice"], PREPARED_BY))["stage"] == "PREPARED"
        assert (await _sign(path, users["bob"], REVIEWED_BY))["stage"] == "REVIEWED"
        result = await _sign(path, users["carol"], APPROVED_BY)
        assert result["stage"] == "APPROVED" and result["locked"]
        assert [s["meaning_label"] for s in result["signatures"]] == [
            "Prepared By", "Checked/Reviewed By", "Approved By"]
        assert result["allowed_meanings"] == []
        with pytest.raises(SignatureError, match="locked"):
            await _sign(path, users["bob"], REJECTED_BY, remarks="Too late to reject this")

        db = await aiosqlite.connect(path)
        db.row_factory = aiosqlite.Row
        try:
            actions = [r["action"] for r in await (await db.execute(
                "SELECT action FROM audit_logs WHERE module = 'ELECTRONIC_SIGNATURE' ORDER BY id")).fetchall()]
            assert actions == ["e_sign_applied"] * 3 + ["e_sign_failed"]
            assert (await AuditService.verify_integrity(db)).valid
            for sql in ("UPDATE electronic_signatures SET meaning = 'x'", "DELETE FROM electronic_signatures"):
                with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                    await db.execute(sql)
                await db.rollback()
        finally:
            await db.close()
    run(scenario())


def test_stages_cannot_be_skipped(env):
    path, users = env

    async def scenario():
        for meaning in (REVIEWED_BY, APPROVED_BY, REJECTED_BY):
            with pytest.raises(SignatureError) as info:
                await _sign(path, users["alice"], meaning, remarks="Trying to skip a stage")
            assert info.value.status_code == 409
        await _sign(path, users["alice"], PREPARED_BY)
        with pytest.raises(SignatureError, match="needs it to be Reviewed"):
            await _sign(path, users["bob"], APPROVED_BY)
    run(scenario())


def test_same_person_cannot_sign_two_stages_unless_allowed(env):
    path, users = env

    async def scenario():
        await _sign(path, users["alice"], PREPARED_BY)
        with pytest.raises(SignatureError, match="same person") as info:
            await _sign(path, users["alice"], REVIEWED_BY)
        assert info.value.unauthorized

        db = await aiosqlite.connect(path)
        await db.execute("INSERT INTO system_settings (key, value) VALUES (?, 'true')",
                         (esign.ALLOW_SAME_USER_SETTING,))
        await db.commit()
        await db.close()
        assert (await _sign(path, users["alice"], REVIEWED_BY))["stage"] == "REVIEWED"
    run(scenario())


def test_wrong_password_other_account_and_missing_permission(env):
    path, users = env

    async def scenario():
        with pytest.raises(SignatureError, match="Incorrect password") as info:
            await _sign(path, users["alice"], PREPARED_BY, password="nope")
        assert info.value.status_code == 400
        with pytest.raises(SignatureError, match="on behalf of another account") as info:
            await _sign(path, users["alice"], PREPARED_BY, identifier="bob")
        assert info.value.unauthorized
        with pytest.raises(SignatureError, match="not authorised") as info:
            await _sign(path, users["victor"], PREPARED_BY)
        assert info.value.status_code == 403
        # The e-mail address is accepted as the identifier.
        assert (await _sign(path, users["alice"], PREPARED_BY, identifier="ALICE@example.com"))["stage"] == "PREPARED"

        db = await aiosqlite.connect(path)
        db.row_factory = aiosqlite.Row
        try:
            failed = await (await db.execute(
                "SELECT outcome_status, authentication_result FROM electronic_signatures "
                "WHERE outcome_status LIKE 'FAILED%' ORDER BY id")).fetchall()
            assert [tuple(r) for r in failed] == [
                ("FAILED_PREPARED", "FAILED"), ("FAILED_PREPARED", "FAILED"), ("FAILED_PREPARED", "SUCCESS")]
            attempts = (await (await db.execute(
                "SELECT failed_login_attempts FROM users WHERE username = 'alice'")).fetchone())[0]
            assert attempts == 1     # the wrong password counted towards the lockout
            actions = [r[0] for r in await (await db.execute(
                "SELECT action FROM audit_logs WHERE module = 'ELECTRONIC_SIGNATURE' ORDER BY id")).fetchall()]
            assert actions == ["e_sign_failed", "e_sign_unauthorized_attempt",
                               "e_sign_unauthorized_attempt", "e_sign_applied"]
        finally:
            await db.close()
    run(scenario())


def test_rejection_needs_remarks_and_returns_the_record(env):
    path, users = env

    async def scenario():
        await _sign(path, users["alice"], PREPARED_BY)
        with pytest.raises(SignatureError, match="Rejection reason is mandatory"):
            await _sign(path, users["bob"], REJECTED_BY)
        result = await _sign(path, users["bob"], REJECTED_BY, remarks="Buffer lot number is missing")
        assert (result["stage"], result["effective_stage"]) == ("REJECTED", "PENDING")
        assert result["signatures"][-1]["remarks"] == "Buffer lot number is missing"

        # Rejected at review: it must be prepared again, and the earlier pass no longer counts.
        with pytest.raises(SignatureError):
            await _sign(path, users["carol"], REVIEWED_BY)
        await _sign(path, users["bob"], PREPARED_BY)
        await _sign(path, users["alice"], REVIEWED_BY)

        # Rejected at approval: the preparation stands and only the review is repeated.
        result = await _sign(path, users["carol"], REJECTED_BY, remarks="Slope value needs rechecking")
        assert (result["stage"], result["effective_stage"]) == ("REJECTED", "PREPARED")
        with pytest.raises(SignatureError, match="same person"):
            await _sign(path, users["bob"], REVIEWED_BY)          # bob is the preparer of this pass
        await _sign(path, users["alice"], REVIEWED_BY)
        assert (await _sign(path, users["carol"], APPROVED_BY))["stage"] == "APPROVED"
    run(scenario())


def test_record_rules_and_unknown_records(env):
    path, users = env

    async def scenario():
        await _sign(path, users["alice"], PREPARED_BY, record_id="DOC-2")
        await _sign(path, users["bob"], REVIEWED_BY, record_id="DOC-2")
        with pytest.raises(SignatureError, match="Only passing records"):
            await _sign(path, users["carol"], APPROVED_BY, record_id="DOC-2")
        result = await _sign(path, users["carol"], REJECTED_BY, record_id="DOC-2",
                             remarks="Failed calibration cannot be approved")
        assert result["stage"] == "REJECTED"
        with pytest.raises(SignatureError, match="Record not found") as info:
            await _sign(path, users["alice"], PREPARED_BY, record_id="DOC-404")
        assert info.value.status_code == 404
    run(scenario())


def test_status_lists_what_the_user_may_sign(env):
    path, users = env

    async def scenario():
        await _sign(path, users["alice"], PREPARED_BY)
        db = await aiosqlite.connect(path)
        db.row_factory = aiosqlite.Row
        try:
            for_bob = await ESignatureService.status(db, "test_doc", "DOC-1", user=users["bob"])
            assert for_bob["allowed_meanings"] == [REVIEWED_BY, REJECTED_BY]
            for_alice = await ESignatureService.status(db, "test_doc", "DOC-1", user=users["alice"])
            assert for_alice["allowed_meanings"] == [REJECTED_BY]
            assert "same person" in for_alice["blocked_meanings"][REVIEWED_BY]
            for_victor = await ESignatureService.status(db, "test_doc", "DOC-1", user=users["victor"])
            assert for_victor["allowed_meanings"] == []
        finally:
            await db.close()
    run(scenario())
