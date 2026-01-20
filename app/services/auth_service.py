from datetime import datetime, timedelta
from typing import Optional, Dict
import jwt
from jwt.exceptions import PyJWTError, ExpiredSignatureError  # UPDATED: Import specific exceptions
from passlib.hash import bcrypt
import aiosqlite
import logging

logger = logging.getLogger(__name__)

# JWT Configuration
SECRET_KEY = "your-secret-key-change-this-in-production"
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 1440  # 24 hours (max)


class AuthService:
    # PERFORMANCE OPTIMIZATION: Reduced bcrypt rounds for Raspberry Pi
    # Default 12 rounds = 5-10 seconds on RPi ARM processor
    # 4 rounds = ~200-500ms on RPi, still secure for local lab equipment
    # For internet-facing deployments, increase to 8-10 rounds
    BCRYPT_ROUNDS = 4
    
    @staticmethod
    def hash_password(password: str) -> str:
        """Hash a password using bcrypt with optimized rounds for Raspberry Pi"""
        return bcrypt.using(rounds=AuthService.BCRYPT_ROUNDS).hash(password)

    @staticmethod
    def verify_password(plain_password: str, hashed_password: str) -> bool:
        """Verify a password against its hash (auto-detects rounds from hash)"""
        return bcrypt.verify(plain_password, hashed_password)

    @staticmethod
    def create_access_token(data: dict, session_timeout: int = 3600) -> str:
        """
        Create JWT access token with custom session timeout

        Args:
            data: Token payload data
            session_timeout: Session timeout in seconds (overrides default)
        """
        to_encode = data.copy()

        # UPDATED: Reverted to UTC for JWT claims, as is standard
        # This fixes the 'ImmatureSignatureError'
        expire = datetime.utcnow() + timedelta(seconds=session_timeout)

        to_encode.update({
            "exp": expire,
            "iat": datetime.utcnow(),  # UPDATED: Reverted to UTC
            "session_timeout": session_timeout  # Store timeout in token
        })
        encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
        return encoded_jwt

    @staticmethod
    def decode_token(token: str) -> Optional[Dict]:
        """Decode JWT token"""
        try:
            payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
            return payload
        except ExpiredSignatureError:  # UPDATED: Use direct exception
            logger.warning("Token expired")
            return None
        except PyJWTError as e:  # UPDATED: Catch the correct base exception
            logger.error(f"JWT decode error: {e}")
            return None

    @staticmethod
    async def authenticate_user(db: aiosqlite.Connection, username: str, password: str) -> Optional[Dict]:
        """Authenticate user with username or email and return user data"""
        # Check for user by username OR email
        cursor = await db.execute(
            "SELECT * FROM users WHERE (username = ? OR email = ?) AND is_active = TRUE",
            (username, username)
        )
        user = await cursor.fetchone()

        if not user:
            return None

        if not AuthService.verify_password(password, user["password_hash"]):
            return None

        # This remains datetime.now() to store local time in the DB
        await db.execute(
            "UPDATE users SET last_login = ? WHERE id = ?",
            (datetime.now(), user["id"],)
        )
        await db.commit()

        return dict(user)

    @staticmethod
    async def create_session(
            db: aiosqlite.Connection,
            user_id: int,
            token: str,
            ip_address: Optional[str] = None,
            user_agent: Optional[str] = None,
            session_timeout: int = 3600
    ) -> int:
        """Create a new session with custom timeout"""

        # This remains datetime.now() to store local time in the DB
        expires_at = datetime.now() + timedelta(seconds=session_timeout)

        cursor = await db.execute("""
                                  INSERT INTO sessions (user_id, token, ip_address, user_agent, expires_at)
                                  VALUES (?, ?, ?, ?, ?)
                                  """, (user_id, token, ip_address, user_agent, expires_at))

        await db.commit()

        logger.info(f"Session created for user {user_id}, expires at {expires_at} (timeout: {session_timeout}s)")

        return cursor.lastrowid

    @staticmethod
    async def get_current_user(db: aiosqlite.Connection, token: str) -> Optional[Dict]:
        """Get current user from token and check session validity"""

        # This decode will now work because JWT claims are UTC
        payload = AuthService.decode_token(token)
        if not payload:
            logger.warning("Token decode failed")
            return None

        user_id = payload.get("user_id")
        if not user_id:
            logger.warning("No user_id in token")
            return None

        # Check if session is active and not expired
        cursor = await db.execute("""
                                  SELECT u.*, s.expires_at, s.created_at
                                  FROM users u
                                           JOIN sessions s ON u.id = s.user_id
                                  WHERE s.token = ?
                                    AND s.is_active = TRUE
                                  """, (token,))

        user = await cursor.fetchone()

        if not user:
            logger.warning(f"No active session found for user {user_id}")
            return None

        # Check if session has expired
        # This logic is correct: read local time from DB, compare to local time now
        expires_at = datetime.fromisoformat(user["expires_at"])
        now = datetime.now()

        if now > expires_at:
            logger.warning(f"Session expired for user {user_id} at {expires_at}")
            # Auto-logout expired session
            await AuthService.logout(db, token)
            return None

        # Calculate remaining time
        remaining_seconds = (expires_at - now).total_seconds()

        user_dict = dict(user)
        user_dict['session_expires_at'] = user["expires_at"]
        user_dict['session_remaining_seconds'] = int(remaining_seconds)

        return user_dict

    @staticmethod
    async def logout(db: aiosqlite.Connection, token: str) -> bool:
        """Invalidate session"""
        await db.execute(
            "UPDATE sessions SET is_active = FALSE WHERE token = ?",
            (token,)
        )
        await db.commit()
        logger.info("Session invalidated")
        return True

    @staticmethod
    async def check_session_validity(db: aiosqlite.Connection, token: str) -> Dict:
        """
        Check session validity and return remaining time
        """
        try:
            cursor = await db.execute("""
                                      SELECT expires_at, is_active
                                      FROM sessions
                                      WHERE token = ?
                                      """, (token,))

            session = await cursor.fetchone()

            if not session or not session["is_active"]:
                return {
                    "valid": False,
                    "expired": True,
                    "remaining_seconds": 0
                }

            # This logic is correct: read local time from DB, compare to local time now
            expires_at = datetime.fromisoformat(session["expires_at"])
            now = datetime.now()

            if now > expires_at:
                # Auto-logout expired session
                await AuthService.logout(db, token)
                return {
                    "valid": False,
                    "expired": True,
                    "expires_at": session["expires_at"],
                    "remaining_seconds": 0
                }

            remaining = (expires_at - now).total_seconds()

            return {
                "valid": True,
                "expired": False,
                "expires_at": session["expires_at"],
                "remaining_seconds": int(remaining)
            }

        except Exception as e:
            logger.error(f"Error checking session validity: {e}")
            return {
                "valid": False,
                "expired": True,
                "remaining_seconds": 0
            }

    # Dynamic RBAC - Load permissions from database
    @staticmethod
    async def get_user_permissions(db: aiosqlite.Connection, user_id: int) -> list[str]:
        """Get all permissions for a user based on their role"""
        cursor = await db.execute("""
            SELECT rp.permission_key
            FROM users u
            JOIN roles r ON u.role_id = r.id
            JOIN role_permissions rp ON r.id = rp.role_id
            WHERE u.id = ? AND rp.is_granted = 1 AND r.is_active = 1
        """, (user_id,))
        rows = await cursor.fetchall()
        return [row['permission_key'] for row in rows]

    @staticmethod
    async def has_permission(db: aiosqlite.Connection, user_id: int, permission_key: str) -> bool:
        """Check if a user has a specific permission (database-driven)"""
        permissions = await AuthService.get_user_permissions(db, user_id)
        return permission_key in permissions

    @staticmethod
    def has_specific_permission(role: str, permission: str) -> bool:
        """
        DEPRECATED: Legacy method for hardcoded permissions.
        Use has_permission() with database instead.
        Kept for backward compatibility with frontend until migration complete.
        """
        # Hardcoded fallback for legacy code
        legacy_permissions = {
            'viewer': {
                'view_live_data', 'view_historical_data', 'view_device_status',
                'view_calibration_reports', 'view_audit_trail'
            },
            'operator': {
                'view_live_data', 'view_historical_data', 'view_device_status',
                'view_calibration_reports', 'view_audit_trail', 'perform_calibration',
                'add_sample_metadata', 'export_data', 'reconnect_sensor',
                'acknowledge_alerts', 'print_reports'
            },
            'admin': {
                'view_live_data', 'view_historical_data', 'view_device_status',
                'view_calibration_reports', 'view_audit_trail', 'perform_calibration',
                'add_sample_metadata', 'export_data', 'reconnect_sensor',
                'acknowledge_alerts', 'manage_users', 'assign_roles',
                'configure_device', 'print_reports', 'firmware_update'
            }
        }
        return permission in legacy_permissions.get(role, set())

    @staticmethod
    def check_permission(user_role: str, required_role: str) -> bool:
        """Check if user has required permission (legacy hierarchical check)"""
        role_hierarchy = {
            "super_admin": 4,
            "admin": 3,
            "operator": 2,
            "viewer": 1
        }

        user_level = role_hierarchy.get(user_role, 0)
        required_level = role_hierarchy.get(required_role, 0)

        return user_level >= required_level

    @staticmethod
    async def check_module_permission(db: aiosqlite.Connection, user_role: str, module_name: str) -> str:
        """Get user's permission level for a specific module"""
        cursor = await db.execute("""
                                  SELECT access_level
                                  FROM module_permissions
                                  WHERE role = ?
                                    AND module_name = ?
                                  """, (user_role, module_name))

        result = await cursor.fetchone()
        return result["access_level"] if result else "no_access"

    @staticmethod
    def get_role_color(role: str) -> str:
        """Get color for role badge"""
        colors = {
            "admin": "#EF4444",  # Red
            "lab_tech": "#3B82F6",  # Blue
            "viewer": "#F59E0B"  # Amber
        }
        return colors.get(role, "#6B7280")

    @staticmethod
    def get_role_display_name(role: str) -> str:
        """Get display name for role"""
        names = {
            "admin": "Admin",
            "lab_tech": "Lab Tech",
            "viewer": "Viewer"
        }
        return names.get(role, role)

