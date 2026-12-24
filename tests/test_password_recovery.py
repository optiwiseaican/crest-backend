"""Forgotten passwords: Support recovery for administrators, and the assisted reset."""
import asyncio
import importlib.util
import sqlite3
import stat
import time
from pathlib import Path

import aiosqlite
import pytest
from fastapi import FastAPI

from app.api.routes import auth_routes, recovery_routes
from app.config import settings
from app.infrastructure.database import Database, get_db
from app.services import password_recovery as recovery
from app.services.audit_service import AuditService
from tests.asgi_client import AsgiClient

SECRET = "test-only-common-recovery-secret-32-characters"
EMAIL = "admin@electrolab.com"
OLD, NEW = "Old!Passw0rd", "New!Passw0rd"


# -- Protocol -----------------------------------------------------------------
def test_code_is_identical_to_the_labapp_and_support_panel():
    """The fixed example from LabApp's AdminRecoveryProtocolTest."""
    now = 1_786_276_800
    code = recovery.create_response_code("Admin@Example.com ", "tab-a8f2-c19d", "7km4 p9tx",
                                         now + 15 * 60, SECRET)
    assert code == "2TRD-ZAVG-ZABW-ZGY3"
    check = ("admin@example.com", "TAB-A8F2-C19D", "7KM4-P9TX")
    assert recovery.response_matches(code.lower().replace("-", " "), *check, SECRET) == now + 15 * 60
    assert recovery.response_matches(code, "admin@example.com", "TAB-OTHER-0001", "7KM4-P9TX", SECRET) is None
    assert recovery.response_matches(code, "other@example.com", *check[1:], SECRET) is None
    assert recovery.response_matches(code, *check[:2], "7KM4-P9TY", SECRET) is None
    assert recovery.response_matches(code, *check, SECRET + "x") is None
    # A later expiry typed into a genuine code is not accepted.
    assert recovery.response_matches("3" + code[1:], *check, SECRET) is None


# -- API ----------------------------------------------------------------------
class Lab:
    def __init__(self, path):
        self.path = path
        database = Database(db_path=path)
        asyncio.run(database.init_database())
        app = FastAPI()

        async def connection():
            db = await aiosqlite.connect(path)
            db.row_factory = aiosqlite.Row
            await db.execute("PRAGMA foreign_keys = ON")
            try:
                yield db
            finally:
                await db.close()

        app.dependency_overrides[get_db] = connection
        app.include_router(auth_routes.get_router())
        app.include_router(recovery_routes.get_router())
        self.http = AsgiClient(app)
        self.set_admin_password(OLD)

    def sql(self, query, *params):
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            return db.execute(query, params).fetchall()

    def set_admin_password(self, password):
        from app.services.auth_service import AuthService
        hashed = AuthService.hash_password(password)
        self.sql("UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = 1", hashed)
        self.sql("INSERT INTO password_history (user_id, password_hash) VALUES (1, ?)", hashed)

    def post(self, path, **body):
        return self.http.post(f"/api/auth/{path}", json=body)

    def request(self, email=EMAIL, **body):
        response = self.post("recovery/request", email=email, **body)
        assert response.status_code == 200, response.text
        return response.json()

    def answer(self, pending, minutes=15, secret=SECRET):
        return recovery.create_response_code(pending["email"], pending["instrument_id"],
                                             pending["request_code"], time.time() + minutes * 60, secret)

    def complete(self, pending, code, password=NEW):
        return self.post("recovery/complete", request_code=pending["request_code"],
                         response_code=code, new_password=password)

    def login(self, password, username="admin"):
        return self.post("login", username=username, password=password)

    def actions(self):
        return [row["action"] for row in self.sql("SELECT action FROM audit_logs ORDER BY id")]


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "RECOVERY_SHARED_SECRET", SECRET)
    monkeypatch.setattr(settings, "BCRYPT_ROUNDS", 4)
    monkeypatch.setattr(recovery, "_email_throttle", recovery.LoginThrottle())
    return Lab(tmp_path / "lab.db")


