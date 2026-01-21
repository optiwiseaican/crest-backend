from pathlib import Path
from typing import Optional, Dict, Any, List
import logging
import asyncio

import aiosqlite

logger = logging.getLogger(__name__)

DATABASE_PATH = Path("data/app_database.db")


class Database:
    def __init__(self, db_path: Path = DATABASE_PATH, pool_size: int = 15):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.pool_size = pool_size
        self._pool: asyncio.Queue[aiosqlite.Connection] = asyncio.Queue(maxsize=pool_size)
        self._pool_initialized = False
        self._pool_lock = asyncio.Lock()

    async def init_database(self):
        """Initialize database schema (optimized for Raspberry Pi)"""
        # PERFORMANCE OPTIMIZATION: Skip full initialization if database exists
        # This reduces startup time from 10-15s to <1s on Raspberry Pi
        db_exists = self.db_path.exists()
        
        async with aiosqlite.connect(self.db_path) as db:
            if db_exists:
                # Quick validation - just check if core tables exist
                try:
                    await db.execute("SELECT 1 FROM users LIMIT 1")
                    logger.info("✅ Database already initialized, skipping full schema creation")
                    # ALWAYS run migrations to ensure schema is up to date
                    await self._run_migrations(db)
                    # Enforce role permissions updates
                    await self._create_default_roles(db)
                    return
                except aiosqlite.OperationalError:
                    # Table doesn't exist, proceed with full initialization
                    logger.warning("⚠️ Database exists but incomplete, running full initialization")
            
            logger.info("🔧 Running full database initialization (first run)...")
            
            # Roles table (new dynamic RBAC system)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS roles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    display_name TEXT NOT NULL,
                    description TEXT,
                    is_predefined BOOLEAN DEFAULT 0,
                    is_active BOOLEAN DEFAULT 1,
                    created_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                    updated_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime'))
                )
            """)
            
            # Role permissions table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS role_permissions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    role_id INTEGER NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
                    permission_key TEXT NOT NULL,
                    is_granted BOOLEAN DEFAULT 1,
                    created_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                    UNIQUE(role_id, permission_key)
                )
            """)
            # Users table with new fields
            await db.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT,
                    role_id INTEGER REFERENCES roles(id),
                    full_name TEXT,
                    is_active BOOLEAN DEFAULT TRUE,
                    biometric_enrolled BOOLEAN DEFAULT FALSE,
                    biometric_data TEXT,
                    session_timeout INTEGER DEFAULT 3600,
                    created_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                    created_by INTEGER REFERENCES users(id),
                    last_login TIMESTAMP
                )
            """)

            # Module permissions table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS module_permissions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    role TEXT NOT NULL,
                    module_name TEXT NOT NULL,
                    access_level TEXT NOT NULL CHECK (access_level IN ('full', 'read_only', 'no_access')),
                    UNIQUE(role, module_name)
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
                    created_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                    expires_at TIMESTAMP,
                    is_active BOOLEAN DEFAULT TRUE
                )
            """)

            # ============================================
            # MULTI-SENSOR SUPPORT: Sensors table
            # ============================================
            await db.execute("""
                CREATE TABLE IF NOT EXISTS sensors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sensor_id TEXT UNIQUE NOT NULL,
                    sensor_type TEXT NOT NULL DEFAULT 'ph',
                    friendly_name TEXT,
                    device_id TEXT NOT NULL DEFAULT 'EPT2006',
                    buffer_values_3pt TEXT,
                    buffer_values_5pt TEXT,
                    batch_number TEXT,
                    capture_timer INTEGER DEFAULT 30,

                    hardware_port TEXT,
                    adc_address TEXT,
                    adc_channel INTEGER,

                    calibration_fingerprint TEXT,
                    last_calibration_id INTEGER,

                    is_active BOOLEAN DEFAULT TRUE,
                    connection_status TEXT DEFAULT 'disconnected',
                    last_seen_at TIMESTAMP,

                    created_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                    created_by INTEGER REFERENCES users(id),
                    notes TEXT
                )
            """)
            
            # Add device_id column if it doesn't exist (for existing databases)
            try:
                await db.execute("ALTER TABLE sensors ADD COLUMN device_id TEXT DEFAULT 'EPT2006'")
            except aiosqlite.OperationalError:
                pass  # Column already exists
            
            # Add buffer_values columns if they don't exist (for existing databases)
            try:
                await db.execute("ALTER TABLE sensors ADD COLUMN buffer_values_3pt TEXT")
            except aiosqlite.OperationalError:
                pass  # Column already exists
            
            try:
                await db.execute("ALTER TABLE sensors ADD COLUMN buffer_values_5pt TEXT")
            except aiosqlite.OperationalError:
                pass  # Column already exists
            
            # Add batch_number column if it doesn't exist (for existing databases)
            try:
                await db.execute("ALTER TABLE sensors ADD COLUMN batch_number TEXT")
            except aiosqlite.OperationalError:
                pass  # Column already exists
            
            # Add capture_timer column if it doesn't exist (for existing databases)
            try:
                await db.execute("ALTER TABLE sensors ADD COLUMN capture_timer INTEGER DEFAULT 30")
            except aiosqlite.OperationalError:
                pass  # Column already exists

            # Sensor mapping history table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS sensor_mapping_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sensor_id TEXT NOT NULL,
                    old_port TEXT,
                    new_port TEXT,
                    mapped_by INTEGER,
                    mapped_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                    reason TEXT,

                    FOREIGN KEY (sensor_id) REFERENCES sensors(sensor_id),
                    FOREIGN KEY (mapped_by) REFERENCES users(id)
                )
            """)

            # Calibrations table (UPDATED: added sensor_id and slope_total)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS calibrations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    calibration_id TEXT UNIQUE NOT NULL,
                    device_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    timestamp TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                    temperature REAL,
                    slope_average REAL,
                    slope_total REAL,
                    status TEXT DEFAULT 'completed',
                    performed_by INTEGER REFERENCES users(id),
                    sensor_id TEXT,
                    phCalCoeff TEXT,
                    notes TEXT,

                    FOREIGN KEY (sensor_id) REFERENCES sensors(sensor_id)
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
                    timestamp TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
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

            # Temporary logs table (UPDATED: added sensor_id)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS temporary_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    user_name TEXT DEFAULT '',
                    date_time TEXT NOT NULL,
                    ph REAL NOT NULL,
                    temperature REAL NOT NULL,
                    field1 TEXT DEFAULT '',
                    field2 TEXT DEFAULT '',
                    field3 TEXT DEFAULT '',
                    custom_field_1 TEXT DEFAULT '',
                    custom_field_2 TEXT DEFAULT '',
                    mode TEXT NOT NULL,
                    sensor_id TEXT,
                    created_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),

                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                    FOREIGN KEY (sensor_id) REFERENCES sensors(sensor_id)
                )
            """)

            # All logs table (UPDATED: added sensor_id)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS all_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    user_name TEXT DEFAULT '',
                    date_time TEXT NOT NULL,
                    ph REAL NOT NULL,
                    temperature REAL NOT NULL,
                    field1 TEXT DEFAULT '',
                    field2 TEXT DEFAULT '',
                    field3 TEXT DEFAULT '',
                    custom_field_1 TEXT DEFAULT '',
                    custom_field_2 TEXT DEFAULT '',
                    mode TEXT NOT NULL,
                    sensor_id TEXT,
                    created_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),

                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                    FOREIGN KEY (sensor_id) REFERENCES sensors(sensor_id)
                )
            """)

            # NOTE: Devices table removed - using sensors table instead
            # All device functionality now uses the sensors table

            # ============================================
            # ALERT SYSTEM TABLES (UPDATED: added sensor_id)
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
                    sensor_id TEXT,
                    created_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),

                    FOREIGN KEY (sensor_id) REFERENCES sensors(sensor_id)
                )
            """)

            # Alert settings table - stores threshold configurations
            await db.execute("""
                CREATE TABLE IF NOT EXISTS alert_settings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sensor_type TEXT NOT NULL,
                    sensor_id TEXT,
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

            # ============================================
            # CREATE INDEXES
            # ============================================

            # User indexes
            await db.execute("CREATE INDEX IF NOT EXISTS idx_users_username ON users(username)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)")

            # Session indexes
            await db.execute("CREATE INDEX IF NOT EXISTS idx_sessions_token ON sessions(token)")

            # Sensor indexes (NEW)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_sensors_sensor_id ON sensors(sensor_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_sensors_hardware_port ON sensors(hardware_port)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_sensors_type ON sensors(sensor_type)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_sensors_status ON sensors(connection_status)")

            # Calibration indexes
            await db.execute("CREATE INDEX IF NOT EXISTS idx_calibrations_device ON calibrations(device_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_calibrations_sensor_id ON calibrations(sensor_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_calibrations_performed_by ON calibrations(performed_by)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_calibrations_timestamp ON calibrations(timestamp)")

            # Audit log indexes
            await db.execute("CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_logs(user_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON audit_logs(timestamp)")

            # Log indexes (UPDATED: added sensor_id indexes)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_temporary_logs_user_id ON temporary_logs(user_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_temporary_logs_date_time ON temporary_logs(date_time)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_temporary_logs_sensor_id ON temporary_logs(sensor_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_all_logs_user_id ON all_logs(user_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_all_logs_date_time ON all_logs(date_time)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_all_logs_sensor_id ON all_logs(sensor_id)")

            # NOTE: Device indexes removed - using sensor indexes instead

            # Alert indexes (UPDATED: added sensor_id index)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_alerts_sensor_type ON alerts(sensor_type)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_alerts_sensor_id ON alerts(sensor_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_alerts_severity ON alerts(severity)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_alerts_is_active ON alerts(is_active)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_alerts_created_at ON alerts(created_at)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_alert_settings_sensor_type ON alert_settings(sensor_type)")

            await db.commit()
            logger.info("✅ Database initialized successfully")
            logger.info("✅ Multi-sensor tables created successfully")
            logger.info("✅ Alert tables created successfully")

            # Seed default data
            await self._seed_default_alert_settings(db)
            await self._create_default_roles(db)  # Create roles first
            await self._create_default_permissions(db)
            await self._create_default_admin(db)
            # NOTE: _seed_devices removed - sensors are created by background task
            
            # Ensure schema is complete (run migrations even for new DBs to be safe)
            await self._run_migrations(db)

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
                INSERT OR IGNORE INTO module_permissions (role, module_name, access_level)
                VALUES (?, ?, ?)
            """, (role, module, access))

        await db.commit()
        logger.info("✅ Default permissions created")
    
    async def _create_default_roles(self, db: aiosqlite.Connection):
        """Create or update default roles (Admin, Lab User, Viewer) with their permissions"""
        # Define default roles with their permissions based on strict matrix
        ENHANCED_ROLES = {
            'admin': {
                'display_name': 'Admin',
                'description': 'Full access to all system functionalities and configurations',
                'permissions': [
                    'view_live_data', 'view_historical_data', 'view_device_status',
                    'view_calibration_reports', 'view_audit_trail', 'view_sensor_details',
                    'view_alert_history', 'perform_calibration', 'add_sample_metadata',
                    'export_data', 'reconnect_sensor', 'acknowledge_alerts',
                    'print_reports', 'create_manual_logs', 'delete_logs',
                    'edit_sensor_settings', 'configure_alerts', 'manage_users',
                    'assign_roles', 'configure_device', 'firmware_update',
                    'manage_roles', 'view_system_logs', 'backup_restore_data',
                    'configure_network'
                ]
            },
            'lab_manager': {
                'display_name': 'Lab User',  # Renamed from Lab Manager as requested
                'description': 'Lab operations: Calibration, Measurements, Reporting. No settings access.',
                'permissions': [
                    'view_live_data', 'view_historical_data', 'view_device_status',
                    'view_calibration_reports', 'view_audit_trail', 'view_sensor_details',
                    'view_alert_history', 'perform_calibration', 'add_sample_metadata',
                    'export_data', 'reconnect_sensor', 'acknowledge_alerts',
                    'print_reports', 'create_manual_logs' 
                    # STRICTLY EXCLUDED: edit_sensor_settings, configure_alerts, manage_users, assign_roles, configure_device, firmware_update
                ]
            },
            'viewer': {
                'display_name': 'Viewer',
                'description': 'View and export reports, limited data access',
                'permissions': [
                    'view_live_data', 'view_historical_data', 'view_device_status',
                    'view_calibration_reports', 'view_audit_trail', 'view_sensor_details',
                    'view_alert_history'
                ]
            }
        }
        
        logger.info("Checking and enforcing default role permissions...")
        
        for role_name, role_data in ENHANCED_ROLES.items():
            # 1. Update or Insert Role
            # Check if role exists
            cursor = await db.execute("SELECT id FROM roles WHERE name = ?", (role_name,))
            row = await cursor.fetchone()
            
            if row:
                role_id = row[0]
                # Update display name and description if changed
                await db.execute("""
                    UPDATE roles 
                    SET display_name = ?, description = ?
                    WHERE id = ?
                """, (role_data['display_name'], role_data['description'], role_id))
                logger.info(f"🔄 Updated role definition for {role_data['display_name']}")
            else:
                # Insert new role
                cursor = await db.execute("""
                    INSERT INTO roles (name, display_name, description, is_predefined, is_active)
                    VALUES (?, ?, ?, ?, ?)
                """, (role_name, role_data['display_name'], role_data['description'], True, True))
                role_id = cursor.lastrowid
                logger.info(f"✅ Created new role: {role_data['display_name']}")
            
            # 2. Enforce Permissions (Delete all and re-insert to match matrix strictly)
            await db.execute("DELETE FROM role_permissions WHERE role_id = ?", (role_id,))
            
            for permission_key in role_data['permissions']:
                await db.execute("""
                    INSERT INTO role_permissions (role_id, permission_key, is_granted)
                    VALUES (?, ?, ?)
                """, (role_id, permission_key, True))
            
            logger.info(f"🔐 Enforced {len(role_data['permissions'])} permissions for {role_data['display_name']}")
        
        await db.commit()
        logger.info("✅ Default roles and permissions synchronized")

    async def _create_default_admin(self, db: aiosqlite.Connection):
        """Create default admin user if no users exist"""
        cursor = await db.execute("SELECT COUNT(*) FROM users")
        count = (await cursor.fetchone())[0]

        if count == 0:
            from passlib.hash import bcrypt
            from ..services.auth_service import AuthService
            # Use optimized bcrypt rounds for Raspberry Pi performance
            default_password = bcrypt.using(rounds=AuthService.BCRYPT_ROUNDS).hash("admin123")
            
            # Get admin role_id
            cursor = await db.execute("SELECT id FROM roles WHERE name = 'admin'")
            admin_role = await cursor.fetchone()
            admin_role_id = admin_role[0] if admin_role else None

            await db.execute("""
                INSERT INTO users (username, email, password_hash, role, role_id, full_name, is_active, session_timeout)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, ("admin", "admin@electrolab.com", default_password, "admin", admin_role_id, "System Administrator", True, 3600))

            await db.commit()
            logger.warning(f"⚠️ Default admin user created: username='admin', password='admin123' - CHANGE THIS! (bcrypt rounds={AuthService.BCRYPT_ROUNDS})")

    # NOTE: _seed_devices method removed - sensors are created by background task (ensure_four_sensors_exist)

    async def _initialize_pool(self):
        """Initialize connection pool"""
        if self._pool_initialized:
            return
        
        async with self._pool_lock:
            if self._pool_initialized:
                return
            
            # Create initial connections
            for _ in range(self.pool_size):
                conn = await aiosqlite.connect(self.db_path)
                conn.row_factory = aiosqlite.Row
                await self._pool.put(conn)
            
            self._pool_initialized = True
            logger.info(f"✅ Database connection pool initialized with {self.pool_size} connections")

    async def get_connection(self) -> aiosqlite.Connection:
        """Get database connection from pool"""
        await self._initialize_pool()
        
        try:
            # Try to get connection from pool (with timeout)
            conn = await asyncio.wait_for(self._pool.get(), timeout=5.0)
            return conn
        except asyncio.TimeoutError:
            # Pool exhausted, create temporary connection
            logger.warning("Connection pool exhausted, creating temporary connection")
            conn = await aiosqlite.connect(self.db_path)
            conn.row_factory = aiosqlite.Row
            return conn

    async def return_connection(self, conn: aiosqlite.Connection):
        """Return connection to pool"""
        try:
            # Check if connection is still valid
            await conn.execute("SELECT 1")
            # Return to pool if there's space
            try:
                self._pool.put_nowait(conn)
            except asyncio.QueueFull:
                # Pool is full, close this connection
                await conn.close()
        except Exception as e:
            # Connection is invalid, close it
            logger.warning(f"Connection invalid, closing: {e}")
            try:
                await conn.close()
            except:
                pass

    async def close_pool(self):
        """Close all connections in pool"""
        while not self._pool.empty():
            try:
                conn = self._pool.get_nowait()
                await conn.close()
            except asyncio.QueueEmpty:
                break
        self._pool_initialized = False
        logger.info("Database connection pool closed")

    async def _run_migrations(self, db: aiosqlite.Connection):
        """Run schema migrations to ensure new columns exist in old databases"""
        try:
            logger.info("Checking for schema updates...")
            
            # 1. Sensors table updates
            updates = [
                ("sensors", "device_id", "TEXT DEFAULT 'EPT2006'"),
                ("sensors", "buffer_values_3pt", "TEXT"),
                ("sensors", "buffer_values_5pt", "TEXT"),
                ("sensors", "batch_number", "TEXT"),
                ("sensors", "capture_timer", "INTEGER DEFAULT 30"),
                
                # 2. Alerts table updates (Critical fix)
                ("alerts", "sensor_id", "TEXT"),
                
                # 3. Calibrations table updates
                ("calibrations", "sensor_id", "TEXT"),
                ("calibrations", "slope_total", "REAL"),
                
                # 4. Logs table updates
                ("temporary_logs", "sensor_id", "TEXT"),
                ("all_logs", "sensor_id", "TEXT"),
                
                # 5. Alert Settings updates
                ("alert_settings", "sensor_id", "TEXT"),
            ]
            
            for table, col, definition in updates:
                try:
                    await db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")
                    logger.info(f"✅ Applied migration: Added {col} to {table}")
                except aiosqlite.OperationalError:
                    pass  # Column likely exists
            
            await db.commit()
        except Exception as e:
            logger.error(f"Error running migrations: {e}")
# Global database instance
db_instance = Database()


async def get_db() -> aiosqlite.Connection:
    """Dependency for FastAPI routes - uses connection pool"""
    conn = await db_instance.get_connection()
    try:
        yield conn
    finally:
        await db_instance.return_connection(conn)