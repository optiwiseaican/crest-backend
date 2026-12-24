import logging
import sqlite3
from datetime import datetime, timezone
from typing import Optional, Tuple

import aiosqlite
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field

from ...config import settings
from ...deps import (
    REAUTHENTICATION_VALID_SEC,
    resolve_change_reason,
    audit_session_id,
    bearer_token,
    client_info,
    get_current_user,
    public_user,
    require_permission,
    user_has_permission,
)
from ...infrastructure.database import get_db
from ...services import account_security as security
from ...services.account_security import PolicyError
from ...services.audit_policies import ReasonError, validate_reason
from ...services.audit_service import AuditService
from ...services.auth_service import (
    AuthService,
    clamp_session_timeout,
    _dummy_hash as dummy_hash,
    hash_token,
    local_now_str,
    login_throttle,
)

logger = logging.getLogger(__name__)

# Holding this permission is what makes a user an administrator.
ADMIN_PERMISSION = "manage_users"

_USER_COLUMNS = """
    u.id, u.username, u.email, u.role, u.role_id, r.display_name AS role_display_name,
    u.full_name, u.is_active, u.created_at, u.last_login, u.biometric_enrolled,
    u.session_timeout, u.must_change_password, u.password_changed_at, u.password_expires_at,
    u.temp_password_expires_at, u.failed_login_attempts, u.locked_until, u.last_failed_login_at
"""


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=150)
    password: str = Field(min_length=1, max_length=200)


class LoginResponse(BaseModel):
    access_token: str
    token_type: str
    user: dict
    session_timeout: int
    expires_at: str
    must_change_password: bool = False
    password_expires_in_days: Optional[int] = None
    password_expiry_warning: Optional[str] = None


class CreateUserRequest(BaseModel):
    username: str = Field(min_length=1, max_length=150)
    email: EmailStr
    password: str
    role: Optional[str] = None
    role_id: Optional[int] = None
    full_name: Optional[str] = Field(default=None, max_length=200)
    session_timeout: Optional[int] = None
    enable_biometric: Optional[bool] = False


class UpdateUserRequest(BaseModel):
    full_name: Optional[str] = Field(default=None, max_length=200)
    email: Optional[EmailStr] = None
    role: Optional[str] = None
    role_id: Optional[int] = None
    session_timeout: Optional[int] = None
    biometric_enrolled: Optional[bool] = None
    is_active: Optional[bool] = None
    reason: Optional[str] = Field(default=None, max_length=500)


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class ResetPasswordRequest(BaseModel):
    new_password: str
    # The user's e-mail or full name, as they gave it to the administrator.
    identity_verification: str = Field(default="", max_length=200)
    reason: Optional[str] = Field(default=None, max_length=500)


class SetupRequest(BaseModel):
    username: str = Field(min_length=3, max_length=50)
    email: str = Field(min_length=3, max_length=150)
    full_name: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=200)


class ReauthenticateRequest(BaseModel):
    password: str = Field(min_length=1, max_length=200)


class UnlockUserRequest(BaseModel):
    reason: str = Field(max_length=500)


class PasswordPolicyRequest(BaseModel):
    reason: str = Field(max_length=500)
    settings: dict


class UserStatsResponse(BaseModel):
    total_users: int
    active_users: int
    biometric_enrolled: int
    admins: int


def _utc_z(local_iso: str) -> str:
    """A local ISO timestamp from the database as UTC with a trailing Z (what clients parse)."""
    moment = datetime.fromisoformat(local_iso).astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _validate_session_timeout(value: int) -> int:
    if not (settings.MIN_SESSION_TIMEOUT_SEC <= value <= settings.MAX_SESSION_TIMEOUT_SEC):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(f"session_timeout must be between {settings.MIN_SESSION_TIMEOUT_SEC} "
                    f"and {settings.MAX_SESSION_TIMEOUT_SEC} seconds"),
        )
    return value


def _bad_request(message: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=message)


def _reason(text: Optional[str], required: bool = False) -> Optional[str]:
    """The reason for a change: the field sent, else the `X-Change-Reason` header."""
    from urllib.parse import unquote

    from ...services.audit_service import request_context
    header = request_context().get("change_reason_header")
    return resolve_change_reason(text or (unquote(header) if header else None))