def _wrong(code):
    return code[:-1] + ("A" if code[-1] != "A" else "B")


def test_recovery_sets_the_password_unlocks_and_ends_sessions(lab):
    token = lab.login(OLD).json()["access_token"]
    for _ in range(5):
        lab.login("wrong")
    assert lab.login(OLD).status_code == 429

    pending = lab.request("  ADMIN@electrolab.com ")
    assert pending["email"] == EMAIL and pending["attempts_left"] == 3 and not pending["resumed"]
    done = lab.complete(pending, lab.answer(pending))
    assert done.status_code == 200, done.text
    assert done.json()["username"] == "admin"

    assert lab.http.get("/api/auth/me", headers={"authorization": f"Bearer {token}"}).status_code == 401
    assert lab.login(OLD).status_code == 401
    answer = lab.login(NEW)
    assert answer.status_code == 200 and answer.json()["must_change_password"] is False

    # The same codes do not work a second time.
    assert lab.complete(pending, lab.answer(pending), "Other!Passw0rd1").status_code == 410
    assert lab.login(NEW).status_code == 200


def test_every_step_is_audited_without_the_codes_or_password(lab):
    pending = lab.request()
    code = lab.answer(pending)
    lab.complete(pending, _wrong(code))
    lab.complete(pending, code)
    assert [a for a in lab.actions() if a.startswith("admin_recovery")] == [
        "admin_recovery_request_created", "admin_recovery_code_rejected", "admin_recovery_completed"]
    row = lab.sql("SELECT * FROM audit_logs WHERE action = 'admin_recovery_completed'")[0]
    assert row["performed_by_username"] == "SUPPORT_RECOVERY" and row["entity_id"] == "1"
    assert row["module"] == "AUTHENTICATION" and "username=admin" in row["new_value"]
    everything = "\n".join(str(tuple(r)) for r in lab.sql("SELECT * FROM audit_logs"))
    for secret in (NEW, pending["request_code"], code, code.replace("-", ""), SECRET):
        assert secret not in everything

    async def verify():
        async with aiosqlite.connect(lab.path) as db:
            db.row_factory = aiosqlite.Row
            return await AuditService.verify_integrity(db)
    assert asyncio.run(verify()).valid


def test_three_wrong_codes_lock_the_request_but_typing_slips_do_not_count(lab):
    pending = lab.request()
    code = lab.answer(pending)
    slip = lab.complete(pending, "ABC0-1")
    assert slip.status_code == 400 and "never 0, 1, I or O" in slip.json()["detail"]
    assert "2 tries left" in lab.complete(pending, _wrong(code)).json()["detail"]
    # Asking again shows the same request and does not give new attempts.
    again = lab.request()
    assert again["resumed"] and again["request_code"] == pending["request_code"]
    assert again["attempts_left"] == 2
    assert "1 try left" in lab.complete(pending, _wrong(code)).json()["detail"]
    assert lab.complete(pending, _wrong(code)).status_code == 410
    assert lab.complete(pending, code).status_code == 410       # too late, even if right
    assert lab.login(OLD).status_code == 200
    assert lab.request()["request_code"] != pending["request_code"]


def test_parallel_guesses_share_the_three_attempts(lab):
    pending = lab.request()
    code = lab.answer(pending)

    async def burst():
        path = "/api/auth/recovery/complete"
        bodies = [{"request_code": pending["request_code"], "response_code": _wrong(code),
                   "new_password": NEW} for _ in range(8)]
        return await asyncio.gather(*(lab.http._request("POST", path, b, {}) for b in bodies))
    statuses = sorted(r.status_code for r in asyncio.run(burst()))
    assert statuses == [400, 400] + [410] * 6
    assert lab.sql("SELECT attempts, status FROM password_recovery_requests")[0][:] == (3, "LOCKED")


