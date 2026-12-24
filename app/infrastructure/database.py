"""SQLite access: schema, versioned migrations, default data and a small connection pool.

All timestamps are stored as local time (the instrument shows local time) and must be
compared with `datetime('now', 'localtime')`, never plain `datetime('now')`.
"""
import asyncio
import logging
from pathlib import Path
from typing import Awaitable, Callable, List, Optional, Tuple

import aiosqlite

from ..config import settings
from ..services import audit_policies

logger = logging.getLogger(__name__)

# crest-backend/ - relative paths in settings are resolved against it, not the cwd.
BACKEND_DIR = Path(__file__).resolve().parents[2]

LOCAL_NOW = "STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')"


def resolve_path(value: str) -> Path:
    """Absolute path for a setting that may be relative to the backend folder."""
    path = Path(value).expanduser()
    return path if path.is_absolute() else BACKEND_DIR / path


DATABASE_PATH = resolve_path(settings.DATABASE_PATH)

# Permissions the built-in `admin` role must always keep, so nobody can lock
# every administrator out of user and role management.
ADMIN_LOCKED_PERMISSIONS = ("manage_users", "assign_roles", "manage_roles")

# Old role strings that are still found in databases created by earlier versions.
LEGACY_ROLE_NAMES = {
    "lab_tech": "lab_manager",
    "operator": "lab_manager",
    "super_admin": "admin",
}

DEFAULT_ROLES = {
    "admin": {
        "display_name": "Admin",
        "description": "Full access to all system functionalities and configurations",
        "permissions": [
            "view_live_data", "view_historical_data", "view_device_status",
            "view_calibration_reports", "view_audit_trail", "view_sensor_details",
            "view_alert_history", "perform_calibration", "add_sample_metadata",
            "export_data", "reconnect_sensor", "acknowledge_alerts",
            "print_reports", "create_manual_logs", "delete_logs",
            "edit_sensor_settings", "configure_alerts", "manage_users",
            "assign_roles", "configure_device", "firmware_update",
            "manage_roles", "view_system_logs", "backup_restore_data",
            "configure_network", "esign_prepare", "esign_review", "esign_approve",
            "esign_reject", "esign_configure", "manage_probes",
            "file_manager_view", "file_manager_download", "file_manager_manage",
            "audit_trail_view_all", "retire_probes", "override_probe_restriction",
        ],
    },
    "lab_manager": {
        "display_name": "Lab User",
        "description": "Lab operations: Calibration, Measurements, Reporting. No settings access.",
        "permissions": [
            "view_live_data", "view_historical_data", "view_device_status",
            "view_calibration_reports", "view_audit_trail", "view_sensor_details",
            "view_alert_history", "perform_calibration", "add_sample_metadata",
            "export_data", "reconnect_sensor", "acknowledge_alerts",
            "print_reports", "create_manual_logs", "esign_prepare", "manage_probes",
            "file_manager_view", "file_manager_download",
        ],
    },
    "viewer": {
        "display_name": "Viewer",
        "description": "View and export reports, limited data access",
        "permissions": [
            "view_live_data", "view_historical_data", "view_device_status",
            "view_calibration_reports", "view_audit_trail", "view_sensor_details",
            "view_alert_history", "file_manager_view",
        ],
    },
    "auditor": {
        "display_name": "Auditor",
        "description": "Independent review: reads records, audit trail and system health, and "
                       "signs as reviewer. Cannot measure, calibrate or change settings.",
        "permissions": [
            "view_live_data", "view_historical_data", "view_device_status",
            "view_calibration_reports", "view_audit_trail", "view_sensor_details",
            "view_alert_history", "audit_trail_view_all", "export_data", "view_system_logs",
            "file_manager_view", "file_manager_download", "esign_review", "esign_reject",
        ],
    },
}

# Legacy coarse-grained matrix, still served by GET /api/auth/permissions.
DEFAULT_MODULE_PERMISSIONS = [
    ("admin", "sensor_measurement", "full"),
    ("admin", "calibration", "full"),
    ("admin", "data_export", "full"),
    ("admin", "user_management", "full"),
    ("admin", "system_settings", "full"),
    ("admin", "audit_trail", "full"),
    ("lab_manager", "sensor_measurement", "full"),
    ("lab_manager", "calibration", "full"),
    ("lab_manager", "data_export", "full"),
    ("lab_manager", "user_management", "no_access"),
    ("lab_manager", "system_settings", "no_access"),
    ("lab_manager", "audit_trail", "full"),
    ("viewer", "sensor_measurement", "read_only"),
    ("viewer", "calibration", "no_access"),
    ("viewer", "data_export", "no_access"),
    ("viewer", "user_management", "no_access"),
    ("viewer", "system_settings", "no_access"),
    ("viewer", "audit_trail", "no_access"),
]

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS roles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    display_name TEXT NOT NULL,
    description TEXT,
    is_predefined BOOLEAN DEFAULT 0,
    is_active BOOLEAN DEFAULT 1,
    created_at TIMESTAMP DEFAULT ({LOCAL_NOW}),
    updated_at TIMESTAMP DEFAULT ({LOCAL_NOW})
);

CREATE TABLE IF NOT EXISTS role_permissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role_id INTEGER NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    permission_key TEXT NOT NULL,
    is_granted BOOLEAN DEFAULT 1,
    created_at TIMESTAMP DEFAULT ({LOCAL_NOW}),
    UNIQUE(role_id, permission_key)
);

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
    must_change_password BOOLEAN DEFAULT FALSE,
    created_at TIMESTAMP DEFAULT ({LOCAL_NOW}),
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    last_login TIMESTAMP
);

CREATE TABLE IF NOT EXISTS module_permissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role TEXT NOT NULL,
    module_name TEXT NOT NULL,
    access_level TEXT NOT NULL CHECK (access_level IN ('full', 'read_only', 'no_access')),
    UNIQUE(role, module_name)
);

-- `token` holds the SHA-256 hash of the bearer token, never the token itself.
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    token TEXT UNIQUE NOT NULL,
    ip_address TEXT,
    user_agent TEXT,
    created_at TIMESTAMP DEFAULT ({LOCAL_NOW}),
    expires_at TIMESTAMP,
    is_active BOOLEAN DEFAULT TRUE
);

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
    created_at TIMESTAMP DEFAULT ({LOCAL_NOW}),
    created_by INTEGER REFERENCES users(id),
    notes TEXT
);

