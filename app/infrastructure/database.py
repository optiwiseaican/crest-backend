from pathlib import Path
from typing import Optional, Dict, Any, List
import logging

import aiosqlite

logger = logging.getLogger(__name__)

DATABASE_PATH = Path("data/app_database.db")


class Database:
    def __init__(self, db_path: Path = DATABASE_PATH):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    async def init_database(self):
        """Initialize database schema"""
        async with aiosqlite.connect(self.db_path) as db:
            # Users table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('super_admin', 'admin', 'operator')),
                    full_name TEXT,
                    is_active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    created_by INTEGER REFERENCES users(id),
                    last_login TIMESTAMP
                )
            """)

            # Sessions table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                    token TEXT UNIQUE NOT NULL,
                    ip_address TEXT,
                    user_agent TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP,
                    is_active BOOLEAN DEFAULT TRUE
                )
            """)

            # Calibrations table (enhanced)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS calibrations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    calibration_id TEXT UNIQUE NOT NULL,
                    device_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    temperature REAL,
                    slope_average REAL,
                    status TEXT DEFAULT 'completed',
                    performed_by INTEGER REFERENCES users(id),
                    notes TEXT
                )
            """)

            # Calibration points
            await db.execute("""
                CREATE TABLE IF NOT EXISTS calibration_points (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    calibration_id INTEGER REFERENCES calibrations(id) ON DELETE CASCADE,
                    step INTEGER NOT NULL,
                    buffer_ph REAL NOT NULL,
                    buffer_name TEXT NOT NULL,
                    captured_voltage REAL NOT NULL,
                    datetime TIMESTAMP NOT NULL,
                    UNIQUE(calibration_id, step)
                )
            """)

            # Audit logs
            await db.execute("""
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    user_id INTEGER REFERENCES users(id),
                    action TEXT NOT NULL,
                    entity_type TEXT,
                    entity_id TEXT,
                    old_value TEXT,
                    new_value TEXT,
                    ip_address TEXT,
                    user_agent TEXT,
                    status TEXT DEFAULT 'success',
                    error_message TEXT
                )
            """)

            # Temporary logs table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS temporary_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    date_time TEXT NOT NULL,
                    ph REAL NOT NULL,
                    temperature REAL NOT NULL,
                    field1 TEXT DEFAULT '',
                    field2 TEXT DEFAULT '',
                    field3 TEXT DEFAULT '',
                    custom_field_1 TEXT DEFAULT '',
                    custom_field_2 TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
                )
            """)

            # All logs table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS all_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    date_time TEXT NOT NULL,
                    ph REAL NOT NULL,
                    temperature REAL NOT NULL,
                    field1 TEXT DEFAULT '',
                    field2 TEXT DEFAULT '',
                    field3 TEXT DEFAULT '',
                    custom_field_1 TEXT DEFAULT '',
                    custom_field_2 TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
                )
            """)

            # Create indexes
            await db.execute("CREATE INDEX IF NOT EXISTS idx_users_username ON users(username)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_sessions_token ON sessions(token)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_calibrations_device ON calibrations(device_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_calibrations_performed_by ON calibrations(performed_by)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_logs(user_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON audit_logs(timestamp)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_temporary_logs_user_id ON temporary_logs(user_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_temporary_logs_date_time ON temporary_logs(date_time)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_all_logs_user_id ON all_logs(user_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_all_logs_date_time ON all_logs(date_time)")

            await db.commit()
            logger.info("✅ Database initialized successfully")

            # Create default super admin if no users exist
            await self._create_default_admin(db)

    async def _create_default_admin(self, db: aiosqlite.Connection):
        """Create default super admin user if no users exist"""
        cursor = await db.execute("SELECT COUNT(*) FROM users")
        count = (await cursor.fetchone())[0]

        if count == 0:
            from passlib.hash import bcrypt
            default_password = bcrypt.hash("admin123")

            await db.execute("""
                INSERT INTO users (username, email, password_hash, role, full_name, is_active)
                VALUES (?, ?, ?, ?, ?, ?)
            """, ("admin", "admin@crest.local", default_password, "super_admin", "System Administrator", True))

            await db.commit()
            logger.warning("⚠️  Default admin user created: username='admin', password='admin123' - CHANGE THIS!")

    async def get_connection(self) -> aiosqlite.Connection:
        """Get database connection"""
        conn = await aiosqlite.connect(self.db_path)
        conn.row_factory = aiosqlite.Row
        return conn


# Global database instance
db_instance = Database()


async def get_db() -> aiosqlite.Connection:
    """Dependency for FastAPI routes"""
    conn = await db_instance.get_connection()
    try:
        yield conn
    finally:
        await conn.close()