from fastapi import APIRouter, Depends, HTTPException, status, Header
from pydantic import BaseModel, EmailStr
from typing import Optional, List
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
    session_timeout: int
    expires_at: str


class CreateUserRequest(BaseModel):
    username: str
    email: EmailStr
    password: str
    role: str
    full_name: Optional[str] = None
    session_timeout: Optional[int] = 3600
    enable_biometric: Optional[bool] = False


class UpdateUserRequest(BaseModel):
    full_name: Optional[str] = None
    email: Optional[EmailStr] = None
    role: Optional[str] = None
    session_timeout: Optional[int] = None
    biometric_enrolled: Optional[bool] = None
    is_active: Optional[bool] = None


class UserStatsResponse(BaseModel):
    total_users: int
    active_users: int
    biometric_enrolled: int
    admins: int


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
        """Login and get access token with session timeout"""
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

        # Get user's session timeout setting
        session_timeout = user.get("session_timeout", 3600)

        # Create token with custom timeout
        access_token = AuthService.create_access_token(
            data={
                "user_id": user["id"],
                "username": user["username"],
                "role": user["role"]
            },
            session_timeout=session_timeout
        )

        # Create session in database
        await AuthService.create_session(
            db,
            user["id"],
            access_token,
            session_timeout=session_timeout
        )

        await AuditService.log_action(
            db=db,
            user_id=user["id"],
            action="login",
            entity_type="user",
            entity_id=str(user["id"]),
            new_value=f"Session timeout: {session_timeout}s",
            status="success"
        )

        # Calculate expires_at for response
        from datetime import datetime, timedelta
        expires_at = (datetime.utcnow() + timedelta(seconds=session_timeout)).isoformat() + "Z"

        return {
            "access_token": access_token,
            "token_type": "bearer",
            "session_timeout": session_timeout,
            "expires_at": expires_at,
            "user": {
                "id": user["id"],
                "username": user["username"],
                "email": user["email"],
                "role": user["role"],
                "full_name": user["full_name"],
                "biometric_enrolled": user.get("biometric_enrolled", False),
                "session_timeout": session_timeout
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

    @router.get("/session/status")
    async def get_session_status(
            authorization: Optional[str] = Header(None),
            db: aiosqlite.Connection = Depends(get_db)
    ):
        """
        Get current session status and remaining time

        Returns:
            {
                "valid": bool,
                "expired": bool,
                "expires_at": str (ISO format),
                "remaining_seconds": int
            }
        """
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Not authenticated"
            )

        token = authorization.replace("Bearer ", "")
        session_status = await AuthService.check_session_validity(db, token)

        if not session_status["valid"]:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session expired or invalid"
            )

        return session_status

    @router.post("/session/refresh")
    async def refresh_session(
            authorization: Optional[str] = Header(None),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user)
    ):
        """
        Refresh/extend current session
        
        Returns new token with fresh expiration time
        """
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Not authenticated"
            )

        old_token = authorization.replace("Bearer ", "")
        
        # Get user's session timeout setting
        session_timeout = current_user.get("session_timeout", 3600)
        
        # Create new token with fresh expiration
        new_token = AuthService.create_access_token(
            data={
                "user_id": current_user["id"],
                "username": current_user["username"],
                "role": current_user["role"]
            },
            session_timeout=session_timeout
        )
        
        # Invalidate old session
        await db.execute(
            "UPDATE sessions SET is_active = FALSE WHERE token = ?",
            (old_token,)
        )
        
        # Create new session
        await AuthService.create_session(
            db,
            current_user["id"],
            new_token,
            session_timeout=session_timeout
        )
        
        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="session_refresh",
            entity_type="session",
            new_value=f"Session extended by {session_timeout}s",
            status="success"
        )
        
        # Calculate new expires_at
        from datetime import datetime, timedelta
        expires_at = (datetime.utcnow() + timedelta(seconds=session_timeout)).isoformat() + "Z"
        
        return {
            "access_token": new_token,
            "token_type": "bearer",
            "session_timeout": session_timeout,
            "expires_at": expires_at,
            "message": "Session refreshed successfully"
        }

    @router.get("/me")
    async def get_me(current_user: dict = Depends(get_current_user)):
        """Get current user information with session details"""
        return current_user

    @router.post("/users")
    async def create_user(
            request: CreateUserRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user)
    ):
        """Create a new user (Admin only)"""
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to create users"
            )

        if request.role not in ["admin", "lab_tech", "viewer"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid role. Must be 'admin', 'lab_tech', or 'viewer'"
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
                                  INSERT INTO users (username, email, password_hash, role, full_name, created_by,
                                                     is_active,
                                                     session_timeout, biometric_enrolled)
                                  VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                  """, (request.username, request.email, password_hash, request.role, request.full_name,
                                        current_user["id"], True, request.session_timeout, request.enable_biometric))

        await db.commit()
        user_id = cursor.lastrowid

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="user_create",
            entity_type="user",
            entity_id=str(user_id),
            new_value=f"Created user: {request.username} with role: {request.role}, session_timeout: {request.session_timeout}s",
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
        """List all users (Admin only)"""
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to view users"
            )

        cursor = await db.execute("""
                                  SELECT id,
                                         username,
                                         email,
                                         role,
                                         full_name,
                                         is_active,
                                         created_at,
                                         last_login,
                                         biometric_enrolled,
                                         session_timeout
                                  FROM users
                                  ORDER BY created_at DESC
                                  """)
        users = await cursor.fetchall()

        return {"users": [dict(user) for user in users]}

    @router.get("/users/stats", response_model=UserStatsResponse)
    async def get_user_stats(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user)
    ):
        """Get user statistics (Admin only)"""
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized"
            )

        # Total users
        cursor = await db.execute("SELECT COUNT(*) as count FROM users")
        total_users = (await cursor.fetchone())["count"]

        # Active users
        cursor = await db.execute("SELECT COUNT(*) as count FROM users WHERE is_active = TRUE")
        active_users = (await cursor.fetchone())["count"]

        # Biometric enrolled
        cursor = await db.execute("SELECT COUNT(*) as count FROM users WHERE biometric_enrolled = TRUE")
        biometric_enrolled = (await cursor.fetchone())["count"]

        # Admins
        cursor = await db.execute("SELECT COUNT(*) as count FROM users WHERE role = 'admin'")
        admins = (await cursor.fetchone())["count"]

        return {
            "total_users": total_users,
            "active_users": active_users,
            "biometric_enrolled": biometric_enrolled,
            "admins": admins
        }

    @router.put("/users/{user_id}/status")
    async def update_user_status(
            user_id: int,
            is_active: bool,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user)
    ):
        """Activate/Deactivate user (Admin only)"""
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

        # If deactivating, logout all active sessions
        if not is_active:
            await db.execute(
                "UPDATE sessions SET is_active = FALSE WHERE user_id = ?",
                (user_id,)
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

    @router.put("/users/{user_id}")
    async def update_user(
            user_id: int,
            request: UpdateUserRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user)
    ):
        """Update user details (Admin only)"""
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to modify users"
            )

        updates = []
        values = []

        if request.full_name is not None:
            updates.append("full_name = ?")
            values.append(request.full_name)

        if request.email is not None:
            updates.append("email = ?")
            values.append(request.email)

        if request.role is not None:
            if request.role not in ["admin", "lab_tech", "viewer"]:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid role"
                )
            updates.append("role = ?")
            values.append(request.role)

        if request.session_timeout is not None:
            updates.append("session_timeout = ?")
            values.append(request.session_timeout)

            # Logout user to apply new session timeout
            await db.execute(
                "UPDATE sessions SET is_active = FALSE WHERE user_id = ?",
                (user_id,)
            )

        if request.biometric_enrolled is not None:
            updates.append("biometric_enrolled = ?")
            values.append(request.biometric_enrolled)

        if request.is_active is not None:
            # Prevent users from deactivating themselves
            if user_id == current_user["id"] and not request.is_active:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Cannot deactivate your own account"
                )
            updates.append("is_active = ?")
            values.append(request.is_active)
            
            # If deactivating user, logout all their active sessions
            if not request.is_active:
                await db.execute(
                    "UPDATE sessions SET is_active = FALSE WHERE user_id = ?",
                    (user_id,)
                )
                await db.commit()

        if not updates:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No fields to update"
            )

        values.append(user_id)
        query = f"UPDATE users SET {', '.join(updates)} WHERE id = ?"

        await db.execute(query, values)
        await db.commit()

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="user_update",
            entity_type="user",
            entity_id=str(user_id),
            new_value=f"Updated user fields: {', '.join(updates)}",
            status="success"
        )

        return {"message": "User updated successfully"}

    @router.delete("/users/{user_id}")
    async def delete_user(
            user_id: int,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user)
    ):
        """Delete user (Admin only)"""
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to delete users"
            )

        if user_id == current_user["id"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot delete your own account"
            )

        await db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        await db.commit()

        await AuditService.log_action(
            db=db,
            user_id=current_user["id"],
            action="user_delete",
            entity_type="user",
            entity_id=str(user_id),
            status="success"
        )

        return {"message": "User deleted successfully"}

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

    @router.get("/users/{user_id}/permissions")
    async def get_user_permissions(
            user_id: int,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user)
    ):
        """Get user's permissions from their role"""
        # Users can only get their own permissions, or admin can get anyone's
        if user_id != current_user["id"]:
            if not AuthService.check_permission(current_user["role"], "admin"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Not authorized"
                )

        permissions = await AuthService.get_user_permissions(db, user_id)
        return {"permissions": permissions}

    @router.get("/permissions")
    async def get_module_permissions(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(get_current_user)
    ):
        """Get all module permissions (Admin only)"""
        if not AuthService.check_permission(current_user["role"], "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized"
            )

        cursor = await db.execute("""
                                  SELECT role, module_name, access_level
                                  FROM module_permissions
                                  ORDER BY role, module_name
                                  """)
        permissions = await cursor.fetchall()

        # Group by role
        result = {}
        for perm in permissions:
            role = perm["role"]
            if role not in result:
                result[role] = {}
            result[role][perm["module_name"]] = perm["access_level"]

        return result

    return router