CREATE TABLE IF NOT EXISTS sensor_mapping_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sensor_id TEXT NOT NULL,
    old_port TEXT,
    new_port TEXT,
    mapped_by INTEGER,
    mapped_at TIMESTAMP DEFAULT ({LOCAL_NOW}),
    reason TEXT,
    FOREIGN KEY (sensor_id) REFERENCES sensors(sensor_id),
    FOREIGN KEY (mapped_by) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS calibrations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    calibration_id TEXT UNIQUE NOT NULL,
    device_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    timestamp TIMESTAMP DEFAULT ({LOCAL_NOW}),
    temperature REAL,
    slope_average REAL,
    slope_total REAL,
    status TEXT DEFAULT 'completed',
    performed_by INTEGER REFERENCES users(id),
    sensor_id TEXT,
    phCalCoeff TEXT,
    notes TEXT,
    FOREIGN KEY (sensor_id) REFERENCES sensors(sensor_id)
);

CREATE TABLE IF NOT EXISTS calibration_points (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    calibration_id INTEGER REFERENCES calibrations(id) ON DELETE CASCADE,
    step INTEGER NOT NULL,
    buffer_ph REAL NOT NULL,
    buffer_name TEXT NOT NULL,
    captured_voltage REAL NOT NULL,
    datetime TIMESTAMP NOT NULL,
    UNIQUE(calibration_id, step)
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TIMESTAMP DEFAULT ({LOCAL_NOW}),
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
);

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
    created_at TIMESTAMP DEFAULT ({LOCAL_NOW}),
    FOREIGN KEY (user_id) REFERENCES users(id),
    FOREIGN KEY (sensor_id) REFERENCES sensors(sensor_id)
);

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
    created_at TIMESTAMP DEFAULT ({LOCAL_NOW}),
    FOREIGN KEY (user_id) REFERENCES users(id),
    FOREIGN KEY (sensor_id) REFERENCES sensors(sensor_id)
);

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
    created_at TIMESTAMP DEFAULT ({LOCAL_NOW}),
    FOREIGN KEY (sensor_id) REFERENCES sensors(sensor_id)
);