def test_one_code_cannot_set_two_passwords_at_once(lab):
    pending = lab.request()
    code = lab.answer(pending)

    async def both():
        return await asyncio.gather(*(lab.http._request(
            "POST", "/api/auth/recovery/complete",
            {"request_code": pending["request_code"], "response_code": code, "new_password": p}, {})
            for p in ("First!Passw0rd", "Second!Passw0rd")))
    answers = asyncio.run(both())
    assert sorted(a.status_code for a in answers) == [200, 410]
    winner = ("First!Passw0rd", "Second!Passw0rd")[[a.status_code for a in answers].index(200)]
    assert lab.login(winner).status_code == 200
    assert lab.actions().count("admin_recovery_completed") == 1


def test_a_refused_password_does_not_use_up_the_code(lab):
    pending = lab.request()
    code = lab.answer(pending)
    assert "at least 8" in lab.complete(pending, code, "Ab1!").json()["detail"]
    # Whether a password was used before is only told to someone with a valid code.
    assert "Wrong Response Code" in lab.complete(pending, _wrong(code), OLD).json()["detail"]
    assert "cannot reuse" in lab.complete(pending, code, OLD).json()["detail"]
    assert lab.complete(pending, code).status_code == 200


def test_expired_codes_and_requests(lab):
    pending = lab.request()
    for minutes in (-2, 90):    # Support's code ran out, or the instrument clock is wrong
        refused = lab.complete(pending, lab.answer(pending, minutes))
        assert refused.status_code == 400 and "instrument's time" in refused.json()["detail"]
    assert lab.request()["attempts_left"] == 3
    # A 30-minute code works although the request itself ends sooner (LabApp refuses it).
    lab.sql("UPDATE password_recovery_requests SET expires_at = ?", int(time.time()) + 600)
    late = lab.answer(pending, 30)
    lab.sql("UPDATE password_recovery_requests SET expires_at = ?", int(time.time()) - 1)
    assert lab.complete(pending, late).status_code == 410
    assert lab.request()["resumed"] is False

    second = lab.request()
    lab.sql("UPDATE password_recovery_requests SET expires_at = ? WHERE status = 'PENDING'",
            int(time.time()) + 600)
    assert lab.complete(second, lab.answer(second, 30)).status_code == 200


def test_clock_set_back_does_not_extend_a_request(lab):
    pending = lab.request()
    lab.sql("UPDATE password_recovery_requests SET created_at = created_at + 7200, "
            "expires_at = expires_at + 7200")
    assert lab.complete(pending, lab.answer(pending)).status_code == 410


def test_only_active_administrators_can_ask(lab):
    lab.sql("INSERT INTO users (username, email, password_hash, role, role_id, full_name, is_active) "
            "SELECT 'tech', 'tech@lab.example', 'x', 'technician', id, 'Tech', 1 FROM roles "
            "WHERE name != 'admin' LIMIT 1")
    messages = {lab.post("recovery/request", email=e).json()["detail"]
                for e in ("tech@lab.example", "nobody@lab.example")}
    assert len(messages) == 1       # the same answer for "no such user" and "not an administrator"
    lab.sql("UPDATE users SET is_active = 0 WHERE id = 1")
    assert lab.post("recovery/request", email=EMAIL).status_code == 400
    assert lab.sql("SELECT COUNT(*) FROM password_recovery_requests")[0][0] == 0


def test_a_deactivated_administrator_cannot_finish(lab):
    pending = lab.request()
    lab.sql("UPDATE users SET is_active = 0 WHERE id = 1")
    assert lab.complete(pending, lab.answer(pending)).status_code == 410
    assert lab.sql("SELECT is_active FROM users WHERE id = 1")[0][0] == 0


def test_guessing_e_mails_and_requests_is_limited(lab):
    for number in range(recovery.MAX_REQUESTS_PER_HOUR):
        lab.request(replace=True)
    assert lab.post("recovery/request", email=EMAIL, replace=True).status_code == 429
    assert lab.request()["resumed"]     # the last one still works
    for _ in range(settings.LOGIN_MAX_FAILED_ATTEMPTS):
        assert lab.post("recovery/request", email="x@y.example").status_code == 400
    assert lab.post("recovery/request", email=EMAIL).status_code == 429