def _with_account_state(user: dict, policy: security.PasswordPolicy) -> dict:
    """Add the lock and password-expiry flags an administrator needs to see."""
    user["is_locked"] = security.is_locked(user, policy)
    state = security.password_state(user, policy)
    user["password_expired"] = state.expired
    user["password_expires_in_days"] = state.expires_in_days
    return user


async def _resolve_role(db: aiosqlite.Connection, role: Optional[str],
                        role_id: Optional[int]) -> Tuple[int, str]:
    """(id, name) of an active role given its id or name, else 400."""
    if role_id is not None:
        row = await (await db.execute(
            "SELECT id, name FROM roles WHERE id = ? AND is_active = 1", (role_id,))).fetchone()
    elif role:
        row = await (await db.execute(
            "SELECT id, name FROM roles WHERE name = ? AND is_active = 1", (role.strip(),))).fetchone()
    else:
        row = None
    if not row:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown role")
    if role_id is not None and role and role.strip() != row["name"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="role and role_id refer to different roles")
    return row["id"], row["name"]


async def _role_is_admin(db: aiosqlite.Connection, role_id: Optional[int]) -> bool:
    if role_id is None:
        return False
    row = await (await db.execute("""
        SELECT 1 FROM roles r
        JOIN role_permissions rp ON rp.role_id = r.id
        WHERE r.id = ? AND r.is_active = 1 AND rp.permission_key = ? AND rp.is_granted = 1
    """, (role_id, ADMIN_PERMISSION))).fetchone()
    return row is not None


async def _other_active_admins(db: aiosqlite.Connection, user_id: int) -> int:
    row = await (await db.execute("""
        SELECT COUNT(*) FROM users u
        JOIN roles r ON r.id = u.role_id AND r.is_active = 1
        JOIN role_permissions rp ON rp.role_id = r.id
        WHERE u.is_active = 1 AND u.id != ? AND rp.permission_key = ? AND rp.is_granted = 1
    """, (user_id, ADMIN_PERMISSION))).fetchone()
    return row[0]


async def _ensure_not_last_admin(db: aiosqlite.Connection, target: aiosqlite.Row) -> None:
    """409 if `target` is the only active administrator left."""
    if not target["is_active"] or not await _role_is_admin(db, target["role_id"]):
        return
    if await _other_active_admins(db, target["id"]) == 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This is the last active administrator. Make another user an administrator first.",
        )


async def _get_user_row(db: aiosqlite.Connection, user_id: int) -> aiosqlite.Row:
    row = await (await db.execute("SELECT * FROM users WHERE id = ?", (user_id,))).fetchone()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return row


async def _public_user_by_id(db: aiosqlite.Connection, user_id: int) -> dict:
    row = await (await db.execute(
        f"SELECT {_USER_COLUMNS} FROM users u LEFT JOIN roles r ON r.id = u.role_id WHERE u.id = ?",
        (user_id,))).fetchone()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return _with_account_state(public_user(row), await security.load_policy(db))


