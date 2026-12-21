"""Shared FastAPI dependencies: authentication and permission checks.

Every route that needs a logged-in user should depend on `get_current_user`,
and every route that changes or exposes protected data should depend on
`require_permission("<permission_key>")`. Permission keys are the ones defined
in `app/models/role.py` and stored per role in the `role_permissions` table.
"""
import hashlib
from datetime import datetime
import logging
from typing import Callable, Optional

import aiosqlite
from fastapi import Depends, Header, HTTPException, Request, status

from .config import settings
from .infrastructure.database import get_db
from .services.audit_service import AuditService, set_request_context
from .services.auth_service import AuthService

logger = logging.getLogger(__name__)

# Columns that must never leave the server.
_PRIVATE_USER_FIELDS = ("password_hash", "biometric_data")


# SQLite stores booleans as 0/1; clients get real JSON booleans.
_BOOLEAN_USER_FIELDS = ("is_active", "biometric_enrolled", "must_change_password")


def public_user(user: dict) -> dict:
    """Copy of a user row that is safe to return to a client."""
    safe = {k: v for k, v in dict(user).items() if k not in _PRIVATE_USER_FIELDS}
    for field in _BOOLEAN_USER_FIELDS:
        if field in safe:
            safe[field] = bool(safe[field])
    return safe


def _bearer_token(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


async def user_from_token(db: aiosqlite.Connection, token: Optional[str]) -> Optional[dict]:
    """Resolve a raw token to a sanitised user dict, or None. Used by the WebSocket."""
    if not token:
        return None
    user = await AuthService.get_current_user(db, token)
    return public_user(user) if user else None


async def audit_request_context(request: Request) -> None:
    """Record the caller's address for every audit row written while serving this request."""
    set_request_context(**client_info(request),
                        change_reason_header=request.headers.get("x-change-reason"))


def audit_session_id(token: str) -> str:
    """Short, non-reversible label for a session, safe to store in the audit trail."""
    return hashlib.sha256(("audit-session:" + token).encode("utf-8")).hexdigest()[:16]


# What a user with a temporary or expired password may still call.
_PASSWORD_CHANGE_ALLOWED_PATHS = frozenset({
    "/api/auth/me", "/api/auth/logout", "/api/auth/change-password",
    "/api/auth/session/status", "/api/auth/session/refresh", "/api/auth/password-policy",
})
PASSWORD_CHANGE_REQUIRED = "PASSWORD_CHANGE_REQUIRED"


def password_change_required(user: dict) -> bool:
    """True for a temporary password (set by an administrator) or an expired one."""
    if user.get("must_change_password"):
        return True
    expires_at = user.get("password_expires_at")
    if not expires_at:
        return False
    try:
        return datetime.now() >= datetime.fromisoformat(str(expires_at))
    except ValueError:
        return False


async def get_current_user(
        request: Request,
        authorization: Optional[str] = Header(None),
        db: aiosqlite.Connection = Depends(get_db),
        _context: None = Depends(audit_request_context),
) -> dict:
    """The authenticated user, or 401.

    While the user's password is temporary or expired, everything except changing it
    is refused with 403 (header `X-Reason: PASSWORD_CHANGE_REQUIRED`).
    """
    from .services import backup_service

    if backup_service.restore_active() and "/restore" not in request.url.path:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="A system restore is in progress. Try again in a moment.",
            headers={"Retry-After": "15"})
    token = _bearer_token(authorization)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user = await user_from_token(db, token)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    set_request_context(session_id=audit_session_id(token))
    if password_change_required(user):
        user["must_change_password"] = True
        if (settings.ENFORCE_PASSWORD_CHANGE
                and request.url.path.rstrip("/") not in _PASSWORD_CHANGE_ALLOWED_PATHS):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You must change your password before you can continue.",
                headers={"X-Reason": PASSWORD_CHANGE_REQUIRED},
            )
    return user


async def user_has_permission(db: aiosqlite.Connection, user: dict, *permission_keys: str) -> bool:
    """True if the user's role grants at least one of the given permission keys."""
    granted = await AuthService.get_user_permissions(db, user["id"])
    return any(key in granted for key in permission_keys)


# A user who keeps trying things they may not do is escalated in the audit trail.
UNAUTHORIZED_ATTEMPT_THRESHOLD = 3
UNAUTHORIZED_ATTEMPT_WINDOW_MIN = 60


