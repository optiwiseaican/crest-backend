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
            # Users table with new fields
            await db.execute("""
                             CREATE TABLE IF NOT EXISTS users
                             (
                                 id
                                 INTEGER
                                 PRIMARY
                                 KEY
                                 AUTOINCREMENT,
                                 username
                                 TEXT
                                 UNIQUE
                                 NOT
                                 NULL,
                                 email
                                 TEXT
                                 UNIQUE
                                 NOT
                                 NULL,
                                 password_hash
                                 TEXT
                                 NOT
                                 NULL,
                                 role
                                 TEXT
                                 NOT
                                 NULL
                                 CHECK (
                                 role
                                 IN
                             (
                                 'admin',
                                 'lab_tech',
                                 'viewer'
                             )),
                                 full_name TEXT,
                                 is_active BOOLEAN DEFAULT TRUE,
                                 biometric_enrolled BOOLEAN DEFAULT FALSE,
                                 biometric_data TEXT,
                                 session_timeout INTEGER DEFAULT 3600,
                                 created_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                                 created_by INTEGER REFERENCES users
                             (
                                 id
                             ),
                                 last_login TIMESTAMP
                                 )
                             """)

            # Module permissions table
            await db.execute("""
                             CREATE TABLE IF NOT EXISTS module_permissions
                             (
                                 id
                                 INTEGER
                                 PRIMARY
                                 KEY
                                 AUTOINCREMENT,
                                 role
                                 TEXT
                                 NOT
                                 NULL,
                                 module_name
                                 TEXT
                                 NOT
                                 NULL,
                                 access_level
                                 TEXT
                                 NOT
                                 NULL
                                 CHECK (
                                 access_level
                                 IN
                             (
                                 'full',
                                 'read_only',
                                 'no_access'
                             )),
                                 UNIQUE
                             (
                                 role,
                                 module_name
                             )
                                 )
                             """)

            # Sessions table
            await db.execute("""
                             CREATE TABLE IF NOT EXISTS sessions
                             (
                                 id
                                 INTEGER
                                 PRIMARY
                                 KEY
                                 AUTOINCREMENT,
                                 user_id
                                 INTEGER
                                 REFERENCES
                                 users
                             (
                                 id
                             ) ON DELETE CASCADE,
                                 token TEXT UNIQUE NOT NULL,
                                 ip_address TEXT,
                                 user_agent TEXT,
                                 created_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                                 expires_at TIMESTAMP,
                                 is_active BOOLEAN DEFAULT TRUE
                                 )
                             """)

            # Calibrations table
            await db.execute("""
                             CREATE TABLE IF NOT EXISTS calibrations
                             (
                                 id
                                 INTEGER
                                 PRIMARY
                                 KEY
                                 AUTOINCREMENT,
                                 calibration_id
                                 TEXT
                                 UNIQUE
                                 NOT
                                 NULL,
                                 device_id
                                 TEXT
                                 NOT
                                 NULL,
                                 mode
                                 TEXT
                                 NOT
                                 NULL,
                                 timestamp
                                 TIMESTAMP
                                 DEFAULT
                                 (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                                 temperature
                                 REAL,
                                 slope_average
                                 REAL,
                                 status
                                 TEXT
                                 DEFAULT
                                 'completed',
                                 performed_by
                                 INTEGER
                                 REFERENCES
                                 users
                             (
                                 id
                             ),
                                 notes TEXT
                                 )
                             """)

            # Calibration points
            await db.execute("""
                             CREATE TABLE IF NOT EXISTS calibration_points
                             (
                                 id
                                 INTEGER
                                 PRIMARY
                                 KEY
                                 AUTOINCREMENT,
                                 calibration_id
                                 INTEGER
                                 REFERENCES
                                 calibrations
                             (
                                 id
                             ) ON DELETE CASCADE,
                                 step INTEGER NOT NULL,
                                 buffer_ph REAL NOT NULL,
                                 buffer_name TEXT NOT NULL,
                                 captured_voltage REAL NOT NULL,
                                 datetime TIMESTAMP NOT NULL,
                                 UNIQUE
                             (
                                 calibration_id,
                                 step
                             )
                                 )
                             """)

            # Audit logs
            await db.execute("""
                             CREATE TABLE IF NOT EXISTS audit_logs
                             (
                                 id
                                 INTEGER
                                 PRIMARY
                                 KEY
                                 AUTOINCREMENT,
                                 timestamp
                                 TIMESTAMP
                                 DEFAULT
                                 (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                                 user_id
                                 INTEGER
                                 REFERENCES
                                 users
                             (
                                 id
                             ),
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
            # Updated sections for database.py
            # Add user_name column to both temporary_logs and all_logs tables

            # For temporary_logs table
            await db.execute("""
                             CREATE TABLE IF NOT EXISTS temporary_logs
                             (
                                 id
                                 INTEGER
                                 PRIMARY
                                 KEY
                                 AUTOINCREMENT,
                                 user_id
                                 INTEGER
                                 NOT
                                 NULL,
                                 user_name
                                 TEXT
                                 DEFAULT
                                 '',
                                 date_time
                                 TEXT
                                 NOT
                                 NULL,
                                 ph
                                 REAL
                                 NOT
                                 NULL,
                                 temperature
                                 REAL
                                 NOT
                                 NULL,
                                 field1
                                 TEXT
                                 DEFAULT
                                 '',
                                 field2
                                 TEXT
                                 DEFAULT
                                 '',
                                 field3
                                 TEXT
                                 DEFAULT
                                 '',
                                 custom_field_1
                                 TEXT
                                 DEFAULT
                                 '',
                                 custom_field_2
                                 TEXT
                                 DEFAULT
                                 '',
                                 mode
                                 TEXT
                                 NOT
                                 NULL,
                                 created_at
                                 TIMESTAMP
                                 DEFAULT (
                                 STRFTIME
                             (
                                 '%Y-%m-%d %H:%M:%f',
                                 'now',
                                 'localtime'
                             )),
                                 FOREIGN KEY
                             (
                                 user_id
                             ) REFERENCES users
                             (
                                 id
                             ) ON DELETE CASCADE
                                 )
                             """)

            # For all_logs table
            await db.execute("""
                             CREATE TABLE IF NOT EXISTS all_logs
                             (
                                 id
                                 INTEGER
                                 PRIMARY
                                 KEY
                                 AUTOINCREMENT,
                                 user_id
                                 INTEGER
                                 NOT
                                 NULL,
                                 user_name
                                 TEXT
                                 DEFAULT
                                 '',
                                 date_time
                                 TEXT
                                 NOT
                                 NULL,
                                 ph
                                 REAL
                                 NOT
                                 NULL,
                                 temperature
                                 REAL
                                 NOT
                                 NULL,
                                 field1
                                 TEXT
                                 DEFAULT
                                 '',
                                 field2
                                 TEXT
                                 DEFAULT
                                 '',
                                 field3
                                 TEXT
                                 DEFAULT
                                 '',
                                 custom_field_1
                                 TEXT
                                 DEFAULT
                                 '',
                                 custom_field_2
                                 TEXT
                                 DEFAULT
                                 '',
                                 mode
                                 TEXT
                                 NOT
                                 NULL,
                                 created_at
                                 TIMESTAMP
                                 DEFAULT (
                                 STRFTIME
                             (
                                 '%Y-%m-%d %H:%M:%f',
                                 'now',
                                 'localtime'
                             )),
                                 FOREIGN KEY
                             (
                                 user_id
                             ) REFERENCES users
                             (
                                 id
                             ) ON DELETE CASCADE
                                 )
                             """)


            # Devices table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS devices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL,
                    type TEXT NOT NULL,
                    connection_type TEXT NOT NULL,
                    status TEXT DEFAULT 'Disconnected',
                    last_connected TIMESTAMP,
                    firmware_version TEXT,
                    battery_level REAL,
                    created_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                    updated_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime'))
                )
            """)

            # Device connection history table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS device_connection_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id INTEGER,
                    action TEXT NOT NULL,
                    status TEXT NOT NULL,
                    performed_by INTEGER,
                    timestamp TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                    error_message TEXT,
                    FOREIGN KEY (device_id) REFERENCES devices(id) ON DELETE CASCADE,
                    FOREIGN KEY (performed_by) REFERENCES users(id)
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
            await db.execute("CREATE INDEX IF NOT EXISTS idx_devices_device_id ON devices(device_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_devices_status ON devices(status)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_device_history_device_id ON device_connection_history(device_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_device_history_timestamp ON device_connection_history(timestamp)")

            # ============================================
            # ALERT SYSTEM TABLES
            # ============================================

            # Alerts table - stores all system alerts
            await db.execute("""
                        CREATE TABLE IF NOT EXISTS alerts (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            sensor_type TEXT NOT NULL,
                            alert_type TEXT NOT NULL,
                            severity TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),
                            title TEXT NOT NULL,
                            message TEXT NOT NULL,
                            current_value REAL,
                            threshold_value REAL,
                            is_active BOOLEAN DEFAULT TRUE,
                            acknowledged BOOLEAN DEFAULT FALSE,
                            acknowledged_at TIMESTAMP,
                            acknowledged_by INTEGER REFERENCES users(id),
                            resolved_at TIMESTAMP,
                            resolved_by INTEGER REFERENCES users(id),
                            metadata TEXT,
                            created_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime'))
                        )
                    """)

            # Alert settings table - stores threshold configurations
            await db.execute("""
                        CREATE TABLE IF NOT EXISTS alert_settings (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            sensor_type TEXT UNIQUE NOT NULL,
                            mode TEXT NOT NULL CHECK (mode IN ('Min Only', 'Max Only', 'Both')),
                            min_value REAL NOT NULL,
                            max_value REAL NOT NULL,
                            enabled BOOLEAN DEFAULT TRUE,
                            severity TEXT NOT NULL CHECK (severity IN ('Info', 'Warning', 'Critical')),
                            created_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                            updated_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                            created_by INTEGER REFERENCES users(id),
                            updated_by INTEGER REFERENCES users(id)
                        )
                    """)

            # Create indexes for alerts
            await db.execute("CREATE INDEX IF NOT EXISTS idx_alerts_sensor_type ON alerts(sensor_type)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_alerts_severity ON alerts(severity)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_alerts_is_active ON alerts(is_active)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_alerts_created_at ON alerts(created_at)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_alert_settings_sensor_type ON alert_settings(sensor_type)")


            # Seed default alert settings
            await self._seed_default_alert_settings(db)

            await db.commit()
            logger.info("✅ Database initialized successfully")
            logger.info("✅ Alert tables created successfully")

            # Insert default module permissions
            await self._create_default_permissions(db)

            # Create default admin if no users exist
            await self._create_default_admin(db)

            # Seed default devices
            await self._seed_devices(db)

    async def _seed_default_alert_settings(self, db: aiosqlite.Connection):
        """Seed default alert threshold settings"""
        cursor = await db.execute("SELECT COUNT(*) FROM alert_settings")
        count = (await cursor.fetchone())[0]

        if count == 0:
            default_settings = [
                # pH sensor settings
                ('ph', 'Both', 6.0, 8.0, True, 'Warning'),
                # Temperature sensor settings
                ('temperature', 'Max Only', 0.0, 30.0, True, 'Warning'),
            ]

            for sensor_type, mode, min_val, max_val, enabled, severity in default_settings:
                await db.execute("""
                    INSERT INTO alert_settings (sensor_type, mode, min_value, max_value, enabled, severity)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (sensor_type, mode, min_val, max_val, enabled, severity))

            await db.commit()
            logger.info("✅ Default alert settings seeded")

    async def _create_default_permissions(self, db: aiosqlite.Connection):
        """Create default module permissions for each role"""
        permissions = [
            # Admin permissions
            ('admin', 'sensor_measurement', 'full'),
            ('admin', 'calibration', 'full'),
            ('admin', 'data_export', 'full'),
            ('admin', 'user_management', 'full'),
            ('admin', 'system_settings', 'full'),
            ('admin', 'audit_trail', 'full'),

            # Lab Tech permissions
            ('lab_tech', 'sensor_measurement', 'full'),
            ('lab_tech', 'calibration', 'full'),
            ('lab_tech', 'data_export', 'full'),
            ('lab_tech', 'user_management', 'no_access'),
            ('lab_tech', 'system_settings', 'no_access'),
            ('lab_tech', 'audit_trail', 'full'),

            # Viewer permissions
            ('viewer', 'sensor_measurement', 'read_only'),
            ('viewer', 'calibration', 'no_access'),
            ('viewer', 'data_export', 'no_access'),
            ('viewer', 'user_management', 'no_access'),
            ('viewer', 'system_settings', 'no_access'),
            ('viewer', 'audit_trail', 'no_access'),
        ]

        for role, module, access in permissions:
            await db.execute("""
                             INSERT
                             OR IGNORE INTO module_permissions (role, module_name, access_level)
                VALUES (?, ?, ?)
                             """, (role, module, access))

        await db.commit()
        logger.info("✅ Default permissions created")

    async def _create_default_admin(self, db: aiosqlite.Connection):
        """Create default admin user if no users exist"""
        cursor = await db.execute("SELECT COUNT(*) FROM users")
        count = (await cursor.fetchone())[0]

        if count == 0:
            from passlib.hash import bcrypt
            default_password = bcrypt.hash("admin123")

            await db.execute("""
                             INSERT INTO users (username, email, password_hash, role, full_name, is_active,
                                                session_timeout)
                             VALUES (?, ?, ?, ?, ?, ?, ?)
                             """,
                             ("admin", "admin@electrolab.com", default_password, "admin", "System Administrator", True,
                              3600))

            await db.commit()
            logger.warning("⚠️ Default admin user created: username='admin', password='admin123' - CHANGE THIS!")

    async def _seed_devices(self, db: aiosqlite.Connection):
        """Seed default devices if none exist"""
        cursor = await db.execute("SELECT COUNT(*) FROM devices")
        count = (await cursor.fetchone())[0]

        if count == 0:
            # Only create the device entries, status will be updated dynamically
            devices = [
                ('PH-701-2024', 'pH Electrode PH-701', 'pH Sensor', 'I2C', 'Disconnected', 'v2.1.0', None),
                ('EC-301-2024', 'Conductivity EC-301', 'EC Sensor', 'I2C', 'Disconnected', 'v1.8.3', None),
                ('ORP-501-2024', 'Redox ORP-501', 'ORP Sensor', 'I2C', 'Disconnected', 'v1.5.1', None),
                ('DO-801-2024', 'DO Sensor DO-801', 'DO Sensor', 'I2C', 'Disconnected', 'v2.0.5', None),
                ('TB-901-2024', 'Turbidity TB-901', 'Turbidity Sensor', 'I2C', 'Disconnected', 'v1.9.2', None),
            ]

            for device in devices:
                await db.execute("""
                                 INSERT INTO devices (device_id, name, type, connection_type, status, firmware_version,
                                                      battery_level)
                                 VALUES (?, ?, ?, ?, ?, ?, ?)
                                 """, device)

            await db.commit()
            logger.info("✅ Default devices seeded")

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