CREATE TABLE IF NOT EXISTS alert_settings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sensor_type TEXT NOT NULL,
    sensor_id TEXT,
    mode TEXT NOT NULL CHECK (mode IN ('Min Only', 'Max Only', 'Both')),
    min_value REAL NOT NULL,
    max_value REAL NOT NULL,
    enabled BOOLEAN DEFAULT TRUE,
    severity TEXT NOT NULL CHECK (severity IN ('Info', 'Warning', 'Critical')),
    escalation_enabled BOOLEAN DEFAULT FALSE,
    escalation_time_minutes INTEGER DEFAULT 30,
    escalation_severity TEXT DEFAULT 'Critical',
    rate_limit_minutes INTEGER DEFAULT 5,
    auto_acknowledge_minutes INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT ({LOCAL_NOW}),
    updated_at TIMESTAMP DEFAULT ({LOCAL_NOW}),
    created_by INTEGER REFERENCES users(id),
    updated_by INTEGER REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS alert_escalation_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id INTEGER NOT NULL REFERENCES alerts(id) ON DELETE CASCADE,
    from_severity TEXT NOT NULL,
    to_severity TEXT NOT NULL,
    escalated_at TIMESTAMP DEFAULT ({LOCAL_NOW}),
    reason TEXT
);
"""

_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_users_username ON users(username)",
    "CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)",
    "CREATE INDEX IF NOT EXISTS idx_users_role_id ON users(role_id)",
    "CREATE INDEX IF NOT EXISTS idx_role_permissions_role_id ON role_permissions(role_id)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_token ON sessions(token)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_sensors_sensor_id ON sensors(sensor_id)",
    "CREATE INDEX IF NOT EXISTS idx_sensors_hardware_port ON sensors(hardware_port)",
    "CREATE INDEX IF NOT EXISTS idx_sensors_type ON sensors(sensor_type)",
    "CREATE INDEX IF NOT EXISTS idx_sensors_status ON sensors(connection_status)",
    "CREATE INDEX IF NOT EXISTS idx_calibrations_device ON calibrations(device_id)",
    "CREATE INDEX IF NOT EXISTS idx_calibrations_sensor_id ON calibrations(sensor_id)",
    "CREATE INDEX IF NOT EXISTS idx_calibrations_performed_by ON calibrations(performed_by)",
    "CREATE INDEX IF NOT EXISTS idx_calibrations_timestamp ON calibrations(timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_logs(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON audit_logs(timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_audit_module ON audit_logs(module)",
    "CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_logs(action)",
    "CREATE INDEX IF NOT EXISTS idx_audit_result ON audit_logs(result)",
    "CREATE INDEX IF NOT EXISTS idx_temporary_logs_user_id ON temporary_logs(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_temporary_logs_date_time ON temporary_logs(date_time)",
    "CREATE INDEX IF NOT EXISTS idx_temporary_logs_sensor_id ON temporary_logs(sensor_id)",
    "CREATE INDEX IF NOT EXISTS idx_all_logs_user_id ON all_logs(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_all_logs_date_time ON all_logs(date_time)",
    "CREATE INDEX IF NOT EXISTS idx_all_logs_sensor_id ON all_logs(sensor_id)",
    "CREATE INDEX IF NOT EXISTS idx_alerts_sensor_type ON alerts(sensor_type)",
    "CREATE INDEX IF NOT EXISTS idx_alerts_sensor_id ON alerts(sensor_id)",
    "CREATE INDEX IF NOT EXISTS idx_alerts_severity ON alerts(severity)",
    "CREATE INDEX IF NOT EXISTS idx_alerts_is_active ON alerts(is_active)",
    "CREATE INDEX IF NOT EXISTS idx_alerts_created_at ON alerts(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_alert_settings_sensor_type ON alert_settings(sensor_type)",
    "CREATE INDEX IF NOT EXISTS idx_escalation_alert_id ON alert_escalation_history(alert_id)",
]

# Columns that databases created by earlier versions may be missing.
_COLUMNS_ADDED_OVER_TIME = [
    ("users", "role_id", "INTEGER REFERENCES roles(id)"),
    ("users", "biometric_enrolled", "BOOLEAN DEFAULT FALSE"),
    ("users", "biometric_data", "TEXT"),
    ("users", "session_timeout", "INTEGER DEFAULT 3600"),
    ("users", "created_by", "INTEGER"),
    ("users", "last_login", "TIMESTAMP"),
    ("users", "must_change_password", "BOOLEAN DEFAULT FALSE"),
    ("sessions", "ip_address", "TEXT"),
    ("sessions", "user_agent", "TEXT"),
    ("sensors", "device_id", "TEXT DEFAULT 'EPT2006'"),
    ("sensors", "buffer_values_3pt", "TEXT"),
    ("sensors", "buffer_values_5pt", "TEXT"),
    ("sensors", "batch_number", "TEXT"),
    ("sensors", "capture_timer", "INTEGER DEFAULT 30"),
    ("alerts", "sensor_id", "TEXT"),
    ("calibrations", "sensor_id", "TEXT"),
    ("calibrations", "slope_total", "REAL"),
    ("calibrations", "phCalCoeff", "TEXT"),
    ("calibrations", "notes", "TEXT"),
    ("temporary_logs", "sensor_id", "TEXT"),
    ("all_logs", "sensor_id", "TEXT"),
    ("alert_settings", "sensor_id", "TEXT"),
    ("alert_settings", "escalation_enabled", "BOOLEAN DEFAULT FALSE"),
    ("alert_settings", "escalation_time_minutes", "INTEGER DEFAULT 30"),
    ("alert_settings", "escalation_severity", "TEXT DEFAULT 'Critical'"),
    ("alert_settings", "rate_limit_minutes", "INTEGER DEFAULT 5"),
    ("alert_settings", "auto_acknowledge_minutes", "INTEGER DEFAULT 0"),
    ("alert_settings", "created_by", "INTEGER"),
    ("alert_settings", "updated_by", "INTEGER"),
]


async def _column_names(db: aiosqlite.Connection, table: str) -> List[str]:
    cursor = await db.execute(f"PRAGMA table_info({table})")
    return [row[1] for row in await cursor.fetchall()]


async def _migration_add_missing_columns(db: aiosqlite.Connection) -> None:
    existing = {}
    for table, column, definition in _COLUMNS_ADDED_OVER_TIME:
        if table not in existing:
            existing[table] = await _column_names(db, table)
        if column not in existing[table]:
            await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            existing[table].append(column)
            logger.info("Migration: added %s.%s", table, column)


async def _migration_hash_session_tokens(db: aiosqlite.Connection) -> None:
    """Sessions used to store the raw bearer token. They cannot be converted, so end them."""
    await db.execute("DELETE FROM sessions")


async def _migration_fix_alert_setting_sensor_ids(db: aiosqlite.Connection) -> None:
    """Old builds saved per-sensor thresholds as PH-1..PH-9; the real ids are PH-001.."""
    cursor = await db.execute(
        "SELECT id, sensor_type, sensor_id FROM alert_settings WHERE sensor_id GLOB 'PH-[0-9]'"
    )
    for row in await cursor.fetchall():
        new_id = f"PH-{int(row[2][3:]):03d}"
        clash = await (await db.execute(
            "SELECT 1 FROM alert_settings WHERE sensor_type = ? AND sensor_id = ?", (row[1], new_id)
        )).fetchone()
        if clash:
            await db.execute("DELETE FROM alert_settings WHERE id = ?", (row[0],))
        else:
            await db.execute("UPDATE alert_settings SET sensor_id = ? WHERE id = ?", (new_id, row[0]))
    await db.execute("UPDATE alert_settings SET sensor_id = NULL WHERE sensor_id = ''")


async def _migration_utc_timestamps_to_local(db: aiosqlite.Connection) -> None:
    """Role `updated_at` was written with CURRENT_TIMESTAMP (UTC) while everything else is local."""
    await db.execute("""
        UPDATE roles
        SET updated_at = STRFTIME('%Y-%m-%d %H:%M:%f', updated_at, 'localtime')
        WHERE updated_at IS NOT NULL AND LENGTH(updated_at) = 19
    """)


async def _migration_log_temperature_flag(db: aiosqlite.Connection) -> None:
    """Logs now record whether the temperature was measured or the 25 °C fallback."""
    for table, column, definition in (
        ("temporary_logs", "temp_is_fallback", "BOOLEAN DEFAULT FALSE"),
        ("all_logs", "temp_is_fallback", "BOOLEAN DEFAULT FALSE"),
    ):
        if column not in await _column_names(db, table):
            await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


# -- Audit trail integrity (migration 6) --------------------------------------
_AUDIT_INTEGRITY_COLUMNS = [
    ("timestamp_utc", "TEXT"),
    ("performed_by_username", "TEXT"),
    ("performed_by_name", "TEXT"),
    ("performed_by_role", "TEXT"),
    ("module", "TEXT"),
    ("category", "TEXT"),
    ("reason", "TEXT"),
    ("result", "TEXT"),
    ("session_id", "TEXT"),
    ("sensor_id", "TEXT"),
    ("event_id", "TEXT"),
    ("change_set", "TEXT"),
    ("time_source", "TEXT"),
    ("clock_integrity", "TEXT"),
    ("previous_hash", "TEXT"),
    ("record_hash", "TEXT"),
]

# Audit rows can be added but never changed or removed. A future migration that has to
# backfill a new audit column must drop these triggers itself and call
# `ensure_audit_immutability` afterwards.
_AUDIT_TRIGGERS = [
    """CREATE TRIGGER IF NOT EXISTS prevent_audit_logs_update
       BEFORE UPDATE ON audit_logs
       BEGIN SELECT RAISE(ABORT, 'Audit trail records are immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS prevent_audit_logs_delete
       BEFORE DELETE ON audit_logs
       BEGIN SELECT RAISE(ABORT, 'Audit trail records are immutable'); END""",
]


async def ensure_audit_immutability(db: aiosqlite.Connection) -> None:
    for statement in _AUDIT_TRIGGERS:
        await db.execute(statement)


async def _migration_audit_trail_integrity(db: aiosqlite.Connection) -> None:
    """Fuller audit record plus a hash chain over every row, old rows included.

    Rows written before this migration get the actor's present username/name/role, a UTC
    timestamp derived from the stored local one, and `time_source = LEGACY_LOCAL`.
    """
    await db.execute("DROP TRIGGER IF EXISTS prevent_audit_logs_update")
    await db.execute("DROP TRIGGER IF EXISTS prevent_audit_logs_delete")

    existing = await _column_names(db, "audit_logs")
    for column, definition in _AUDIT_INTEGRITY_COLUMNS:
        if column not in existing:
            await db.execute(f"ALTER TABLE audit_logs ADD COLUMN {column} {definition}")

    await db.execute("""
        UPDATE audit_logs SET
            timestamp_utc = COALESCE(
                STRFTIME('%Y-%m-%d %H:%M:%f', timestamp, 'utc'),
                STRFTIME('%Y-%m-%d %H:%M:%f', 'now')),
            performed_by_username = COALESCE(
                (SELECT u.username FROM users u WHERE u.id = audit_logs.user_id),
                CASE WHEN user_id IS NULL THEN 'SYSTEM' END),
            performed_by_name = (SELECT u.full_name FROM users u WHERE u.id = audit_logs.user_id),
            performed_by_role = (SELECT u.role FROM users u WHERE u.id = audit_logs.user_id),
            time_source = 'LEGACY_LOCAL',
            clock_integrity = 'UNKNOWN'
        WHERE record_hash IS NULL
    """)

    columns = ", ".join(("id",) + audit_policies.HASHED_FIELDS)
    cursor = await db.execute(
        f"SELECT {columns} FROM audit_logs WHERE record_hash IS NULL ORDER BY id")
    rows = [dict(row) for row in await cursor.fetchall()]
    last = await (await db.execute(
        "SELECT record_hash FROM audit_logs WHERE record_hash IS NOT NULL ORDER BY id DESC LIMIT 1"
    )).fetchone()
    previous = last[0] if last else audit_policies.GENESIS
    for row in rows:
        row["module"] = audit_policies.module_for(row["action"], row["entity_type"])
        row["category"] = audit_policies.category_for(row["module"], row["action"])
        row["result"] = audit_policies.normalize_result(row["status"], row["action"])
        row["previous_hash"] = previous
        previous = audit_policies.record_hash(row)
        await db.execute(
            "UPDATE audit_logs SET module = ?, category = ?, result = ?, previous_hash = ?, "
            "record_hash = ? WHERE id = ?",
            (row["module"], row["category"], row["result"], row["previous_hash"], previous, row["id"]))
    if rows:
        logger.info("Migration: sealed %d existing audit records into the hash chain", len(rows))

    # One row per predecessor: the chain can never fork.
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_previous_hash ON audit_logs(previous_hash)")
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_event_id ON audit_logs(event_id) "
        "WHERE event_id IS NOT NULL")
    await ensure_audit_immutability(db)


# -- Account security (migration 7) -------------------------------------------
_ACCOUNT_SECURITY_USER_COLUMNS = [
    ("password_changed_at", "TIMESTAMP"),
    ("password_expires_at", "TIMESTAMP"),
    ("temp_password_expires_at", "TIMESTAMP"),
    ("failed_login_attempts", "INTEGER DEFAULT 0"),
    ("failed_login_window_started_at", "TIMESTAMP"),
    ("locked_until", "TIMESTAMP"),
    ("last_failed_login_at", "TIMESTAMP"),
]


async def _migration_account_security(db: aiosqlite.Connection) -> None:
    """Password history and expiry, persistent lockout, and the settings table behind them."""
    await db.executescript(f"""
        CREATE TABLE IF NOT EXISTS system_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT ({LOCAL_NOW}),
            updated_by INTEGER REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS password_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            password_hash TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT ({LOCAL_NOW}),
            created_by INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_password_history_user ON password_history(user_id, id);
        CREATE TABLE IF NOT EXISTS account_lock_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            event_type TEXT NOT NULL CHECK (event_type IN ('LOCKED', 'UNLOCKED')),
            attempt_count INTEGER DEFAULT 0,
            reason TEXT,
            performed_by INTEGER,
            created_at TIMESTAMP DEFAULT ({LOCAL_NOW})
        );
        CREATE INDEX IF NOT EXISTS idx_account_lock_events_user ON account_lock_events(user_id, id);
    """)
    existing = await _column_names(db, "users")
    for column, definition in _ACCOUNT_SECURITY_USER_COLUMNS:
        if column not in existing:
            await db.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")

    # The true age of existing passwords is unknown: their clock starts now, and the
    # current password becomes the first entry of each user's history.
    await db.execute(f"""
        UPDATE users SET
            password_changed_at = ({LOCAL_NOW}),
            password_expires_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime', '+365 days'),
            failed_login_attempts = 0
        WHERE password_changed_at IS NULL
    """)
    await db.execute("""
        INSERT INTO password_history (user_id, password_hash, created_by)
        SELECT u.id, u.password_hash, NULL FROM users u
        WHERE NOT EXISTS (SELECT 1 FROM password_history h WHERE h.user_id = u.id)
    """)


# -- Electronic signatures and re-authentication (migration 8) ----------------
ESIGN_PERMISSIONS = {
    "admin": ("esign_prepare", "esign_review", "esign_approve", "esign_reject", "esign_configure"),
    "lab_manager": ("esign_prepare",),
}

# Signature records, like audit records, can only ever be added.
_SIGNATURE_TRIGGERS = [
    """CREATE TRIGGER IF NOT EXISTS prevent_electronic_signatures_update
       BEFORE UPDATE ON electronic_signatures
       BEGIN SELECT RAISE(ABORT, 'Electronic signature records are immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS prevent_electronic_signatures_delete
       BEFORE DELETE ON electronic_signatures
       BEGIN SELECT RAISE(ABORT, 'Electronic signature records are immutable'); END""",
]


async def ensure_signature_immutability(db: aiosqlite.Connection) -> None:
    for statement in _SIGNATURE_TRIGGERS:
        await db.execute(statement)


async def _migration_electronic_signatures(db: aiosqlite.Connection) -> None:
    await db.executescript("""
        CREATE TABLE IF NOT EXISTS electronic_signatures (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            username TEXT NOT NULL,
            full_name TEXT,
            role TEXT,
            meaning TEXT NOT NULL,
            record_type TEXT NOT NULL,
            record_id TEXT NOT NULL,
            version_id TEXT NOT NULL DEFAULT 'V1',
            outcome_status TEXT NOT NULL,
            authentication_result TEXT NOT NULL,
            remarks TEXT,
            rejected_from_stage TEXT,
            return_stage TEXT,
            created_at TIMESTAMP NOT NULL,
            created_at_utc TEXT NOT NULL,
            ip_address TEXT,
            session_id TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_esign_record
            ON electronic_signatures(record_type, record_id, version_id, id);
        CREATE INDEX IF NOT EXISTS idx_esign_user ON electronic_signatures(user_id);
    """)
    if "reauthenticated_at" not in await _column_names(db, "sessions"):
        await db.execute("ALTER TABLE sessions ADD COLUMN reauthenticated_at TIMESTAMP")
    # Existing roles get the new signing permissions; new databases get them from DEFAULT_ROLES.
    for role_name, keys in ESIGN_PERMISSIONS.items():
        row = await (await db.execute("SELECT id FROM roles WHERE name = ?", (role_name,))).fetchone()
        if not row:
            continue
        for key in keys:
            await db.execute(
                "INSERT OR IGNORE INTO role_permissions (role_id, permission_key, is_granted) "
                "VALUES (?, ?, 1)", (row[0], key))


# -- Calibration acceptance, due dates and permanent records (migration 9) ----
_PERMANENT_TABLES = {
    "calibrations": "Calibration records are permanent",
    "calibration_points": "Calibration records are permanent",
    "calibration_invalidations": "Calibration invalidations are permanent",
}


async def ensure_calibration_immutability(db: aiosqlite.Connection) -> None:
    for table, message in _PERMANENT_TABLES.items():
        for verb in ("UPDATE", "DELETE"):
            await db.execute(
                f"CREATE TRIGGER IF NOT EXISTS prevent_{table}_{verb.lower()} BEFORE {verb} ON {table} "
                f"BEGIN SELECT RAISE(ABORT, '{message}'); END")


async def _migration_calibration_compliance(db: aiosqlite.Connection) -> None:
    for table, columns in (
        ("calibrations", (
            ("result", "TEXT"), ("failure_reasons", "TEXT"), ("slope_mv_per_ph", "REAL"),
            ("offset_mv", "REAL"), ("ph7_voltage_mv", "REAL"), ("max_deviation_ph", "REAL"),
            ("acceptance_profile", "TEXT"), ("next_due_at", "TIMESTAMP"), ("timestamp_utc", "TEXT"),
            ("operator_username", "TEXT"), ("operator_name", "TEXT"))),
        ("calibration_points", (("back_calculated_ph", "REAL"), ("deviation_ph", "REAL"))),
    ):
        existing = await _column_names(db, table)
        for column, kind in columns:
            if column not in existing:
                await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    await db.execute("""
        CREATE TABLE IF NOT EXISTS calibration_invalidations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            calibration_row_id INTEGER NOT NULL UNIQUE REFERENCES calibrations(id),
            reason TEXT NOT NULL,
            invalidated_by INTEGER REFERENCES users(id),
            invalidated_by_username TEXT,
            invalidated_at TIMESTAMP NOT NULL
        )""")
    # Records made before acceptance rules existed keep their status and have no verdict
    # (result stays NULL); they fall due one default period after they were made.
    await db.execute("""
        UPDATE calibrations SET
            next_due_at = strftime('%Y-%m-%d %H:%M:%f', timestamp, '+30 days'),
            operator_username = (SELECT username FROM users WHERE users.id = calibrations.performed_by),
            operator_name = (SELECT full_name FROM users WHERE users.id = calibrations.performed_by)
        WHERE next_due_at IS NULL AND status = 'completed'""")
    await ensure_calibration_immutability(db)


# -- Probe registry and permanent measurement records (migration 10) ----------
async def ensure_measurement_immutability(db: aiosqlite.Connection) -> None:
    for table, message in (("all_logs", "Measurement records are permanent"),
                           ("probe_events", "Probe history is permanent")):
        for verb in ("UPDATE", "DELETE"):
            await db.execute(
                f"CREATE TRIGGER IF NOT EXISTS prevent_{table}_{verb.lower()} BEFORE {verb} ON {table} "
                f"BEGIN SELECT RAISE(ABORT, '{message}'); END")


async def _migration_probes_and_measurements(db: aiosqlite.Connection) -> None:
    await db.executescript("""
        CREATE TABLE IF NOT EXISTS probes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            probe_id TEXT UNIQUE NOT NULL,
            serial_number TEXT UNIQUE NOT NULL,
            manufacturer TEXT,
            model TEXT,
            sensor_id TEXT,
            status TEXT NOT NULL DEFAULT 'Registered',
            notes TEXT,
            registered_at TIMESTAMP NOT NULL,
            registered_by INTEGER REFERENCES users(id),
            activated_at TIMESTAMP,
            retired_at TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_probes_sensor ON probes(sensor_id, status);
        CREATE TABLE IF NOT EXISTS probe_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            probe_id TEXT NOT NULL,
            event TEXT NOT NULL,
            old_status TEXT,
            new_status TEXT,
            sensor_id TEXT,
            detail TEXT,
            reason TEXT,
            performed_by INTEGER REFERENCES users(id),
            performed_by_username TEXT,
            created_at TIMESTAMP NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_probe_events_probe ON probe_events(probe_id, id);
    """)
    new_columns = (("record_id", "TEXT"), ("timestamp_utc", "TEXT"), ("voltage_mv", "REAL"),
                   ("calibration_id", "TEXT"), ("probe_id", "TEXT"), ("user_role", "TEXT"),
                   ("record_hash", "TEXT"))
    for table, columns in (("all_logs", new_columns), ("temporary_logs", new_columns),
                           ("calibrations", (("probe_id", "TEXT"),))):
        existing = await _column_names(db, table)
        for column, kind in columns:
            if column not in existing:
                await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_all_logs_record_id ON all_logs(record_id) "
        "WHERE record_id IS NOT NULL")
    for role_name in ("admin", "lab_manager"):
        row = await (await db.execute("SELECT id FROM roles WHERE name = ?", (role_name,))).fetchone()
        if row:
            await db.execute(
                "INSERT OR IGNORE INTO role_permissions (role_id, permission_key, is_granted) "
                "VALUES (?, 'manage_probes', 1)", (row[0],))
    await ensure_measurement_immutability(db)


# -- Managed files (migration 11) ---------------------------------------------
FILE_PERMISSIONS = {
    "admin": ("file_manager_view", "file_manager_download", "file_manager_manage"),
    "lab_manager": ("file_manager_view", "file_manager_download"),
    "viewer": ("file_manager_view",),
}


async def _grant(db: aiosqlite.Connection, grants: dict) -> None:
    """Give existing roles newly introduced permissions."""
    for role_name, keys in grants.items():
        row = await (await db.execute("SELECT id FROM roles WHERE name = ?", (role_name,))).fetchone()
        if not row:
            continue
        for key in keys:
            await db.execute(
                "INSERT OR IGNORE INTO role_permissions (role_id, permission_key, is_granted) "
                "VALUES (?, ?, 1)", (row[0], key))


async def ensure_file_immutability(db: aiosqlite.Connection) -> None:
    # Only a file's status may change; its identity, checksum and location never do.
    await db.execute("""
        CREATE TRIGGER IF NOT EXISTS prevent_managed_files_rewrite BEFORE UPDATE ON managed_files
        WHEN NEW.file_id IS NOT OLD.file_id OR NEW.checksum IS NOT OLD.checksum
          OR NEW.storage_path IS NOT OLD.storage_path OR NEW.file_size IS NOT OLD.file_size
          OR NEW.file_name IS NOT OLD.file_name OR NEW.version IS NOT OLD.version
          OR NEW.created_at IS NOT OLD.created_at OR NEW.created_by IS NOT OLD.created_by
          OR NEW.related_record_id IS NOT OLD.related_record_id
        BEGIN SELECT RAISE(ABORT, 'Managed file records are permanent'); END""")
    await db.execute("""
        CREATE TRIGGER IF NOT EXISTS prevent_managed_files_delete BEFORE DELETE ON managed_files
        BEGIN SELECT RAISE(ABORT, 'Managed file records are permanent'); END""")


async def _migration_managed_files(db: aiosqlite.Connection) -> None:
    await db.executescript("""
        CREATE TABLE IF NOT EXISTS managed_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_id TEXT UNIQUE NOT NULL,
            file_name TEXT NOT NULL,
            file_type TEXT NOT NULL,
            category TEXT NOT NULL,
            report_type TEXT NOT NULL,
            storage_path TEXT UNIQUE NOT NULL,
            file_size INTEGER NOT NULL,
            checksum TEXT NOT NULL,
            created_by INTEGER REFERENCES users(id),
            created_by_username TEXT,
            created_by_role TEXT,
            created_at TIMESTAMP NOT NULL,
            created_at_utc TEXT NOT NULL,
            related_record_id TEXT,
            sensor_id TEXT,
            filters TEXT,
            version INTEGER NOT NULL DEFAULT 1,
            file_status TEXT NOT NULL DEFAULT 'ACTIVE',
            status_reason TEXT,
            status_changed_at TIMESTAMP,
            status_changed_by TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_managed_files_record
            ON managed_files(category, report_type, related_record_id, version);
        CREATE INDEX IF NOT EXISTS idx_managed_files_status ON managed_files(file_status);
    """)
    await _grant(db, FILE_PERMISSIONS)
    await _grant(db, {"admin": ("audit_trail_view_all",)})
    await ensure_file_immutability(db)


# -- Probe management: master data, history, usage, photos (migration 12) ------
_PROBE_MASTER_COLUMNS = (
    ("name", "TEXT"), ("probe_type", "TEXT"), ("technology", "TEXT"),
    ("measurement_type", "TEXT NOT NULL DEFAULT 'PH'"), ("measurement_range", "TEXT"),
    ("temperature_range", "TEXT"),
    # Calendar dates, stored as yyyy-MM-dd text.
    ("manufacturing_date", "TEXT"), ("purchase_date", "TEXT"), ("activation_date", "TEXT"),
    ("manufacturer_expiry_date", "TEXT"),
    # 0 = no operational-life limit / the application-wide calibration frequency.
    ("operational_life_months", "INTEGER NOT NULL DEFAULT 0"),
    ("calibration_interval_days", "INTEGER NOT NULL DEFAULT 0"),
    ("lifecycle_reason", "TEXT"), ("updated_at", "TIMESTAMP"),
)


async def ensure_probe_history_immutability(db: aiosqlite.Connection) -> None:
    for table in ("probe_assignments", "probe_usage_sessions", "probe_use_overrides"):
        await db.execute(
            f"CREATE TRIGGER IF NOT EXISTS prevent_{table}_delete BEFORE DELETE ON {table} "
            "BEGIN SELECT RAISE(ABORT, 'Probe history is permanent'); END")
    await db.execute(
        "CREATE TRIGGER IF NOT EXISTS prevent_probe_use_overrides_update BEFORE UPDATE ON probe_use_overrides "
        "BEGIN SELECT RAISE(ABORT, 'Probe history is permanent'); END")
    # An assignment or a session may only be closed, once; what it recorded never changes.
    await db.execute("""
        CREATE TRIGGER IF NOT EXISTS prevent_probe_assignments_rewrite BEFORE UPDATE ON probe_assignments
        WHEN OLD.unassigned_at IS NOT NULL OR NEW.probe_id IS NOT OLD.probe_id
          OR NEW.sensor_id IS NOT OLD.sensor_id OR NEW.assigned_at IS NOT OLD.assigned_at
          OR NEW.assigned_by_username IS NOT OLD.assigned_by_username OR NEW.reason IS NOT OLD.reason
        BEGIN SELECT RAISE(ABORT, 'Probe history is permanent'); END""")
    await db.execute("""
        CREATE TRIGGER IF NOT EXISTS prevent_probe_usage_sessions_rewrite BEFORE UPDATE ON probe_usage_sessions
        WHEN OLD.ended_at IS NOT NULL OR NEW.probe_id IS NOT OLD.probe_id
          OR NEW.sensor_id IS NOT OLD.sensor_id OR NEW.user_id IS NOT OLD.user_id
          OR NEW.started_at IS NOT OLD.started_at
        BEGIN SELECT RAISE(ABORT, 'Probe history is permanent'); END""")


async def _migration_probe_management(db: aiosqlite.Connection) -> None:
    existing = await _column_names(db, "probes")
    for column, kind in _PROBE_MASTER_COLUMNS:
        if column not in existing:
            await db.execute(f"ALTER TABLE probes ADD COLUMN {column} {kind}")
    await db.executescript("""
        CREATE TABLE IF NOT EXISTS probe_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            probe_id TEXT NOT NULL,
            sensor_id TEXT NOT NULL,
            assigned_at TIMESTAMP NOT NULL,
            assigned_by_username TEXT,
            reason TEXT,
            unassigned_at TIMESTAMP,
            unassigned_by_username TEXT,
            end_reason TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_probe_assignments_probe ON probe_assignments(probe_id, id);
        CREATE TABLE IF NOT EXISTS probe_usage_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            probe_id TEXT NOT NULL,
            sensor_id TEXT NOT NULL,
            user_id INTEGER REFERENCES users(id),
            username TEXT,
            started_at TIMESTAMP NOT NULL,
            last_seen_at TIMESTAMP NOT NULL,
            ended_at TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_probe_usage_probe ON probe_usage_sessions(probe_id, id);
        CREATE INDEX IF NOT EXISTS idx_probe_usage_open ON probe_usage_sessions(sensor_id)
            WHERE ended_at IS NULL;
        CREATE TABLE IF NOT EXISTS probe_use_overrides (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            probe_id TEXT NOT NULL,
            sensor_id TEXT NOT NULL,
            usage_session_id INTEGER NOT NULL REFERENCES probe_usage_sessions(id),
            user_id INTEGER REFERENCES users(id),
            blocked_because TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at TIMESTAMP NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_probe_overrides_session ON probe_use_overrides(usage_session_id);
        CREATE TABLE IF NOT EXISTS probe_photos (
            probe_id TEXT PRIMARY KEY,
            image BLOB NOT NULL,
            sha256 TEXT NOT NULL,
            updated_at TIMESTAMP NOT NULL,
            updated_by INTEGER REFERENCES users(id)
        );
        CREATE INDEX IF NOT EXISTS idx_calibrations_probe ON calibrations(probe_id);
        CREATE INDEX IF NOT EXISTS idx_all_logs_probe ON all_logs(probe_id);
        CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_logs(entity_type, entity_id);
    """)
    # Probes already in service: their operational life started when they were activated.
    await db.execute("UPDATE probes SET activation_date = substr(activated_at, 1, 10) "
                     "WHERE activation_date IS NULL AND activated_at IS NOT NULL")
    await db.execute("""
        INSERT INTO probe_assignments (probe_id, sensor_id, assigned_at, reason)
        SELECT probe_id, sensor_id, COALESCE(activated_at, registered_at),
               'In service before assignment history was kept'
        FROM probes p
        WHERE status IN ('Active', 'Restricted') AND sensor_id IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM probe_assignments a
                          WHERE a.probe_id = p.probe_id AND a.unassigned_at IS NULL)""")
    await _grant(db, {"admin": ("retire_probes", "override_probe_restriction")})
    await ensure_probe_history_immutability(db)


# -- Forgotten administrator password (migration 13) ---------------------------
async def _migration_password_recovery(db: aiosqlite.Connection) -> None:
    # Times are Unix seconds. One pending request per administrator.
    await db.executescript("""
        CREATE TABLE IF NOT EXISTS password_recovery_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_code TEXT NOT NULL,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            admin_email TEXT NOT NULL,
            instrument_id TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'PENDING',
            finished_at INTEGER
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_recovery_pending ON password_recovery_requests(user_id)
            WHERE status = 'PENDING';
        CREATE INDEX IF NOT EXISTS idx_recovery_created ON password_recovery_requests(created_at);
    """)


Migration = Tuple[int, str, Callable[[aiosqlite.Connection], Awaitable[None]]]

# Append only. Never edit or reorder an entry that has shipped.
MIGRATIONS: List[Migration] = [
    (1, "add_missing_columns", _migration_add_missing_columns),
    (2, "hash_session_tokens", _migration_hash_session_tokens),
    (3, "fix_alert_setting_sensor_ids", _migration_fix_alert_setting_sensor_ids),
    (4, "utc_timestamps_to_local", _migration_utc_timestamps_to_local),
    (5, "log_temperature_flag", _migration_log_temperature_flag),
    (6, "audit_trail_integrity", _migration_audit_trail_integrity),
    (7, "account_security", _migration_account_security),
    (8, "electronic_signatures", _migration_electronic_signatures),
    (9, "calibration_compliance", _migration_calibration_compliance),
    (10, "probes_and_measurements", _migration_probes_and_measurements),
    (11, "managed_files", _migration_managed_files),
    (12, "probe_management", _migration_probe_management),
    (13, "password_recovery", _migration_password_recovery),
]


class Database:
    def __init__(self, db_path: Path = DATABASE_PATH, pool_size: Optional[int] = None):
        self.db_path = Path(db_path)
        self.pool_size = max(1, pool_size or settings.DB_POOL_SIZE)
        # Extra short-lived connections allowed when the pool is busy.
        self.max_overflow = self.pool_size
        self._pool: Optional[asyncio.Queue] = None
        self._overflow_in_use = 0
        self._pool_lock: Optional[asyncio.Lock] = None

    # ------------------------------------------------------------------
    # Connections
    # ------------------------------------------------------------------
    async def _open(self) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(self.db_path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON")
        await conn.execute("PRAGMA busy_timeout = 5000")
        await conn.execute("PRAGMA journal_mode = WAL")
        await conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    async def _initialize_pool(self) -> None:
        if self._pool is not None:
            return
        if self._pool_lock is None:
            self._pool_lock = asyncio.Lock()
        async with self._pool_lock:
            if self._pool is not None:
                return
            pool: asyncio.Queue = asyncio.Queue(maxsize=self.pool_size)
            for _ in range(self.pool_size):
                await pool.put(await self._open())
            self._pool = pool
            logger.info("Database connection pool ready (%d connections)", self.pool_size)

    async def get_connection(self) -> aiosqlite.Connection:
        """Borrow a connection. Always give it back with `return_connection`."""
        await self._initialize_pool()
        try:
            return self._pool.get_nowait()
        except asyncio.QueueEmpty:
            pass

        if self._overflow_in_use < self.max_overflow:
            self._overflow_in_use += 1
            try:
                conn = await self._open()
            except Exception:
                self._overflow_in_use -= 1
                raise
            conn._crest_overflow = True  # closed, not pooled, on return
            return conn

        # Hard cap reached: wait for a pooled connection instead of opening more.
        return await self._pool.get()

    async def return_connection(self, conn: aiosqlite.Connection) -> None:
        """Give a connection back. Any uncommitted work is rolled back first."""
        overflow = getattr(conn, "_crest_overflow", False)
        try:
            if conn.in_transaction:
                await conn.rollback()
        except Exception as exc:
            logger.warning("Dropping database connection that failed to roll back: %s", exc)
            await self._discard(conn, overflow)
            if not overflow and self._pool is not None:
                # Keep the pool at full strength.
                try:
                    self._pool.put_nowait(await self._open())
                except Exception as open_exc:
                    logger.error("Could not replace database connection: %s", open_exc)
            return

        if overflow or self._pool is None:
            await self._discard(conn, overflow)
            return
        try:
            self._pool.put_nowait(conn)
        except asyncio.QueueFull:
            await self._discard(conn, False)

    async def _discard(self, conn: aiosqlite.Connection, overflow: bool) -> None:
        if overflow:
            self._overflow_in_use = max(0, self._overflow_in_use - 1)
        try:
            await conn.close()
        except Exception as exc:
            logger.debug("Error closing database connection: %s", exc)

    async def close_pool(self) -> None:
        """Close every pooled connection (call on shutdown)."""
        pool, self._pool = self._pool, None
        if pool is None:
            return
        while not pool.empty():
            conn = pool.get_nowait()
            try:
                await conn.close()
            except Exception as exc:
                logger.debug("Error closing database connection: %s", exc)
        logger.info("Database connection pool closed")

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------
    async def init_database(self) -> None:
        """Create anything missing, apply pending migrations and seed default data."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        db = await self._open()
        try:
            await db.executescript(_SCHEMA)
            await db.execute(f"""
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TIMESTAMP DEFAULT ({LOCAL_NOW})
                )
            """)
            await db.commit()

            await self._run_migrations(db)
            await ensure_audit_immutability(db)
            await ensure_signature_immutability(db)
            await ensure_calibration_immutability(db)
            await ensure_measurement_immutability(db)
            await ensure_file_immutability(db)
            await ensure_probe_history_immutability(db)

            for statement in _INDEXES:
                await db.execute(statement)
            await db.commit()

            await self._seed_default_roles(db)
            await self._normalize_user_roles(db)
            await self._seed_module_permissions(db)
            await self._seed_default_alert_settings(db)
            await self._seed_default_admin(db)
            await self._flag_default_admin_password(db)
            await self.purge_expired_sessions(db)
            await db.commit()
            logger.info("Database ready at %s", self.db_path)
        finally:
            await db.close()

    async def _run_migrations(self, db: aiosqlite.Connection) -> None:
        cursor = await db.execute("SELECT version FROM schema_migrations")
        applied = {row[0] for row in await cursor.fetchall()}
        for version, name, migrate in MIGRATIONS:
            if version in applied:
                continue
            try:
                await migrate(db)
                await db.execute(
                    "INSERT INTO schema_migrations (version, name) VALUES (?, ?)", (version, name)
                )
                await db.commit()
                logger.info("Applied database migration %d (%s)", version, name)
            except Exception:
                await db.rollback()
                logger.exception("Database migration %d (%s) failed", version, name)
                raise

    # ------------------------------------------------------------------
    # Default data
    # ------------------------------------------------------------------
    async def _seed_default_roles(self, db: aiosqlite.Connection) -> None:
        """Create the built-in roles if they are missing. Existing roles keep their edits."""
        for name, role in DEFAULT_ROLES.items():
            row = await (await db.execute("SELECT id FROM roles WHERE name = ?", (name,))).fetchone()
            if row:
                role_id = row[0]
                await db.execute(
                    "UPDATE roles SET is_predefined = 1, is_active = 1 WHERE id = ?", (role_id,)
                )
            else:
                cursor = await db.execute(
                    "INSERT INTO roles (name, display_name, description, is_predefined, is_active) "
                    "VALUES (?, ?, ?, 1, 1)",
                    (name, role["display_name"], role["description"]),
                )
                role_id = cursor.lastrowid
                for key in role["permissions"]:
                    await db.execute(
                        "INSERT OR IGNORE INTO role_permissions (role_id, permission_key, is_granted) "
                        "VALUES (?, ?, 1)",
                        (role_id, key),
                    )
                logger.info("Created built-in role '%s'", name)

            if name == "admin":
                for key in ADMIN_LOCKED_PERMISSIONS:
                    await db.execute(
                        "INSERT INTO role_permissions (role_id, permission_key, is_granted) VALUES (?, ?, 1) "
                        "ON CONFLICT(role_id, permission_key) DO UPDATE SET is_granted = 1",
                        (role_id, key),
                    )

    async def _normalize_user_roles(self, db: aiosqlite.Connection) -> None:
        """Make `users.role` a real role name and `users.role_id` always point at it."""
        for old, new in LEGACY_ROLE_NAMES.items():
            await db.execute("UPDATE users SET role = ? WHERE role = ?", (new, old))
            await db.execute(
                "UPDATE OR IGNORE module_permissions SET role = ? WHERE role = ?", (new, old)
            )
            await db.execute("DELETE FROM module_permissions WHERE role = ?", (old,))

        # role_id wins when it points at a real role; otherwise derive it from the name.
        await db.execute("""
            UPDATE users SET role_id = NULL
            WHERE role_id IS NOT NULL AND role_id NOT IN (SELECT id FROM roles)
        """)
        await db.execute("""
            UPDATE users
            SET role_id = (SELECT r.id FROM roles r WHERE r.name = users.role)
            WHERE role_id IS NULL
              AND EXISTS (SELECT 1 FROM roles r WHERE r.name = users.role)
        """)
        await db.execute("""
            UPDATE users
            SET role_id = (SELECT id FROM roles WHERE name = 'viewer')
            WHERE role_id IS NULL
        """)
        await db.execute("""
            UPDATE users
            SET role = (SELECT r.name FROM roles r WHERE r.id = users.role_id)
            WHERE role IS NULL OR role != (SELECT r.name FROM roles r WHERE r.id = users.role_id)
        """)
        await db.execute(
            "UPDATE users SET session_timeout = ? WHERE session_timeout IS NULL OR session_timeout < ?",
            (settings.DEFAULT_SESSION_TIMEOUT_SEC, settings.MIN_SESSION_TIMEOUT_SEC),
        )
        await db.execute(
            "UPDATE users SET session_timeout = ? WHERE session_timeout > ?",
            (settings.MAX_SESSION_TIMEOUT_SEC, settings.MAX_SESSION_TIMEOUT_SEC),
        )

    async def _seed_module_permissions(self, db: aiosqlite.Connection) -> None:
        for role, module, access in DEFAULT_MODULE_PERMISSIONS:
            await db.execute(
                "INSERT OR IGNORE INTO module_permissions (role, module_name, access_level) VALUES (?, ?, ?)",
                (role, module, access),
            )

    async def _seed_default_alert_settings(self, db: aiosqlite.Connection) -> None:
        count = (await (await db.execute("SELECT COUNT(*) FROM alert_settings")).fetchone())[0]
        if count:
            return
        for sensor_type, mode, low, high, severity in (
            ("ph", "Both", 6.0, 8.0, "Warning"),
            ("temperature", "Max Only", 0.0, 30.0, "Warning"),
        ):
            await db.execute(
                "INSERT INTO alert_settings (sensor_type, mode, min_value, max_value, enabled, severity) "
                "VALUES (?, ?, ?, ?, 1, ?)",
                (sensor_type, mode, low, high, severity),
            )

    async def _seed_default_admin(self, db: aiosqlite.Connection) -> None:
        """First run only: create `admin`, who must choose a new password at first login."""
        count = (await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
        if count:
            return
        if settings.FIRST_RUN_SETUP:
            logger.warning("No user accounts yet: create the first administrator on the first-run screen.")
            return
        from ..services.auth_service import AuthService, DEFAULT_ADMIN_PASSWORD

        admin_role = await (await db.execute("SELECT id FROM roles WHERE name = 'admin'")).fetchone()
        await db.execute(
            "INSERT INTO users (username, email, password_hash, role, role_id, full_name, is_active, "
            "session_timeout, must_change_password) VALUES (?, ?, ?, 'admin', ?, ?, 1, ?, 1)",
            (
                "admin",
                "admin@electrolab.com",
                await AuthService.hash_password_async(DEFAULT_ADMIN_PASSWORD),
                admin_role[0],
                "System Administrator",
                settings.DEFAULT_SESSION_TIMEOUT_SEC,
            ),
        )
        await db.execute(f"""
            UPDATE users SET password_changed_at = ({LOCAL_NOW}),
                password_expires_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime', '+365 days')
            WHERE username = 'admin' AND password_changed_at IS NULL
        """)
        await db.execute("""
            INSERT INTO password_history (user_id, password_hash, created_by)
            SELECT id, password_hash, NULL FROM users WHERE username = 'admin'
        """)
        logger.warning(
            "Default administrator 'admin' created with the documented first-run password. "
            "It must be changed at first login."
        )

    async def _flag_default_admin_password(self, db: aiosqlite.Connection) -> None:
        """An `admin` still on the factory password is forced to change it at next login."""
        from ..services.auth_service import AuthService, DEFAULT_ADMIN_PASSWORD

        row = await (await db.execute(
            "SELECT id, password_hash FROM users WHERE username = 'admin' "
            "AND COALESCE(must_change_password, 0) = 0"
        )).fetchone()
        if not row:
            return
        if await AuthService.verify_password_async(DEFAULT_ADMIN_PASSWORD, row[1]):
            await db.execute("UPDATE users SET must_change_password = 1 WHERE id = ?", (row[0],))
            logger.warning("User 'admin' still has the factory password and must change it at next login.")

    async def purge_expired_sessions(self, db: Optional[aiosqlite.Connection] = None) -> None:
        """Delete sessions that ended more than a day ago (ended or expired)."""
        own = db is None
        if own:
            db = await self.get_connection()
        try:
            await db.execute("""
                DELETE FROM sessions
                WHERE expires_at IS NULL
                   OR expires_at < datetime('now', 'localtime', '-1 day')
            """)
            await db.commit()
        finally:
            if own:
                await self.return_connection(db)


# Global database instance
db_instance = Database()


async def get_db():
    """FastAPI dependency: a pooled connection, rolled back and returned afterwards."""
    conn = await db_instance.get_connection()
    try:
        yield conn
    finally:
        await db_instance.return_connection(conn)