def get_router() -> APIRouter:
    router = APIRouter(prefix="/api/auth", tags=["authentication"])
    manage_users = require_permission(ADMIN_PERMISSION)

    # ------------------------------------------------------------------
    # Session
    # ------------------------------------------------------------------
    @router.get("/setup-status")
    async def setup_status(db: aiosqlite.Connection = Depends(get_db)):
        """Whether the first administrator still has to be created (no login needed)."""
        count = (await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
        policy = await security.load_policy(db)
        return {"setup_required": count == 0, "password_rules": security.describe_policy(policy)}

    @router.post("/setup")
    async def first_run_setup(payload: SetupRequest, request: Request,
                              db: aiosqlite.Connection = Depends(get_db)):
        """Create the first administrator. Works only while there are no accounts at all."""
        client = client_info(request)
        username = payload.username.strip()
        policy = await security.load_policy(db)
        problem = security.complexity_problem(payload.password, policy)
        if len(username) < 3 or "@" not in payload.email:
            problem = "Enter a user name of at least 3 characters and a valid e-mail address."
        if problem:
            raise _bad_request(problem)
        password_hash = await AuthService.hash_password_async(payload.password)
        try:
            # IMMEDIATE: two first-run screens cannot both create an administrator.
            await db.execute("BEGIN IMMEDIATE")
            if (await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]:
                await db.rollback()
                await AuditService.log_action(
                    db=db, action="initial_setup_blocked", module="SECURITY", entity_type="user",
                    entity_id=username[:150], status="failed",
                    error_message="Setup attempted after accounts exist", best_effort=True, **client)
                raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                    detail="This system is already set up. Log in instead.")
            role = await (await db.execute("SELECT id FROM roles WHERE name = 'admin'")).fetchone()
            cursor = await db.execute(
                "INSERT INTO users (username, email, password_hash, role, role_id, full_name, is_active, "
                "session_timeout, must_change_password) VALUES (?, ?, ?, 'admin', ?, ?, 1, ?, 0)",
                (username, payload.email.strip(), password_hash, role[0], payload.full_name.strip(),
                 clamp_session_timeout(None)))
            user_id = cursor.lastrowid
            await security.record_initial_password(db, user_id, password_hash, policy, user_id,
                                                   temporary=False)
            await AuditService.log_action(
                db=db, user_id=user_id, action="initial_admin_created", entity_type="user",
                entity_id=str(user_id), new_value=f"username={username}; role=admin", status="success",
                **client)
        except HTTPException:
            raise
        except Exception:
            await db.rollback()
            raise
        return {"message": "Administrator account created. You can now log in.", "username": username}

    @router.post("/login", response_model=LoginResponse)
    async def login(
            payload: LoginRequest,
            request: Request,
            db: aiosqlite.Connection = Depends(get_db),
    ):
        """Log in with username (or email) and password."""
        client = client_info(request)
        username = payload.username.strip()
        name = username[:150]
        policy = await security.load_policy(db)
        invalid = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                                detail="Incorrect username or password")

        async def refuse(action: str, error: str, **extra) -> None:
            await AuditService.log_action(
                db=db, action=action, entity_type="user", entity_id=name, status="failed",
                error_message=error, best_effort=True, **extra, **client)

        def too_many(seconds: Optional[int]) -> HTTPException:
            if seconds:
                return HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=(f"Account locked after too many failed attempts. "
                            f"Try again in {seconds} seconds or contact an administrator."),
                    headers={"Retry-After": str(seconds)})
            return HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=("Account locked after too many failed attempts. "
                        "Contact an administrator to unlock it."))

        row = await (await db.execute(
            "SELECT * FROM users WHERE username = ? OR email = ?", (username, username))).fetchone()

        if row is None:
            # Unknown names are throttled in memory so they behave like real accounts.
            locked_for = login_throttle.seconds_locked(username)
            if locked_for:
                await refuse("login_blocked", "Too many failed attempts")
                raise too_many(locked_for)
            # Spend the same time as a real check so unknown names can't be told apart.
            await AuthService.verify_password_async(payload.password, dummy_hash())
            login_throttle.record_failure(username)
            await refuse("login_failed", "Invalid credentials")
            raise invalid

        if not row["is_active"]:
            await refuse("login_blocked_inactive", "Account is inactive")
            raise invalid

        if security.lock_has_lapsed(row, policy):
            await security.clear_lock(db, row, "Lock period ended", None)
            await AuditService.log_action(
                db=db, action="account_auto_unlocked", entity_type="user", entity_id=str(row["id"]),
                old_value=f"locked_until={row['locked_until']}", new_value="locked_until=",
                **client)
            row = await _get_user_row(db, row["id"])
        elif security.is_locked(row, policy):
            await refuse("login_blocked_locked", "Account is locked",
                         new_value=f"locked_until={row['locked_until']}")
            until = datetime.fromisoformat(row["locked_until"])
            remaining = max(1, int((until - datetime.now()).total_seconds()))
            raise too_many(remaining if policy.automatic_unlock_enabled else None)

        if not await AuthService.verify_password_async(payload.password, row["password_hash"]):
            attempts, locked_until = await security.register_failed_login(db, row, policy)
            detail = (f"attempts={attempts}; threshold={policy.lock_attempt_threshold}; "
                      f"locked_until={locked_until or ''}")
            # The counter and its audit row are committed together.
            await AuditService.log_action(
                db=db, action="login_failed_account_locked" if locked_until else "login_failed",
                entity_type="user", entity_id=name, status="failed",
                old_value=f"attempts={row['failed_login_attempts'] or 0}", new_value=detail,
                error_message="Invalid credentials", **client)
            if locked_until:
                await AuditService.log_action(
                    db=db, action="account_locked", module="SECURITY", entity_type="user",
                    entity_id=str(row["id"]), new_value=detail, status="warning",
                    error_message="Too many failed login attempts", best_effort=True, **client)
                raise too_many(policy.lockout_duration_minutes * 60
                               if policy.automatic_unlock_enabled else None)
            raise invalid

        state = security.password_state(row, policy)
        if state.temporary_expired:
            await refuse("login_blocked_temporary_password_expired", "Temporary password expired")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Your temporary password has expired. Ask an administrator to reset it.")

        login_throttle.reset(username)
        if AuthService.needs_rehash(row["password_hash"]):
            await db.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (await AuthService.hash_password_async(payload.password), row["id"]))
        await db.execute("UPDATE users SET last_login = ? WHERE id = ?", (local_now_str(), row["id"]))
        await security.clear_lock(db, row, "Successful login", None, record_event=False)
        user = dict(row)

        session_timeout = clamp_session_timeout(user.get("session_timeout"))
        access_token = AuthService.create_access_token(
            data={"user_id": user["id"]}, session_timeout=session_timeout)
        expires_local = await AuthService.create_session(
            db, user["id"], access_token, session_timeout=session_timeout, commit=False, **client)

        must_change = state.change_required
        await AuditService.log_action(
            db=db, user_id=user["id"], action="login", entity_type="user",
            entity_id=str(user["id"]),
            new_value=(f"session_timeout={session_timeout}s; password_change_required={must_change}; "
                       f"password_expired={state.expired}; "
                       f"password_expires_in_days={state.expires_in_days}"),
            status="success", session_id=audit_session_id(access_token), **client)

        return {
            "access_token": access_token,
            "token_type": "bearer",
            "session_timeout": session_timeout,
            "expires_at": _utc_z(expires_local),
            "must_change_password": must_change,
            "password_expires_in_days": state.expires_in_days,
            "password_expiry_warning": state.warning,
            "user": {
                "id": user["id"],
                "username": user["username"],
                "email": user["email"],
                "role": user["role"],
                "role_id": user["role_id"],
                "full_name": user["full_name"],
                "biometric_enrolled": bool(user.get("biometric_enrolled")),
                "session_timeout": session_timeout,
                "must_change_password": must_change,
                "permissions": await AuthService.get_user_permissions(db, user["id"]),
            },
        }

    @router.post("/logout")
    async def logout(
            request: Request,
            authorization: Optional[str] = Header(None),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """End the current session."""
        await AuthService.logout(db, bearer_token(authorization))
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="logout", entity_type="user",
            entity_id=str(current_user["id"]), status="success", best_effort=True,
            **client_info(request))
        return {"message": "Logged out successfully"}

    @router.get("/session/status")
    async def get_session_status(
            authorization: Optional[str] = Header(None),
            db: aiosqlite.Connection = Depends(get_db),
    ):
        """{valid, expired, expires_at, remaining_seconds} - 401 when the session is over."""
        token = bearer_token(authorization)
        if not token:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

        session_status = await AuthService.check_session_validity(db, token)
        if not session_status["valid"]:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                                detail="Session expired or invalid")
        return session_status

    @router.post("/session/refresh")
    async def refresh_session(
            request: Request,
            authorization: Optional[str] = Header(None),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """Swap the current token for a new one with a fresh expiry."""
        old_token = bearer_token(authorization)
        session_timeout = clamp_session_timeout(current_user.get("session_timeout"))
        new_token = AuthService.create_access_token(
            data={"user_id": current_user["id"]}, session_timeout=session_timeout)

        # One transaction: the old session only ends if the new one is stored.
        client = client_info(request)
        try:
            await db.execute("UPDATE sessions SET is_active = FALSE WHERE token = ?",
                             (hash_token(old_token),))
            expires_local = await AuthService.create_session(
                db, current_user["id"], new_token, session_timeout=session_timeout,
                commit=False, **client)
            await db.commit()
        except Exception:
            await db.rollback()
            raise

        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="session_refresh", entity_type="session",
            new_value=f"Session extended by {session_timeout}s", status="success",
            best_effort=True, **client)

        return {
            "access_token": new_token,
            "token_type": "bearer",
            "session_timeout": session_timeout,
            "expires_at": _utc_z(expires_local),
            "message": "Session refreshed successfully",
        }

    @router.get("/me")
    async def get_me(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """The logged-in user, their session expiry and their permission keys."""
        me = public_user(current_user)
        me["permissions"] = await AuthService.get_user_permissions(db, current_user["id"])
        return me

    @router.post("/change-password")
    async def change_password(
            payload: ChangePasswordRequest,
            request: Request,
            authorization: Optional[str] = Header(None),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """Change your own password. Your other sessions are ended."""
        client = client_info(request)
        row = await _get_user_row(db, current_user["id"])

        if not await AuthService.verify_password_async(payload.current_password, row["password_hash"]):
            await AuditService.log_action(
                db=db, user_id=current_user["id"], action="password_change", entity_type="user",
                entity_id=str(current_user["id"]), status="failed",
                error_message="Current password incorrect", best_effort=True, **client)
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="Current password is incorrect")

        forced = bool(row["must_change_password"])
        try:
            if payload.new_password == payload.current_password:
                raise PolicyError("New password must be different from the current password")
            # A forced change is never held back by the minimum password age.
            await security.set_password(
                db, current_user["id"], payload.new_password, set_by=current_user["id"],
                temporary=False, enforce_minimum_age=not forced)
        except PolicyError as exc:
            await db.rollback()
            await AuditService.log_action(
                db=db, user_id=current_user["id"], action="password_change_rejected",
                entity_type="user", entity_id=str(current_user["id"]), status="failed",
                error_message=str(exc), best_effort=True, **client)
            raise _bad_request(str(exc))

        await AuthService.end_user_sessions(db, current_user["id"],
                                            except_token=bearer_token(authorization))
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="password_change", entity_type="user",
            entity_id=str(current_user["id"]),
            new_value=f"forced_change={forced}; other_sessions_ended=True", status="success", **client)
        return {"message": "Password changed successfully"}

    @router.post("/reauthenticate")
    async def reauthenticate(
            payload: ReauthenticateRequest,
            request: Request,
            authorization: Optional[str] = Header(None),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """Confirm your password before a sensitive action. Valid for a few minutes."""
        client = client_info(request)
        row = await _get_user_row(db, current_user["id"])
        policy = await security.load_policy(db)
        if security.is_locked(row, policy):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This account is locked.")
        if not await AuthService.verify_password_async(payload.password, row["password_hash"]):
            attempts, locked_until = await security.register_failed_login(db, row, policy)
            await AuditService.log_action(
                db=db, user_id=current_user["id"], action="reauthentication_failed",
                entity_type="user", entity_id=str(current_user["id"]), status="failed",
                new_value=f"attempts={attempts}; locked_until={locked_until or ''}",
                error_message="Incorrect password", **client)
            # 400, not 401: the session itself is still valid.
            raise _bad_request("Incorrect password.")
        await security.clear_lock(db, row, "Successful re-authentication", None, record_event=False)
        await db.execute("UPDATE sessions SET reauthenticated_at = ? WHERE token = ?",
                         (local_now_str(), hash_token(bearer_token(authorization))))
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="reauthentication_success",
            entity_type="user", entity_id=str(current_user["id"]), status="success", **client)
        return {"message": "Password confirmed", "valid_for_seconds": REAUTHENTICATION_VALID_SEC}

    # ------------------------------------------------------------------
    # User management (needs the manage_users permission)
    # ------------------------------------------------------------------
    @router.post("/users")
    async def create_user(
            payload: CreateUserRequest,
            request: Request,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(manage_users),
    ):
        """Create a user. Give the role as `role` (name) or `role_id`."""
        username = payload.username.strip()
        if not username:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Username is required")
        policy = await security.load_policy(db)
        problem = security.complexity_problem(payload.password, policy)
        if problem:
            raise _bad_request(problem)
        role_id, role_name = await _resolve_role(db, payload.role, payload.role_id)
        session_timeout = _validate_session_timeout(
            payload.session_timeout if payload.session_timeout is not None
            else settings.DEFAULT_SESSION_TIMEOUT_SEC)

        duplicate = await (await db.execute(
            "SELECT 1 FROM users WHERE username = ? OR email = ?", (username, payload.email))).fetchone()
        if duplicate:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                detail="Username or email already exists")

        password_hash = await AuthService.hash_password_async(payload.password)
        try:
            cursor = await db.execute("""
                INSERT INTO users (username, email, password_hash, role, role_id, full_name, created_by,
                                   is_active, session_timeout, biometric_enrolled, must_change_password)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 1)
            """, (username, payload.email, password_hash, role_name, role_id, payload.full_name,
                  current_user["id"], session_timeout, bool(payload.enable_biometric)))
        except sqlite3.IntegrityError:
            await db.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                detail="Username or email already exists")
        user_id = cursor.lastrowid
        # The password an administrator chose is temporary: it must be replaced at first login.
        await security.record_initial_password(db, user_id, password_hash, policy, current_user["id"])

        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="user_create", entity_type="user",
            entity_id=str(user_id),
            new_value=(f"username={username}; email={payload.email}; role={role_name}; "
                       f"session_timeout={session_timeout}s; temporary_password=True"),
            status="success", **client_info(request))
        return await _public_user_by_id(db, user_id)

    @router.get("/users")
    async def list_users(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(manage_users),
    ):
        cursor = await db.execute(
            f"SELECT {_USER_COLUMNS} FROM users u LEFT JOIN roles r ON r.id = u.role_id "
            "ORDER BY u.created_at DESC")
        policy = await security.load_policy(db)
        return {"users": [_with_account_state(public_user(row), policy)
                          for row in await cursor.fetchall()]}

    @router.get("/users/stats", response_model=UserStatsResponse)
    async def get_user_stats(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(manage_users),
    ):
        row = await (await db.execute("""
            SELECT COUNT(*),
                   COALESCE(SUM(CASE WHEN is_active THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN biometric_enrolled THEN 1 ELSE 0 END), 0)
            FROM users
        """)).fetchone()
        admins = await (await db.execute("""
            SELECT COUNT(*) FROM users u
            JOIN role_permissions rp ON rp.role_id = u.role_id
            WHERE rp.permission_key = ? AND rp.is_granted = 1
        """, (ADMIN_PERMISSION,))).fetchone()
        return {
            "total_users": row[0],
            "active_users": row[1],
            "biometric_enrolled": row[2],
            "admins": admins[0],
        }

    @router.put("/users/{user_id}/status")
    async def update_user_status(
            user_id: int,
            is_active: bool,
            request: Request,
            reason: Optional[str] = None,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(manage_users),
    ):
        """Activate or deactivate a user (`?is_active=true|false`, optional `&reason=`)."""
        reason = _reason(reason)
        target = await _get_user_row(db, user_id)
        if user_id == current_user["id"]:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="You cannot change your own status")
        if not is_active:
            await _ensure_not_last_admin(db, target)

        if bool(target["is_active"]) == is_active:
            return {"message": f"User is already {'active' if is_active else 'inactive'}"}
        await db.execute("UPDATE users SET is_active = ? WHERE id = ?", (is_active, user_id))
        if is_active:
            await security.clear_lock(db, target, "Account reactivated", current_user["id"])
        else:
            await AuthService.end_user_sessions(db, user_id)
        await AuditService.log_action(
            db=db, user_id=current_user["id"],
            action="user_reactivated" if is_active else "user_deactivated", entity_type="user",
            entity_id=str(user_id), old_value=f"active={bool(target['is_active'])}",
            new_value=f"active={is_active}", reason=reason, status="success",
            **client_info(request))
        return {"message": f"User {'activated' if is_active else 'deactivated'} successfully"}

    @router.put("/users/{user_id}/password")
    async def reset_user_password(
            user_id: int,
            payload: ResetPasswordRequest,
            request: Request,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(manage_users),
    ):
        """Set a new password for a user. They are logged out and must change it at next login."""
        target = await _get_user_row(db, user_id)
        reason = _reason(payload.reason)

        async def refuse(message: str) -> HTTPException:
            await db.rollback()
            await AuditService.log_action(
                db=db, user_id=current_user["id"], action="password_reset_rejected",
                entity_type="user", entity_id=str(user_id), status="failed",
                error_message=message, best_effort=True, **client_info(request))
            return _bad_request(message)

        if user_id == current_user["id"]:
            # Resetting yourself here would skip the check of the current password.
            raise await refuse("Use Change password for your own account")
        identity = payload.identity_verification.strip().casefold()
        known = {(target[key] or "").strip().casefold() for key in ("email", "full_name")} - {""}
        if identity not in known:
            raise await refuse("Identity check failed: enter the e-mail address or full name "
                               "registered for this user")
        try:
            policy = await security.set_password(
                db, user_id, payload.new_password, set_by=current_user["id"], temporary=True)
        except PolicyError as exc:
            raise await refuse(str(exc))
        if target["locked_until"]:
            await security.clear_lock(db, target, "Password reset by administrator", current_user["id"])
        await AuthService.end_user_sessions(db, user_id)
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="password_reset", entity_type="user",
            entity_id=str(user_id), reason=reason,
            new_value=(f"must_change_at_login=True; identity_verified=True; "
                       f"expires_in_hours={policy.temporary_password_expiry_hours}; "
                       f"sessions_ended=True"),
            status="success", **client_info(request))
        return {"message": "Password updated successfully"}

    @router.put("/users/{user_id}")
    async def update_user(
            user_id: int,
            payload: UpdateUserRequest,
            request: Request,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(manage_users),
    ):
        """Update a user. Only fields that are sent and actually differ are changed."""
        reason = _reason(payload.reason)
        target = await _get_user_row(db, user_id)
        own = user_id == current_user["id"]
        changes = {}
        end_sessions = False

        if payload.full_name is not None and payload.full_name != target["full_name"]:
            changes["full_name"] = payload.full_name

        if payload.email is not None and payload.email != target["email"]:
            taken = await (await db.execute(
                "SELECT 1 FROM users WHERE email = ? AND id != ?", (payload.email, user_id))).fetchone()
            if taken:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                    detail="Email already in use")
            changes["email"] = payload.email

        if payload.role is not None or payload.role_id is not None:
            role_id, role_name = await _resolve_role(db, payload.role, payload.role_id)
            if role_id != target["role_id"]:
                if own:
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                        detail="You cannot change your own role")
                if not await _role_is_admin(db, role_id):
                    await _ensure_not_last_admin(db, target)
                changes["role"] = role_name
                changes["role_id"] = role_id
                end_sessions = True

        if payload.session_timeout is not None and payload.session_timeout != target["session_timeout"]:
            changes["session_timeout"] = _validate_session_timeout(payload.session_timeout)
            # The new timeout applies from the next login; other people are logged out now.
            end_sessions = end_sessions or not own

        if (payload.biometric_enrolled is not None
                and bool(payload.biometric_enrolled) != bool(target["biometric_enrolled"])):
            changes["biometric_enrolled"] = bool(payload.biometric_enrolled)

        if payload.is_active is not None and bool(payload.is_active) != bool(target["is_active"]):
            if own:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                    detail="You cannot deactivate your own account")
            if not payload.is_active:
                await _ensure_not_last_admin(db, target)
                end_sessions = True
            changes["is_active"] = bool(payload.is_active)

        if not changes:
            return {"message": "No changes made", "user": await _public_user_by_id(db, user_id)}

        assignments = ", ".join(f"{column} = ?" for column in changes)  # column names are ours
        try:
            await db.execute(f"UPDATE users SET {assignments} WHERE id = ?",
                             (*changes.values(), user_id))
        except sqlite3.IntegrityError:
            await db.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already in use")
        if end_sessions:
            await AuthService.end_user_sessions(db, user_id)

        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="user_update", entity_type="user",
            entity_id=str(user_id),
            old_value="; ".join(f"{k}={target[k]}" for k in changes),
            new_value="; ".join(f"{k}={v}" for k, v in changes.items()),
            changes={k: (target[k], v) for k, v in changes.items()},
            reason=reason, status="success", **client_info(request))
        return {"message": "User updated successfully", "user": await _public_user_by_id(db, user_id)}

    @router.post("/users/{user_id}/unlock")
    async def unlock_user(
            user_id: int,
            payload: UnlockUserRequest,
            request: Request,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(manage_users),
    ):
        """Remove a lockout and reset the failed-login counter. A reason is mandatory."""
        reason = _reason(payload.reason, required=True)
        target = await _get_user_row(db, user_id)
        if not target["locked_until"] and not (target["failed_login_attempts"] or 0):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This account is not locked")
        await security.clear_lock(db, target, reason, current_user["id"])
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="user_unlocked", entity_type="user",
            entity_id=str(user_id),
            old_value=(f"locked_until={target['locked_until'] or ''}; "
                       f"failed_login_attempts={target['failed_login_attempts'] or 0}"),
            new_value="locked_until=; failed_login_attempts=0",
            reason=reason, status="success", **client_info(request))
        return {"message": "Account unlocked", "user": await _public_user_by_id(db, user_id)}

    @router.get("/users/{user_id}/lock-events")
    async def get_lock_events(
            user_id: int,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(manage_users),
    ):
        """Every time this account was locked or unlocked, newest first."""
        await _get_user_row(db, user_id)
        cursor = await db.execute("""
            SELECT e.id, e.event_type, e.attempt_count, e.reason, e.created_at,
                   e.performed_by, u.username AS performed_by_username
            FROM account_lock_events e LEFT JOIN users u ON u.id = e.performed_by
            WHERE e.user_id = ? ORDER BY e.id DESC LIMIT 200
        """, (user_id,))
        return {"events": [dict(row) for row in await cursor.fetchall()]}

    @router.get("/password-policy")
    async def get_password_policy(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """The password and lockout rules in force. Any signed-in user may read them."""
        policy = await security.load_policy(db)
        return {
            "settings": policy.as_dict(),
            "limits": {key: {"default": default, "min": low, "max": high}
                       for key, (default, low, high) in security.POLICY_LIMITS.items()},
            "description": security.describe_policy(policy),
        }

    @router.put("/password-policy")
    async def update_password_policy(
            payload: PasswordPolicyRequest,
            request: Request,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(manage_users),
    ):
        """Change password and lockout rules. Needs a reason; each changed value is audited."""
        reason = _reason(payload.reason, required=True)
        try:
            changed = await security.update_policy(db, payload.settings, current_user["id"])
        except PolicyError as exc:
            await db.rollback()
            raise _bad_request(str(exc))
        if not changed:
            return {"message": "No changes made", "settings": (await security.load_policy(db)).as_dict()}
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="password_policy_updated",
            module="SYSTEM_SETTINGS", entity_type="settings", entity_id="password_policy",
            old_value="; ".join(f"{k}={old}" for k, (old, _) in changed.items()),
            new_value="; ".join(f"{k}={new}" for k, (_, new) in changed.items()),
            changes=changed, reason=reason, require_reason=True, status="success",
            **client_info(request))
        return {"message": "Password policy updated",
                "settings": (await security.load_policy(db)).as_dict()}

    @router.delete("/users/{user_id}")
    async def delete_user(
            user_id: int,
            request: Request,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(manage_users),
    ):
        """Delete a user who has never done anything. Users with history can only be deactivated,
        so audit trails, logs and calibrations keep pointing at a real person."""
        target = await _get_user_row(db, user_id)
        if user_id == current_user["id"]:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="You cannot delete your own account")
        await _ensure_not_last_admin(db, target)

        history = await (await db.execute("""
            SELECT (SELECT COUNT(*) FROM audit_logs WHERE user_id = :id)
                 + (SELECT COUNT(*) FROM all_logs WHERE user_id = :id)
                 + (SELECT COUNT(*) FROM temporary_logs WHERE user_id = :id)
                 + (SELECT COUNT(*) FROM calibrations WHERE performed_by = :id)
                 + (SELECT COUNT(*) FROM electronic_signatures WHERE user_id = :id)
                 + (SELECT COUNT(*) FROM alerts WHERE acknowledged_by = :id OR resolved_by = :id)
        """, {"id": user_id})).fetchone()
        if history[0]:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This user has recorded activity and cannot be deleted. Deactivate the account instead.",
            )

        try:
            await db.execute("UPDATE users SET created_by = NULL WHERE created_by = ?", (user_id,))
            await db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            await db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        except sqlite3.IntegrityError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This user is referenced by other records and cannot be deleted. Deactivate the account instead.",
            )
        await AuditService.log_action(
            db=db, user_id=current_user["id"], action="user_delete", entity_type="user",
            entity_id=str(user_id), old_value=f"Deleted user: {target['username']}",
            status="success", **client_info(request))
        return {"message": "User deleted successfully"}

    @router.get("/users/{user_id}")
    async def get_user(
            user_id: int,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """A user's details: your own, or anyone's with manage_users."""
        if user_id != current_user["id"] and not await user_has_permission(db, current_user, ADMIN_PERMISSION):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")
        return await _public_user_by_id(db, user_id)

    @router.get("/users/{user_id}/permissions")
    async def get_user_permissions(
            user_id: int,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user),
    ):
        """Permission keys of a user: your own, or anyone's with manage_users."""
        if user_id != current_user["id"]:
            if not await user_has_permission(db, current_user, ADMIN_PERMISSION):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")
            await _get_user_row(db, user_id)
        return {"permissions": await AuthService.get_user_permissions(db, user_id)}

    @router.get("/permissions")
    async def get_module_permissions(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(manage_users),
    ):
        """Legacy coarse module-access matrix, grouped by role name."""
        cursor = await db.execute(
            "SELECT role, module_name, access_level FROM module_permissions ORDER BY role, module_name")
        result: dict = {}
        for row in await cursor.fetchall():
            result.setdefault(row["role"], {})[row["module_name"]] = row["access_level"]
        return result

    return router

