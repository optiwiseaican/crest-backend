"""Forgotten administrator password: offline recovery with a code from Support.

The instrument shows a Request Code. The administrator reads it to Support, whose
recovery panel answers with a Response Code: an HMAC over the administrator's e-mail,
the instrument ID, the Request Code and an expiry time. Both sides share
`RECOVERY_SHARED_SECRET`; no network connection is needed.

The code format ("CR2") is the one used by the LabApp tablets, so the same Support
panel serves both. The protocol functions at the top are pure; the rest works on the
`password_recovery_requests` table. All other users ask an administrator for a reset.
"""
import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import aiosqlite

from ..config import settings
from . import account_security as security
from .account_security import PolicyError
from .audit_service import AuditService
from .auth_service import AuthService, LoginThrottle

# ---------------------------------------------------------------------------
# Protocol (must stay identical to the Support panel)
# ---------------------------------------------------------------------------
ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"   # no 0, 1, I or O
REQUEST_LENGTH = 8
RESPONSE_LENGTH = 16
EXPIRY_LENGTH = 5
RECOVERY_EPOCH = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp())
REQUEST_VALIDITY_SEC = 60 * 60
MAX_RESPONSE_VALIDITY_SEC = 60 * 60
CLOCK_SKEW_SEC = 2 * 60
MAX_ATTEMPTS = 3
MIN_SECRET_LENGTH = 32
# New requests allowed per hour on this instrument: bounds guessing (3 tries each).
MAX_REQUESTS_PER_HOUR = 10

ADMIN_PERMISSION = "manage_users"
INSTRUMENT_ID_KEY = "recovery_instrument_id"
# Who the audit trail names for a recovery: nobody is logged in.
RECOVERY_ACTOR = {"username": "SUPPORT_RECOVERY", "full_name": "Support password recovery",
                  "role": "SYSTEM"}


def normalize_code(value: str) -> str:
    return re.sub(r"[\s-]", "", value or "").upper()


def group_code(value: str) -> str:
    return "-".join(value[i:i + 4] for i in range(0, len(value), 4))


def _is_code(value: str, length: int) -> bool:
    return len(value) == length and all(c in ALPHABET for c in value)


def _encode_number(value: int, length: int) -> str:
    out = ""
    for _ in range(length):
        out = ALPHABET[value & 31] + out
        value >>= 5
    if value:
        raise ValueError("The expiry time does not fit in a code")
    return out


def _decode_number(value: str) -> int:
    total = 0
    for char in value:
        total = total * 32 + ALPHABET.index(char)
    return total


def _encode_bytes(data: bytes) -> str:
    bits = "".join(f"{byte:08b}" for byte in data)
    bits += "0" * (-len(bits) % 5)
    return "".join(ALPHABET[int(bits[i:i + 5], 2)] for i in range(0, len(bits), 5))


def _response(email: str, instrument_id: str, request_code: str, expiry_minute: int,
              secret: str) -> str:
    message = "|".join(("CR2", email.strip().lower(), instrument_id.strip().upper(),
                        normalize_code(request_code), str(expiry_minute)))
    digest = hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest()
    return _encode_number(expiry_minute, EXPIRY_LENGTH) + \
        _encode_bytes(digest)[:RESPONSE_LENGTH - EXPIRY_LENGTH]


def create_response_code(email: str, instrument_id: str, request_code: str, expires_at: float,
                         secret: str) -> str:
    """What the Support panel answers. Used by the tests; the instrument never issues codes."""
    minute = int(expires_at - RECOVERY_EPOCH) // 60
    return group_code(_response(email, instrument_id, request_code, minute, secret))


def response_matches(code: str, email: str, instrument_id: str, request_code: str,
                     secret: str) -> Optional[int]:
    """The code's expiry (Unix seconds) if Support issued it for this request, else None."""
    raw = normalize_code(code)
    if not _is_code(raw, RESPONSE_LENGTH):
        return None
    minute = _decode_number(raw[:EXPIRY_LENGTH])
    if not hmac.compare_digest(raw, _response(email, instrument_id, request_code, minute, secret)):
        return None
    return RECOVERY_EPOCH + minute * 60


