"""Password policy, password history and expiry, and account lockout.

Policy values live in the `system_settings` table so an administrator can change them
(every change is audited by the route that makes it). Nothing here commits: the caller
commits the change together with its audit row.
"""
import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Tuple

import aiosqlite

from ..config import settings
from .auth_service import AuthService, local_now_str

# key: (default, minimum, maximum) - booleans have no range.
POLICY_LIMITS: Dict[str, Tuple[Any, Optional[int], Optional[int]]] = {
    "password_min_length": (max(8, settings.MIN_PASSWORD_LENGTH), 8, 64),
    "password_require_uppercase": (True, None, None),
    "password_require_lowercase": (True, None, None),
    "password_require_digit": (True, None, None),
    "password_require_special": (True, None, None),
    "password_history_count": (3, 0, 24),
    "password_expiry_days": (365, 1, 3650),
    "password_expiry_warning_days": (7, 0, 365),
    "password_minimum_age_days": (0, 0, 365),
    "temporary_password_expiry_hours": (24, 1, 8760),
    "lock_attempt_threshold": (5, 1, 20),
    "failed_attempt_monitoring_minutes": (15, 1, 1440),
    "lockout_duration_minutes": (30, 1, 10080),
    "automatic_unlock_enabled": (True, None, None),
}


@dataclass(frozen=True)
class PasswordPolicy:
    password_min_length: int = POLICY_LIMITS["password_min_length"][0]
    password_require_uppercase: bool = True
    password_require_lowercase: bool = True
    password_require_digit: bool = True
    password_require_special: bool = True
    password_history_count: int = 3
    password_expiry_days: int = 365
    password_expiry_warning_days: int = 7
    password_minimum_age_days: int = 0
    temporary_password_expiry_hours: int = 24
    lock_attempt_threshold: int = 5
    failed_attempt_monitoring_minutes: int = 15
    lockout_duration_minutes: int = 30
    automatic_unlock_enabled: bool = True

    def as_dict(self) -> dict:
        return asdict(self)


class PolicyError(ValueError):
    """A password or policy value that is not acceptable. The message is safe to show."""


# ---------------------------------------------------------------------------
# Settings store
# ---------------------------------------------------------------------------
def _coerce(key: str, raw: Any) -> Any:
    default, low, high = POLICY_LIMITS[key]
    if isinstance(default, bool):
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)) and raw in (0, 1):
            return bool(raw)
        if isinstance(raw, str) and raw.strip().lower() in ("true", "false", "1", "0"):
            return raw.strip().lower() in ("true", "1")
        raise PolicyError(f"{key} must be true or false")
    try:
        if isinstance(raw, bool) or (isinstance(raw, float) and not raw.is_integer()):
            raise ValueError
        value = int(raw)
    except (TypeError, ValueError):
        raise PolicyError(f"{key} must be a whole number")
    if not (low <= value <= high):
        raise PolicyError(f"{key} must be between {low} and {high}")
    return value


async def load_policy(db: aiosqlite.Connection) -> PasswordPolicy:
    cursor = await db.execute(
        f"SELECT key, value FROM system_settings WHERE key IN ({', '.join('?' for _ in POLICY_LIMITS)})",
        tuple(POLICY_LIMITS))
    values = {}
    for row in await cursor.fetchall():
        try:
            values[row[0]] = _coerce(row[0], row[1])
        except PolicyError:
            continue  # a bad stored value falls back to the default
    return PasswordPolicy(**values)


async def update_policy(db: aiosqlite.Connection, changes: Dict[str, Any],
                        updated_by: Optional[int]) -> Dict[str, Tuple[Any, Any]]:
    """Store new policy values. Returns `{key: (old, new)}` for what actually changed."""
    current = (await load_policy(db)).as_dict()
    proposed = dict(current)
    for key, raw in changes.items():
        if key not in POLICY_LIMITS:
            raise PolicyError(f"Unknown policy setting: {key}")
        proposed[key] = _coerce(key, raw)

    if proposed["password_expiry_warning_days"] > proposed["password_expiry_days"]:
        raise PolicyError("The expiry warning cannot be longer than the password expiry")
    if proposed["password_minimum_age_days"] >= proposed["password_expiry_days"]:
        raise PolicyError("The minimum password age must be shorter than the password expiry")

    changed = {k: (current[k], v) for k, v in proposed.items() if v != current[k]}
    for key, (_, new) in changed.items():
        stored = ("true" if new else "false") if isinstance(new, bool) else str(new)
        await db.execute(
            "INSERT INTO system_settings (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at, updated_by = excluded.updated_by",
            (key, stored, local_now_str(), updated_by))
    return changed


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------
def describe_policy(policy: PasswordPolicy) -> str:
    parts = [f"at least {policy.password_min_length} characters"]
    for enabled, text in ((policy.password_require_uppercase, "an uppercase letter"),
                          (policy.password_require_lowercase, "a lowercase letter"),
                          (policy.password_require_digit, "a number"),
                          (policy.password_require_special, "a special character")):
        if enabled:
            parts.append(text)
    return "Password must have " + ", ".join(parts) + "."


