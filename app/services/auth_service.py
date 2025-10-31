from datetime import datetime, timedelta
from typing import Optional, Dict
import jwt
from passlib.hash import bcrypt
import aiosqlite
import logging

logger = logging.getLogger(__name__)

# JWT Configuration
SECRET_KEY = "your-secret-key-change-this-in-production"  # TODO: Move to environment variable
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 1440  # 24 hours


class AuthService:
    @staticmethod
    def hash_password(password: str) -> str:
        """Hash a password using bcrypt"""
        return bcrypt.hash(password)

    @staticmethod
    def verify_password(plain_password: str, hashed_password: str) -> bool:
        """Verify a password against its hash"""
        return bcrypt.verify(plain_password, hashed_password)

    @staticmethod
    def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
        """Create JWT access token"""
        to_encode = data.copy()
        if expires_delta:
            expire = datetime.utcnow() + expires_delta
        else:
            expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)

        to_encode.update({"exp": expire})
        encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
        return encoded_jwt

    @staticmethod
    def decode_token(token: str) -> Optional[Dict]:
        """Decode JWT token"""
        try:
            payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
            return payload
        except jwt.ExpiredSignatureError:
            logger.warning("Token expired")
            return None
        except jwt.JWTError as e:
            logger.error(f"JWT decode error: {e}")
            return None

    @staticmethod
    async def authenticate_user(db: aiosqlite.Connection, username: str, password: str) -> Optional[Dict]:
        """Authenticate user and return user data"""
        cursor = await db.execute(
            "SELECT * FROM users WHERE username = ? AND is_active = TRUE",
            (username,)
        )
        user = await cursor.fetchone()

        if not user:
            return None

        if not AuthService.verify_password(password, user["password_hash"]):
            return None

        # Update last login
        await db.execute(
            "UPDATE users SET last_login = CURRENT_TIMESTAMP WHERE id = ?",
            (user["id"],)
        )
        await db.commit()

        return dict(user)

    @staticmethod
    async def create_session(
        db: aiosqlite.Connection,
        user_id: int,
        token: str,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None
    ) -> int:
        """Create a new session"""
        expires_at = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)

        cursor = await db.execute("""
            INSERT INTO sessions (user_id, token, ip_address, user_agent, expires_at)
            VALUES (?, ?, ?, ?, ?)
        """, (user_id, token, ip_address, user_agent, expires_at))

        await db.commit()
        return cursor.lastrowid

    @staticmethod
    async def get_current_user(db: aiosqlite.Connection, token: str) -> Optional[Dict]:
        """Get current user from token"""
        payload = AuthService.decode_token(token)
        if not payload:
            return None

        user_id = payload.get("user_id")
        if not user_id:
            return None

        # Check if session is active
        cursor = await db.execute("""
            SELECT u.* FROM users u
            JOIN sessions s ON u.id = s.user_id
            WHERE s.token = ? AND s.is_active = TRUE AND s.expires_at > CURRENT_TIMESTAMP
        """, (token,))

        user = await cursor.fetchone()
        return dict(user) if user else None

    @staticmethod
    async def logout(db: aiosqlite.Connection, token: str) -> bool:
        """Invalidate session"""
        await db.execute(
            "UPDATE sessions SET is_active = FALSE WHERE token = ?",
            (token,)
        )
        await db.commit()
        return True

    @staticmethod
    def check_permission(user_role: str, required_role: str) -> bool:
        """Check if user has required permission"""
        role_hierarchy = {
            "super_admin": 3,
            "admin": 2,
            "operator": 1
        }

        user_level = role_hierarchy.get(user_role, 0)
        required_level = role_hierarchy.get(required_role, 0)

        return user_level >= required_level