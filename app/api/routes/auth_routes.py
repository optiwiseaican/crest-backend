from fastapi import APIRouter, Depends, HTTPException, status, Header
from pydantic import BaseModel, EmailStr
from typing import Optional
import aiosqlite
from ...infrastructure.database import get_db
from ...services.auth_service import AuthService
from ...services.audit_service import AuditService


class LoginRequest(BaseModel):
    username: str
    password: str


class LoginResponse(BaseModel):
    access_token: str
    token_type: str
    user: dict


class CreateUserRequest(BaseModel):
    username: str
    email: EmailStr
    password: str
    role: str
    full_name: Optional[str] = None


class UserResponse(BaseModel):
    id: int
    username: str
    email: str
    role: str
    full_name: Optional[str]
    is_active: bool
    created_at: str
    last_login: Optional[str]


def get_router() -> APIRouter:
    router = APIRouter(prefix="/api/auth", tags=["authentication"])

    async def get_current_user(
        authorization: Optional[str] = Header(None),
        db: aiosqlite.Connection = Depends(get_db)
    ):
        """Dependency to get current authenticated user"""
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Not authenticated"
            )

        token = authorization.replace("Bearer ", "")
        user = await AuthService.get_current_user(db, token)

        if not user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired token"
            )

        return user

    @router.post("/login", response_model=LoginResponse)
    async def login(
        request: LoginRequest,
        db: aiosqlite.Connection = Depends(get_db)
    ):
        """Login and get access token"""
        user = await AuthService.authenticate_user(db, request.username, request.password)

        if not user:
            await AuditService.log_action(
                db=db,
                action="login_failed",
                entity_type="user",
                status="failed",
                error_message="Invalid credentials"
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect username or password"
            )

        access_token = AuthService.create_access_token(
            data={
                "user_id": user["id"],
                "username": user["username"],
                "role": user["role"]
            }
        )

        await AuthService.create_session(db, user["id"], access_token)

        await AuditService.log_action(
            db=db,
            user_id=user["id"],
            action="login",
            entity_type="user",
            entity_id=str(user["id"]),
            status="success"
        )

        return {
            "access_token": access_token,
            "token_type": "bearer",
            "user": {
                "id": user["id"],
                "username": user["username"],
                "email": user["email"],
                "role": user["role"],
                "full_name": user["full_name"]
            }
        }

    @router.post("/logout")
    async def logout(
        authorization: Optional[str] = Header(None),
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user)
    ):
        """Logout and invalidate token"""
        token = authorization.replace("Bearer ", "")
        await AuthService.logout(db, token)

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="logout",
            entity_type="user",
            entity_id=str(current_user["id"]),
            status="success"
        )

        return {"message": "Logged out successfully"}

    @router.get("/me", response_model=UserResponse)
    async def get_me(current_user: dict = Depends(get_current_user)):
        """Get current user information"""
        return current_user

    @router.post("/users", response_model=UserResponse)
    async def create_user(
        request: CreateUserRequest,
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user)
    ):
        """Create a new user (Admin/Super Admin only)"""
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to create users"
            )

        if request.role not in ["super_admin", "admin", "operator"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid role"
            )

        if request.role == "super_admin" and current_user["role"] != "super_admin":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only super admin can create super admin users"
            )

        cursor = await db.execute(
            "SELECT id FROM users WHERE username = ? OR email = ?",
            (request.username, request.email)
        )
        existing = await cursor.fetchone()
        if existing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Username or email already exists"
            )

        password_hash = AuthService.hash_password(request.password)

        cursor = await db.execute("""
            INSERT INTO users (username, email, password_hash, role, full_name, created_by, is_active)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (request.username, request.email, password_hash, request.role, request.full_name, current_user["id"], True))

        await db.commit()
        user_id = cursor.lastrowid

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="user_create",
            entity_type="user",
            entity_id=str(user_id),
            new_value=f"Created user: {request.username} with role: {request.role}",
            status="success"
        )

        cursor = await db.execute("SELECT * FROM users WHERE id = ?", (user_id,))
        user = await cursor.fetchone()

        return dict(user)

    @router.get("/users")
    async def list_users(
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user)
    ):
        """List all users (Admin/Super Admin only)"""
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to view users"
            )

        cursor = await db.execute("""
            SELECT id, username, email, role, full_name, is_active, created_at, last_login
            FROM users
            ORDER BY created_at DESC
        """)
        users = await cursor.fetchall()

        return {"users": [dict(user) for user in users]}

    @router.put("/users/{user_id}/status")
    async def update_user_status(
        user_id: int,
        is_active: bool,
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user)
    ):
        """Activate/Deactivate user (Admin/Super Admin only)"""
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to modify users"
            )

        if user_id == current_user["id"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot modify your own status"
            )

        await db.execute(
            "UPDATE users SET is_active = ? WHERE id = ?",
            (is_active, user_id)
        )
        await db.commit()

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="user_status_change",
            entity_type="user",
            entity_id=str(user_id),
            new_value=f"Set active status to: {is_active}",
            status="success"
        )

        return {"message": f"User {'activated' if is_active else 'deactivated'} successfully"}

    @router.get("/users/{user_id}")
    async def get_user(
        user_id: int,
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user)
    ):
        """Get user by ID (Admin only or own user)"""
        if user_id != current_user["id"]:
            if not AuthService.check_permission(current_user["role"], "admin"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Not authorized"
                )

        cursor = await db.execute("SELECT * FROM users WHERE id = ?", (user_id,))
        user = await cursor.fetchone()

        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        return dict(user)

    # REMOVED - Don't nest audit routes here
    # from . import audit_routes as audit_routes_module
    # audit_router = audit_routes_module.get_router(get_current_user)
    # router.include_router(audit_router)

    return router