"""Passwords, tokens and sessions.

Authorization (what a user may do) is decided by permission keys - see
`app/deps.py::require_permission` - not by anything in this module.
"""
import asyncio
import hashlib
import logging
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

import aiosqlite
import jwt
from jwt.exceptions import ExpiredSignatureError, PyJWTError
from passlib.hash import bcrypt

from ..config import settings
from .audit_service import AuditService

logger = logging.getLogger(__name__)

ALGORITHM = "HS256"

# First-run password of the seeded `admin` account. It only works until the first
# login, which forces a change (users.must_change_password).
DEFAULT_ADMIN_PASSWORD = "admin123"

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_SECRET_KEY_FILE = _BACKEND_DIR / "data" / ".secret_key"
_secret_key_cache: Optional[str] = None


def get_secret_key() -> str:
    """JWT signing key: SECRET_KEY from settings, else a random key kept in data/.secret_key."""
    global _secret_key_cache
    if _secret_key_cache:
        return _secret_key_cache

    if settings.SECRET_KEY:
        _secret_key_cache = settings.SECRET_KEY
        return _secret_key_cache

    try:
        key = _SECRET_KEY_FILE.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        key = ""
    if len(key) < 32:
        key = secrets.token_urlsafe(48)
        _SECRET_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(_SECRET_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(key)
        logger.info("Generated a new signing key in %s", _SECRET_KEY_FILE)
    try:
        os.chmod(_SECRET_KEY_FILE, 0o600)
    except OSError:
        pass
    _secret_key_cache = key
    return key


def hash_token(token: str) -> str:
    """What is stored in sessions.token - the raw token never touches the database."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def local_now_str(offset: Optional[timedelta] = None) -> str:
    """Local time in the format used throughout the database."""
    moment = datetime.now() + (offset or timedelta())
    return moment.isoformat(sep=" ", timespec="milliseconds")


def _parse_db_time(value) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def clamp_session_timeout(value: Optional[int]) -> int:
    """A usable session timeout in seconds, whatever is stored for the user."""
    if not isinstance(value, int) or isinstance(value, bool):
        return settings.DEFAULT_SESSION_TIMEOUT_SEC
    return max(settings.MIN_SESSION_TIMEOUT_SEC, min(settings.MAX_SESSION_TIMEOUT_SEC, value))


class LoginThrottle:
    """In-memory lockout after repeated failed logins for the same account name."""

    def __init__(self):
        self._failures: Dict[str, List[float]] = {}

    @staticmethod
    def _key(username: str) -> str:
        return (username or "").strip().lower()

    def seconds_locked(self, username: str) -> int:
        key = self._key(username)
        now = time.monotonic()
        recent = [t for t in self._failures.get(key, []) if now - t < settings.LOGIN_LOCKOUT_SEC]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        if len(recent) >= settings.LOGIN_MAX_FAILED_ATTEMPTS:
            return max(1, int(settings.LOGIN_LOCKOUT_SEC - (now - recent[-1])))
        return 0

    def record_failure(self, username: str) -> None:
        key = self._key(username)
        self._failures.setdefault(key, []).append(time.monotonic())
        if len(self._failures) > 10000:  # bound memory under a username-spraying attack
            oldest = sorted(self._failures, key=lambda k: self._failures[k][-1])[:5000]
            for stale in oldest:
                self._failures.pop(stale, None)

    def reset(self, username: str) -> None:
        self._failures.pop(self._key(username), None)


login_throttle = LoginThrottle()


class AuthService:
    # ------------------------------------------------------------------
    # Passwords
    # ------------------------------------------------------------------
    @staticmethod
    def hash_password(password: str) -> str:
        """Hash a password (CPU heavy - prefer `hash_password_async` inside request handlers)."""
        return bcrypt.using(rounds=settings.BCRYPT_ROUNDS).hash(password)

    @staticmethod
    def verify_password(plain_password: str, hashed_password: str) -> bool:
        try:
            return bcrypt.verify(plain_password, hashed_password)
        except (ValueError, TypeError):
            return False

    @staticmethod
    async def hash_password_async(password: str) -> str:
        return await asyncio.to_thread(AuthService.hash_password, password)

    @staticmethod
    async def verify_password_async(plain_password: str, hashed_password: str) -> bool:
        return await asyncio.to_thread(AuthService.verify_password, plain_password, hashed_password)

    @staticmethod
    def needs_rehash(hashed_password: str) -> bool:
        """True when the stored hash was made with fewer rounds than currently configured."""
        try:
            return bcrypt.using(rounds=settings.BCRYPT_ROUNDS).needs_update(hashed_password)
        except (ValueError, TypeError):
            return False

    @staticmethod
    def validate_new_password(password: str) -> Optional[str]:
        """An error message if the password is not acceptable, else None."""
        if not isinstance(password, str) or len(password) < settings.MIN_PASSWORD_LENGTH:
            return f"Password must be at least {settings.MIN_PASSWORD_LENGTH} characters long"
        if len(password.encode("utf-8")) > 72:
            return "Password is too long (maximum 72 bytes)"
        if not password.strip():
            return "Password cannot be only spaces"
        return None

    # ------------------------------------------------------------------
    # Tokens
    # ------------------------------------------------------------------
    @staticmethod
    def create_access_token(data: dict, session_timeout: int = 3600) -> str:
        """Signed token. Every token is unique (`jti`), even for the same user and second."""
        now = datetime.now(timezone.utc)
        payload = dict(data)
        payload.update({
            "exp": now + timedelta(seconds=session_timeout),
            "iat": now,
            "jti": secrets.token_urlsafe(16),
        })
        return jwt.encode(payload, get_secret_key(), algorithm=ALGORITHM)

    @staticmethod
    def decode_token(token: str) -> Optional[Dict]:
        try:
            return jwt.decode(token, get_secret_key(), algorithms=[ALGORITHM])
        except ExpiredSignatureError:
            return None
        except PyJWTError as exc:
            logger.warning("Rejected token: %s", exc)
            return None

    # ------------------------------------------------------------------
    # Login / sessions
    # ------------------------------------------------------------------
    @staticmethod
    async def authenticate_user(db: aiosqlite.Connection, username: str, password: str) -> Optional[Dict]:
        """The user row (as a dict) if the username/email and password match an active user."""
        cursor = await db.execute(
            "SELECT * FROM users WHERE (username = ? OR email = ?) AND is_active = TRUE",
            (username, username),
        )
        user = await cursor.fetchone()

        if not user:
            # Spend the same time as a real check so unknown names can't be told apart.
            await AuthService.verify_password_async(password, _dummy_hash())
            return None

        if not await AuthService.verify_password_async(password, user["password_hash"]):
            return None

        if AuthService.needs_rehash(user["password_hash"]):
            await db.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (await AuthService.hash_password_async(password), user["id"]),
            )

        await db.execute("UPDATE users SET last_login = ? WHERE id = ?", (local_now_str(), user["id"]))
        await db.commit()
        return dict(user)

    @staticmethod
    async def create_session(
            db: aiosqlite.Connection,
            user_id: int,
            token: str,
            ip_address: Optional[str] = None,
            user_agent: Optional[str] = None,
            session_timeout: int = 3600,
            commit: bool = True,
    ) -> str:
        """Record a session for the token. Returns its expiry (local time, ISO format)."""
        expires_at = (datetime.now() + timedelta(seconds=session_timeout)).isoformat(
            sep=" ", timespec="milliseconds")
        await db.execute(
            "INSERT INTO sessions (user_id, token, ip_address, user_agent, expires_at) VALUES (?, ?, ?, ?, ?)",
            (user_id, hash_token(token), ip_address, (user_agent or "")[:300] or None, expires_at),
        )
        if commit:
            await db.commit()
        return expires_at

    @staticmethod
    async def get_current_user(db: aiosqlite.Connection, token: str) -> Optional[Dict]:
        """The user owning a valid, unexpired session for this token, else None."""
        payload = AuthService.decode_token(token)
        if not payload or not payload.get("user_id"):
            return None

        cursor = await db.execute("""
            SELECT u.*, s.expires_at AS session_expires_at, s.created_at AS session_created_at
            FROM users u
            JOIN sessions s ON u.id = s.user_id
            WHERE s.token = ? AND s.is_active = TRUE AND u.is_active = TRUE
        """, (hash_token(token),))
        user = await cursor.fetchone()
        if not user or user["id"] != payload["user_id"]:
            return None

        expires_at = _parse_db_time(user["session_expires_at"])
        now = datetime.now()
        if expires_at is None or now > expires_at:
            await AuthService.logout(db, token)
            await AuditService.log_action(
                db=db, user_id=user["id"], action="session_timeout", entity_type="session",
                entity_id=str(user["id"]), new_value=f"expired_at={user['session_expires_at']}",
                event_id=f"session-timeout:{hash_token(token)[:24]}", best_effort=True)
            return None

        user_dict = dict(user)
        user_dict["expires_at"] = user["session_expires_at"]  # kept for older clients
        user_dict["session_remaining_seconds"] = int((expires_at - now).total_seconds())
        return user_dict

    @staticmethod
    async def logout(db: aiosqlite.Connection, token: str) -> bool:
        await db.execute("UPDATE sessions SET is_active = FALSE WHERE token = ?", (hash_token(token),))
        await db.commit()
        return True

    @staticmethod
    async def end_user_sessions(db: aiosqlite.Connection, user_id: int,
                                except_token: Optional[str] = None) -> None:
        """End every session of a user (optionally keeping the caller's own). Does not commit."""
        if except_token:
            await db.execute(
                "UPDATE sessions SET is_active = FALSE WHERE user_id = ? AND token != ?",
                (user_id, hash_token(except_token)),
            )
        else:
            await db.execute("UPDATE sessions SET is_active = FALSE WHERE user_id = ?", (user_id,))

    @staticmethod
    async def check_session_validity(db: aiosqlite.Connection, token: str) -> Dict:
        """{'valid', 'expired', 'expires_at', 'remaining_seconds'} for a token."""
        invalid = {"valid": False, "expired": True, "remaining_seconds": 0}
        if not AuthService.decode_token(token):
            return invalid

        cursor = await db.execute(
            "SELECT expires_at, is_active FROM sessions WHERE token = ?", (hash_token(token),))
        session = await cursor.fetchone()
        if not session or not session["is_active"]:
            return invalid

        expires_at = _parse_db_time(session["expires_at"])
        now = datetime.now()
        if expires_at is None or now > expires_at:
            await AuthService.logout(db, token)
            return {**invalid, "expires_at": session["expires_at"]}

        return {
            "valid": True,
            "expired": False,
            "expires_at": session["expires_at"],
            "remaining_seconds": int((expires_at - now).total_seconds()),
        }

    # ------------------------------------------------------------------
    # Permissions (database driven)
    # ------------------------------------------------------------------
    @staticmethod
    async def get_user_permissions(db: aiosqlite.Connection, user_id: int) -> List[str]:
        """Permission keys granted to the user's role."""
        cursor = await db.execute("""
            SELECT rp.permission_key
            FROM users u
            JOIN roles r ON u.role_id = r.id
            JOIN role_permissions rp ON r.id = rp.role_id
            WHERE u.id = ? AND u.is_active = 1 AND rp.is_granted = 1 AND r.is_active = 1
        """, (user_id,))
        return [row["permission_key"] for row in await cursor.fetchall()]

    @staticmethod
    async def has_permission(db: aiosqlite.Connection, user_id: int, permission_key: str) -> bool:
        return permission_key in await AuthService.get_user_permissions(db, user_id)


_DUMMY_HASH: Optional[str] = None


def _dummy_hash() -> str:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = AuthService.hash_password(secrets.token_urlsafe(16))
    return _DUMMY_HASH