def _fingerprint(code: str) -> str:
    return hashlib.sha256(normalize_code(code).encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------
class RecoveryError(Exception):
    """A refusal that is safe to show. `status_code` 410 means: start a new request."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class RecoveryRequest:
    code: str
    email: str
    instrument_id: str
    expires_at: int
    attempts_left: int
    resumed: bool


_email_throttle = LoginThrottle()
_THROTTLE_KEY = "recovery"


def shared_secret() -> Optional[str]:
    """The configured secret, or None when recovery is not set up on this instrument."""
    secret = settings.RECOVERY_SHARED_SECRET.strip()
    return secret if len(secret) >= MIN_SECRET_LENGTH else None


def _require_secret() -> str:
    secret = shared_secret()
    if not secret:
        raise RecoveryError("Support recovery is not set up on this instrument. "
                            "Ask another administrator to reset your password.", 503)
    return secret


async def instrument_id(db: aiosqlite.Connection) -> str:
    """The ID Support needs for this instrument. Created once, then kept. Commits."""
    query = "SELECT value FROM system_settings WHERE key = ?"
    row = await (await db.execute(query, (INSTRUMENT_ID_KEY,))).fetchone()
    if row is None:
        raw = secrets.token_hex(8).upper()
        await db.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES (?, ?)",
                         (INSTRUMENT_ID_KEY, f"CREST-{raw[:4]}-{raw[4:8]}-{raw[8:]}"))
        await db.commit()
        row = await (await db.execute(query, (INSTRUMENT_ID_KEY,))).fetchone()
    return row[0]


async def _log(db: aiosqlite.Connection, action: str, entity_id, client: dict, *,
               commit: bool = False, **fields) -> None:
    await AuditService.log_action(
        db=db, action=action, module="AUTHENTICATION", entity_type="user",
        entity_id=str(entity_id)[:150], actor=RECOVERY_ACTOR, commit=commit, **fields, **client)


async def _active_admin(db: aiosqlite.Connection, *, email: Optional[str] = None,
                        user_id: Optional[int] = None) -> Optional[aiosqlite.Row]:
    """The one active administrator with this e-mail (any letter case) or id."""
    where, value = ("LOWER(TRIM(u.email)) = ?", email) if email is not None else ("u.id = ?", user_id)
    rows = await (await db.execute(f"""
        SELECT u.* FROM users u
        JOIN roles r ON r.id = u.role_id AND r.is_active = 1
        JOIN role_permissions rp ON rp.role_id = r.id AND rp.permission_key = ? AND rp.is_granted = 1
        WHERE u.is_active = 1 AND {where}""", (ADMIN_PERMISSION, value))).fetchall()
    return rows[0] if len(rows) == 1 else None


async def _finish(db: aiosqlite.Connection, request_id: int, status: str) -> bool:
    cursor = await db.execute(
        "UPDATE password_recovery_requests SET status = ?, finished_at = ? "
        "WHERE id = ? AND status = 'PENDING'", (status, int(time.time()), request_id))
    return cursor.rowcount == 1


def _is_over(row: aiosqlite.Row, now: float) -> bool:
    # A request "from the future" means the clock was set back: its hour cannot be trusted.
    return now >= row["expires_at"] or now < row["created_at"] - CLOCK_SKEW_SEC


async def start(db: aiosqlite.Connection, email: str, client: dict, *,
                replace: bool = False) -> RecoveryRequest:
    """The pending request of this administrator, or a new one.

    Asking again returns the same Request Code, so leaving the screen or a restart does
    not waste a call to Support. `replace=True` ends it and makes a new one.
    """
    _require_secret()
    email = email.strip().lower()
    wait = _email_throttle.seconds_locked(_THROTTLE_KEY)
    if wait:
        raise RecoveryError(f"Too many wrong e-mail addresses. Try again in {wait} seconds.", 429)
    device = await instrument_id(db)

    await db.execute("BEGIN IMMEDIATE")
    admin = await _active_admin(db, email=email)
    if admin is None:
        _email_throttle.record_failure(_THROTTLE_KEY)
        await _log(db, "admin_recovery_request_rejected", email, client, status="failed",
                   error_message="Not the e-mail of an active administrator", commit=True)
        raise RecoveryError(
            "This is not the e-mail address of an active administrator. "
            "Other users: ask an administrator to reset your password.")

    now = int(time.time())
    pending = await (await db.execute(
        "SELECT * FROM password_recovery_requests WHERE user_id = ? AND status = 'PENDING'",
        (admin["id"],))).fetchone()
    if pending is not None:
        over = _is_over(pending, now)
        if not over and not replace and pending["admin_email"] == email:
            await _log(db, "admin_recovery_request_resumed", admin["id"], client, commit=True,
                       new_value=f"request={_fingerprint(pending['request_code'])}")
            return RecoveryRequest(group_code(pending["request_code"]), email,
                                   pending["instrument_id"], pending["expires_at"],
                                   MAX_ATTEMPTS - pending["attempts"], True)

    recent = await (await db.execute(
        "SELECT COUNT(*) FROM password_recovery_requests WHERE created_at > ?",
        (now - 3600,))).fetchone()
    if recent[0] >= MAX_REQUESTS_PER_HOUR:
        await _log(db, "admin_recovery_request_blocked", admin["id"], client, commit=True,
                   status="failed", error_message="Too many recovery requests in the last hour")
        raise RecoveryError("Too many recovery requests. Try again in an hour.", 429)

    if pending is not None:
        ended = "EXPIRED" if over else "REPLACED"
        await _finish(db, pending["id"], ended)
        await _log(db, f"admin_recovery_request_{ended.lower()}", admin["id"], client,
                   old_value="status=PENDING", new_value=f"status={ended}")

    code = "".join(secrets.choice(ALPHABET) for _ in range(REQUEST_LENGTH))
    expires_at = now + REQUEST_VALIDITY_SEC
    await db.execute(
        "INSERT INTO password_recovery_requests (request_code, user_id, admin_email, instrument_id, "
        "created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
        (code, admin["id"], email, device, now, expires_at))
    await _log(db, "admin_recovery_request_created", admin["id"], client, commit=True,
               new_value=f"instrument_id={device}; request={_fingerprint(code)}; "
                         f"valid_minutes={REQUEST_VALIDITY_SEC // 60}")
    return RecoveryRequest(group_code(code), email, device, expires_at, MAX_ATTEMPTS, False)


async def _open_request(db: aiosqlite.Connection, request_code: str, client: dict) -> aiosqlite.Row:
    """The pending request with this code. Call inside a transaction."""
    row = await (await db.execute(
        "SELECT * FROM password_recovery_requests WHERE request_code = ? AND status = 'PENDING'",
        (normalize_code(request_code),))).fetchone()
    if row is None:
        raise RecoveryError("This request is no longer valid. Get a new Request Code.", 410)
    if _is_over(row, time.time()):
        await _finish(db, row["id"], "EXPIRED")
        await _log(db, "admin_recovery_request_expired", row["user_id"], client, status="failed",
                   old_value="status=PENDING", new_value="status=EXPIRED", commit=True)
        raise RecoveryError("This request has expired. Get a new Request Code.", 410)
    return row


async def _check_response(db: aiosqlite.Connection, request_code: str, response_code: str,
                          client: dict) -> aiosqlite.Row:
    """The request, if the Response Code is good. A wrong code uses up one attempt."""
    secret = _require_secret()
    # Serialised, so parallel guesses cannot get more than MAX_ATTEMPTS tries.
    await db.execute("BEGIN IMMEDIATE")
    row = await _open_request(db, request_code, client)
    if not _is_code(normalize_code(response_code), RESPONSE_LENGTH):
        await db.rollback()     # a typing slip, not a guess: no attempt is used
        raise RecoveryError("A Response Code has 16 letters and digits, and never 0, 1, I or O. "
                            "Check it and try again.")

    expires_at = response_matches(response_code, row["admin_email"], row["instrument_id"],
                                  row["request_code"], secret)
    if expires_at is None:
        attempts = row["attempts"] + 1
        locked = attempts >= MAX_ATTEMPTS
        await db.execute("UPDATE password_recovery_requests SET attempts = ? WHERE id = ?",
                         (attempts, row["id"]))
        if locked:
            await _finish(db, row["id"], "LOCKED")
        await _log(db, "admin_recovery_request_locked" if locked else "admin_recovery_code_rejected",
                   row["user_id"], client, status="failed", commit=True,
                   new_value=f"request={_fingerprint(row['request_code'])}; attempts={attempts}",
                   error_message="Response Code is not correct")
        if locked:
            raise RecoveryError("Wrong Response Code. This request is now locked: get a new "
                                "Request Code and contact Support again.", 410)
        left = MAX_ATTEMPTS - attempts
        raise RecoveryError(f"Wrong Response Code. {left} {'try' if left == 1 else 'tries'} left.")

    now = time.time()
    if not now < expires_at <= now + MAX_RESPONSE_VALIDITY_SEC + CLOCK_SKEW_SEC:
        # Genuine, so not counted as a guess. A wrong instrument clock looks like this too.
        await _log(db, "admin_recovery_code_rejected", row["user_id"], client, status="failed",
                   error_message="Response Code is outside its validity period", commit=True)
        raise RecoveryError(
            f"This Response Code is not valid at the instrument's time "
            f"({datetime.now():%d %b %Y %H:%M}). If that time is right, ask Support for a new "
            f"code for the same request.")
    await db.rollback()     # nothing changed; do not hold the write lock while hashing
    return row


async def complete(db: aiosqlite.Connection, request_code: str, response_code: str,
                   new_password: str, client: dict) -> str:
    """Set the new password. Returns the user name to log in with.

    The password, the used-up request, the ended sessions and the audit row are saved
    together or not at all.
    """
    policy = await security.load_policy(db)
    problem = security.complexity_problem(new_password, policy)
    if problem:
        raise RecoveryError(problem)
    request = await _check_response(db, request_code, response_code, client)
    user_id = request["user_id"]

    admin = await _active_admin(db, user_id=user_id)
    if admin is None:
        await _finish(db, request["id"], "CANCELLED")
        await _log(db, "admin_recovery_rejected", user_id, client, status="failed", commit=True,
                   error_message="The account is no longer an active administrator")
        raise RecoveryError("This account is no longer an active administrator.", 410)

    try:
        # Password history is only checked now: before a valid code it would tell a
        # stranger whether a password had been used.
        await security.set_password(db, user_id, new_password, set_by=None, temporary=False,
                                    policy=policy)
    except PolicyError as exc:
        await db.rollback()
        await _log(db, "admin_recovery_password_rejected", user_id, client, status="failed",
                   error_message=str(exc), commit=True)
        raise RecoveryError(str(exc))
    try:
        if not await _finish(db, request["id"], "USED"):
            raise RecoveryError("This request is no longer valid. Get a new Request Code.", 410)
        await security.clear_lock(db, admin, "Password recovered through Support", None)
        await AuthService.end_user_sessions(db, user_id)
        await _log(db, "admin_recovery_completed", user_id, client, commit=True,
                   event_id=f"admin-recovery:{request['id']}:{request['request_code']}",
                   reason="Administrator password recovered with a Support Response Code",
                   new_value=f"username={admin['username']}; "
                             f"request={_fingerprint(request['request_code'])}; "
                             f"response={_fingerprint(response_code)}; "
                             f"instrument_id={request['instrument_id']}; sessions_ended=True")
    except Exception:
        await db.rollback()
        raise
    return admin["username"]


async def cancel(db: aiosqlite.Connection, request_code: str, client: dict) -> None:
    await db.execute("BEGIN IMMEDIATE")
    row = await _open_request(db, request_code, client)
    await _finish(db, row["id"], "CANCELLED")
    await _log(db, "admin_recovery_request_cancelled", row["user_id"], client, commit=True,
               old_value="status=PENDING", new_value="status=CANCELLED")