def complexity_problem(password: str, policy: PasswordPolicy) -> Optional[str]:
    """Why the password is not acceptable, or None."""
    if not isinstance(password, str) or len(password) < policy.password_min_length:
        return f"Password must be at least {policy.password_min_length} characters."
    if len(password.encode("utf-8")) > 72:
        return "Password is too long (maximum 72 bytes)."
    if not password.strip():
        return "Password cannot be only spaces."
    if policy.password_require_uppercase and not any(c.isupper() for c in password):
        return "Password must contain at least 1 uppercase letter."
    if policy.password_require_lowercase and not any(c.islower() for c in password):
        return "Password must contain at least 1 lowercase letter."
    if policy.password_require_digit and not any(c.isdigit() for c in password):
        return "Password must contain at least 1 number."
    if policy.password_require_special and not any(not c.isalnum() for c in password):
        return "Password must contain at least 1 special character."
    return None


async def _reuses_recent_password(db: aiosqlite.Connection, user_id: int, password: str,
                                  policy: PasswordPolicy) -> bool:
    if policy.password_history_count <= 0:
        return False
    cursor = await db.execute(
        "SELECT password_hash FROM password_history WHERE user_id = ? ORDER BY id DESC LIMIT ?",
        (user_id, policy.password_history_count))
    hashes = [row[0] for row in await cursor.fetchall()]

    def check() -> bool:
        return any(AuthService.verify_password(password, stored) for stored in hashes)

    return await asyncio.to_thread(check)