def test_replacing_and_cancelling(lab):
    first = lab.request()
    second = lab.request(replace=True)
    assert second["request_code"] != first["request_code"]
    assert lab.complete(first, lab.answer(first)).status_code == 410
    assert lab.post("recovery/cancel", request_code=second["request_code"]).status_code == 200
    assert lab.complete(second, lab.answer(second)).status_code == 410
    assert "admin_recovery_request_replaced" in lab.actions()
    assert "admin_recovery_request_cancelled" in lab.actions()


@pytest.mark.parametrize("secret", ["", "UNCONFIGURED", "too-short"])
def test_without_a_secret_recovery_is_off(lab, monkeypatch, secret):
    monkeypatch.setattr(settings, "RECOVERY_SHARED_SECRET", secret)
    assert lab.http.get("/api/auth/recovery/status").json()["available"] is False
    assert lab.post("recovery/request", email=EMAIL).status_code == 503


def test_status_tells_nothing_about_requests(lab):
    before = lab.http.get("/api/auth/recovery/status").json()
    lab.request()
    after = lab.http.get("/api/auth/recovery/status").json()
    assert before == after and set(after) == {"available", "instrument_id", "password_rules"}
    assert recovery.re.fullmatch(r"[A-Z0-9-]{6,64}", after["instrument_id"])    # the panel's rule


# -- Reset by an administrator -------------------------------------------------
def test_assisted_reset_needs_the_users_identity_and_is_not_for_yourself(lab):
    lab.sql("INSERT INTO users (username, email, password_hash, role, role_id, full_name, is_active) "
            "SELECT 'asha', 'asha@lab.example', 'x', name, id, 'Asha Rao', 1 FROM roles "
            "WHERE name != 'admin' LIMIT 1")
    headers = {"authorization": f"Bearer {lab.login(OLD).json()['access_token']}"}

    def reset(user_id, **body):
        return lab.http.put(f"/api/auth/users/{user_id}/password", headers=headers,
                            json={"new_password": "Temp!Passw0rd", **body})
    for identity in ({}, {"identity_verification": "  "}, {"identity_verification": "asha"}):
        assert "Identity check failed" in reset(2, **identity).json()["detail"]
    assert "Change password" in reset(1, identity_verification=EMAIL).json()["detail"]
    assert lab.actions().count("password_reset_rejected") == 4
    for identity in ("asha@LAB.example", " asha rao "):
        assert reset(2, identity_verification=identity,
                     new_password=f"Temp!Passw0rd{len(identity)}").status_code == 200
    answer = lab.login("Temp!Passw0rd10", "asha")
    assert answer.status_code == 200 and answer.json()["must_change_password"] is True


# -- tools/set_recovery_secret.py ----------------------------------------------
def test_secret_tool_keeps_other_settings_private_file(tmp_path):
    path = Path(__file__).parent.parent / "tools" / "set_recovery_secret.py"
    spec = importlib.util.spec_from_file_location("set_recovery_secret", path)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)

    env = tmp_path / ".env"
    env.write_text("PORT=8000\nRECOVERY_SHARED_SECRET=\n")
    tool.store(SECRET, env)
    assert env.read_text() == f"PORT=8000\nRECOVERY_SHARED_SECRET={SECRET}\n"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    with pytest.raises(ValueError):
        tool.store("short", env)

    assert tool.panel_secret(f"# c\nRECOVERY_SHARED_SECRET={SECRET}\nSESSION_SECRET=x") == SECRET
    derived = tool.panel_secret("SESSION_SECRET=" + "s" * 32)
    assert derived == recovery.hashlib.sha256(
        ("CRESCENT_ADMIN_RECOVERY_V2|" + "s" * 32).encode()).hexdigest()
    with pytest.raises(ValueError):
        tool.panel_secret("SESSION_SECRET=short")