async def record_denied_access(db: aiosqlite.Connection, user: dict, request,
                               permission_keys: tuple) -> None:
    """Write a refused action to the audit trail. Never raises: the 403 must still be sent."""
    try:
        earlier = (await (await db.execute(
            "SELECT COUNT(*) FROM audit_logs WHERE user_id = ? "
            "AND action IN ('permission_denied', 'unauthorized_access_escalated') "
            "AND timestamp_utc >= STRFTIME('%Y-%m-%d %H:%M:%f', 'now', ?)",
            (user["id"], f"-{UNAUTHORIZED_ATTEMPT_WINDOW_MIN} minutes"))).fetchone())[0]
        attempts = earlier + 1
        escalated = attempts >= UNAUTHORIZED_ATTEMPT_THRESHOLD
        url = getattr(request, "url", None)
        await AuditService.log_action(
            db=db, user_id=user["id"], module="SECURITY", entity_type="security",
            action="unauthorized_access_escalated" if escalated else "permission_denied",
            entity_id=f"{getattr(request, 'method', '')} {getattr(url, 'path', '')}".strip()[:200],
            new_value=(f"required={'|'.join(permission_keys)}; attempts_in_window={attempts}; "
                       f"threshold={UNAUTHORIZED_ATTEMPT_THRESHOLD}; "
                       f"window_minutes={UNAUTHORIZED_ATTEMPT_WINDOW_MIN}"),
            error_message="Permission denied", status="failed", best_effort=True)
    except Exception:
        logger.exception("Could not record a denied action for user %s", user.get("id"))


def require_permission(*permission_keys: str) -> Callable:
    """Dependency factory: the current user must hold at least one of the keys, else 403.

    Usage:
        @router.post("/start")
        async def start(current_user: dict = Depends(require_permission("perform_calibration"))):
    """
    if not permission_keys:
        raise ValueError("require_permission needs at least one permission key")

    async def _dependency(
            request: Request,
            current_user: dict = Depends(get_current_user),
            db: aiosqlite.Connection = Depends(get_db),
    ) -> dict:
        if not await user_has_permission(db, current_user, *permission_keys):
            await record_denied_access(db, current_user, request, permission_keys)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to perform this action",
            )
        return current_user

    return _dependency


CHANGE_REASON_REQUIRED = "CHANGE_REASON_REQUIRED"


def resolve_change_reason(explicit: Optional[str] = None) -> Optional[str]:
    """The validated reason for a change: the one given, else the request's
    `X-Change-Reason` header. 400 when it is missing (and required) or too short/long."""
    from .services.audit_policies import ReasonError, validate_reason
    from .services.audit_service import request_context

    text = (explicit or "").strip() or request_context().get("reason")
    if not text:
        if not settings.REQUIRE_CHANGE_REASONS:
            return None
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A reason for this change is required (10 to 500 characters).",
            headers={"X-Reason": CHANGE_REASON_REQUIRED})
    try:
        return validate_reason(text)
    except ReasonError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc),
                            headers={"X-Reason": CHANGE_REASON_REQUIRED})


async def require_change_reason(
        x_change_reason: Optional[str] = Header(None),
        _context: None = Depends(audit_request_context),
) -> Optional[str]:
    """Dependency: this change needs a reason. It is stored on the audit record that
    the endpoint writes. The header value may be percent-encoded."""
    from urllib.parse import unquote

    from .services.audit_service import set_request_context

    reason = resolve_change_reason(unquote(x_change_reason) if x_change_reason else None)
    set_request_context(reason=reason)
    return reason


REAUTHENTICATION_REQUIRED = "REAUTHENTICATION_REQUIRED"
REAUTHENTICATION_VALID_SEC = 300


def require_recent_reauth(max_age_sec: int = REAUTHENTICATION_VALID_SEC) -> Callable:
    """Dependency factory: the caller confirmed their password (POST /api/auth/reauthenticate)
    within the last `max_age_sec` seconds, else 403 with `X-Reason: REAUTHENTICATION_REQUIRED`.
    """
    async def _dependency(
            authorization: Optional[str] = Header(None),
            current_user: dict = Depends(get_current_user),
            db: aiosqlite.Connection = Depends(get_db),
    ) -> dict:
        from .services.auth_service import hash_token

        token = _bearer_token(authorization)
        row = await (await db.execute(
            "SELECT reauthenticated_at FROM sessions WHERE token = ? AND is_active = TRUE",
            (hash_token(token),))).fetchone()
        confirmed = None
        if row and row[0]:
            try:
                confirmed = datetime.fromisoformat(str(row[0]))
            except ValueError:
                confirmed = None
        if confirmed is None or (datetime.now() - confirmed).total_seconds() > max_age_sec:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Please confirm your password to continue.",
                headers={"X-Reason": REAUTHENTICATION_REQUIRED},
            )
        return current_user

    return _dependency


def bearer_token(authorization: Optional[str]) -> Optional[str]:
    """The token from an `Authorization: Bearer <token>` header value, or None."""
    return _bearer_token(authorization)


def client_info(request) -> dict:
    """`ip_address` / `user_agent` of the caller, ready to pass to AuditService.log_action."""
    client = getattr(request, "client", None)
    headers = getattr(request, "headers", {}) or {}
    return {
        "ip_address": client.host if client else None,
        "user_agent": (headers.get("user-agent") or "")[:300] or None,
    }