def _parse(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


async def set_password(db: aiosqlite.Connection, user_id: int, password: str, *,
                       set_by: Optional[int], temporary: bool,
                       policy: Optional[PasswordPolicy] = None,
                       enforce_minimum_age: bool = False) -> PasswordPolicy:
    """Validate and store a new password for an existing user. Does not commit.

    `temporary=True` (an administrator chose it) means the user must replace it at next
    login and it stops working after `temporary_password_expiry_hours`.
    Also clears any lockout: a fresh password is a fresh start.
    """
    policy = policy or await load_policy(db)
    problem = complexity_problem(password, policy)
    if problem:
        raise PolicyError(problem)

    row = await (await db.execute(
        "SELECT password_changed_at FROM users WHERE id = ?", (user_id,))).fetchone()
    if row is None:
        raise PolicyError("User not found")
    now = datetime.now()
    if enforce_minimum_age and policy.password_minimum_age_days > 0:
        changed_at = _parse(row[0])
        if changed_at:
            wait = (changed_at + timedelta(days=policy.password_minimum_age_days) - now).days + 1
            if changed_at + timedelta(days=policy.password_minimum_age_days) > now:
                raise PolicyError(
                    f"Password cannot be changed for {wait} more day(s) due to the minimum "
                    "password age policy.")

    if await _reuses_recent_password(db, user_id, password, policy):
        raise PolicyError(
            f"You cannot reuse your last {policy.password_history_count} password(s).")

    new_hash = await AuthService.hash_password_async(password)
    temp_expiry = (local_now_str(timedelta(hours=policy.temporary_password_expiry_hours))
                   if temporary else None)
    await db.execute(
        "UPDATE users SET password_hash = ?, must_change_password = ?, password_changed_at = ?, "
        "password_expires_at = ?, temp_password_expires_at = ?, failed_login_attempts = 0, "
        "failed_login_window_started_at = NULL, locked_until = NULL WHERE id = ?",
        (new_hash, 1 if temporary else 0, local_now_str(),
         local_now_str(timedelta(days=policy.password_expiry_days)), temp_expiry, user_id))
    await db.execute(
        "INSERT INTO password_history (user_id, password_hash, created_by) VALUES (?, ?, ?)",
        (user_id, new_hash, set_by))
    return policy


async def record_initial_password(db: aiosqlite.Connection, user_id: int, password_hash: str,
                                  policy: PasswordPolicy, created_by: Optional[int],
                                  temporary: bool = True) -> None:
    """History, expiry and temporary-password clock for a user that was just created."""
    await db.execute(
        "UPDATE users SET password_changed_at = ?, password_expires_at = ?, "
        "temp_password_expires_at = ? WHERE id = ?",
        (local_now_str(), local_now_str(timedelta(days=policy.password_expiry_days)),
         local_now_str(timedelta(hours=policy.temporary_password_expiry_hours)) if temporary else None,
         user_id))
    await db.execute(
        "INSERT INTO password_history (user_id, password_hash, created_by) VALUES (?, ?, ?)",
        (user_id, password_hash, created_by))


@dataclass
class PasswordState:
    expired: bool
    expires_in_days: Optional[int]
    warning: Optional[str]
    temporary_expired: bool
    change_required: bool


def password_state(user: Any, policy: PasswordPolicy, now: Optional[datetime] = None) -> PasswordState:
    """Where a user's password stands: expired, about to expire, or a temporary one."""
    now = now or datetime.now()
    expires_at = _parse(user["password_expires_at"])
    expired = bool(expires_at and now >= expires_at)
    days = None if expires_at is None else max(0, (expires_at - now).days)
    warning = None
    if expires_at and not expired and days <= policy.password_expiry_warning_days:
        warning = f"Your password will expire in {days} day(s)." if days else \
            "Your password expires today."
    temporary = bool(user["must_change_password"])
    temp_expires = _parse(user["temp_password_expires_at"])
    temporary_expired = bool(temporary and temp_expires and now >= temp_expires)
    return PasswordState(expired, days, warning, temporary_expired, temporary or expired)


# ---------------------------------------------------------------------------
# Lockout
# ---------------------------------------------------------------------------
async def _lock_event(db: aiosqlite.Connection, user_id: int, event_type: str,
                      attempts: int, reason: str, performed_by: Optional[int]) -> None:
    await db.execute(
        "INSERT INTO account_lock_events (user_id, event_type, attempt_count, reason, performed_by) "
        "VALUES (?, ?, ?, ?, ?)", (user_id, event_type, attempts, reason, performed_by))


def locked_until(user: Any, now: Optional[datetime] = None) -> Optional[datetime]:
    """When the lock ends, or None if the account is not locked right now.

    A lock whose time has passed still counts as locked when automatic unlock is off;
    the caller decides that with `lock_has_lapsed`.
    """
    return _parse(user["locked_until"])


def lock_has_lapsed(user: Any, policy: PasswordPolicy, now: Optional[datetime] = None) -> bool:
    until = _parse(user["locked_until"])
    return bool(until and policy.automatic_unlock_enabled and (now or datetime.now()) >= until)


def is_locked(user: Any, policy: PasswordPolicy, now: Optional[datetime] = None) -> bool:
    return _parse(user["locked_until"]) is not None and not lock_has_lapsed(user, policy, now)


async def register_failed_login(db: aiosqlite.Connection, user: Any,
                                policy: PasswordPolicy) -> Tuple[int, Optional[str]]:
    """Count a wrong password. Returns (attempts in the window, locked_until or None)."""
    now = datetime.now()
    window_start = _parse(user["failed_login_window_started_at"])
    attempts = int(user["failed_login_attempts"] or 0)
    if window_start is None or now - window_start > timedelta(
            minutes=policy.failed_attempt_monitoring_minutes):
        window_start, attempts = now, 0
    attempts += 1
    until = None
    if attempts >= policy.lock_attempt_threshold:
        until = local_now_str(timedelta(minutes=policy.lockout_duration_minutes))
        await _lock_event(db, user["id"], "LOCKED", attempts,
                          "Too many failed login attempts", None)
    await db.execute(
        "UPDATE users SET failed_login_attempts = ?, failed_login_window_started_at = ?, "
        "locked_until = ?, last_failed_login_at = ? WHERE id = ?",
        (attempts, window_start.isoformat(sep=" ", timespec="milliseconds"), until,
         local_now_str(), user["id"]))
    return attempts, until


async def clear_lock(db: aiosqlite.Connection, user: Any, reason: str,
                     performed_by: Optional[int], record_event: bool = True) -> None:
    """Reset the failed-login counters and remove any lock."""
    if record_event and user["locked_until"]:
        await _lock_event(db, user["id"], "UNLOCKED", int(user["failed_login_attempts"] or 0),
                          reason, performed_by)
    await db.execute(
        "UPDATE users SET failed_login_attempts = 0, failed_login_window_started_at = NULL, "
        "locked_until = NULL WHERE id = ?", (user["id"],))
