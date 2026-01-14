"""
Database Migration: Dynamic RBAC System
Adds roles and role_permissions tables for dynamic role management
"""

import aiosqlite
import logging
from pathlib import Path
from datetime import datetime

logger = logging.getLogger(__name__)

DATABASE_PATH = Path("data/app_database.db")

# Permission keys
PERMISSION_KEYS = [
    'view_live_data',
    'view_historical_data',
    'view_device_status',
    'view_calibration_reports',
    'view_audit_trail',
    'perform_calibration',
    'add_sample_metadata',
    'export_data',
    'reconnect_sensor',
    'acknowledge_alerts',
    'manage_users',
    'assign_roles',
    'configure_device',
    'print_reports',
    'firmware_update',
]

# Predefined roles with their permissions
PREDEFINED_ROLES = {
    'admin': {
        'display_name': 'Administrator',
        'description': 'Full access to all system functionalities and configurations',
        'permissions': [
            'view_live_data', 'view_historical_data', 'view_device_status',
            'view_calibration_reports', 'view_audit_trail', 'perform_calibration',
            'add_sample_metadata', 'export_data', 'reconnect_sensor',
            'acknowledge_alerts', 'manage_users', 'assign_roles',
            'configure_device', 'print_reports', 'firmware_update'
        ]
    },
    'operator': {
        'display_name': 'Lab User',
        'description': 'Perform day-to-day operations and data entry',
        'permissions': [
            'view_live_data', 'view_historical_data', 'view_device_status',
            'view_calibration_reports', 'view_audit_trail', 'perform_calibration',
            'add_sample_metadata', 'export_data', 'reconnect_sensor',
            'acknowledge_alerts', 'print_reports'
        ]
    },
    'viewer': {
        'display_name': 'Viewer',
        'description': 'View and export reports, limited data access',
        'permissions': [
            'view_live_data', 'view_historical_data', 'view_device_status',
            'view_calibration_reports', 'view_audit_trail'
        ]
    }
}


async def migrate():
    """Run the migration"""
    logger.info("🔧 Starting RBAC migration...")
    
    async with aiosqlite.connect(DATABASE_PATH) as db:
        # 1. Create roles table
        logger.info("Creating roles table...")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS roles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                description TEXT,
                is_predefined BOOLEAN DEFAULT 0,
                is_active BOOLEAN DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        # 2. Create role_permissions table
        logger.info("Creating role_permissions table...")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS role_permissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role_id INTEGER NOT NULL,
                permission_key TEXT NOT NULL,
                is_granted BOOLEAN DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (role_id) REFERENCES roles(id) ON DELETE CASCADE,
                UNIQUE(role_id, permission_key)
            )
        """)
        
        # 3. Add role_id column to users table
        logger.info("Adding role_id column to users table...")
        try:
            await db.execute("ALTER TABLE users ADD COLUMN role_id INTEGER")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_users_role_id ON users(role_id)")
        except aiosqlite.OperationalError as e:
            if "duplicate column name" in str(e).lower():
                logger.info("role_id column already exists, skipping...")
            else:
                raise
        
        # 4. Seed predefined roles
        logger.info("Seeding predefined roles...")
        for role_name, role_data in PREDEFINED_ROLES.items():
            # Insert role
            cursor = await db.execute("""
                INSERT OR IGNORE INTO roles (name, display_name, description, is_predefined, is_active)
                VALUES (?, ?, ?, 1, 1)
            """, (role_name, role_data['display_name'], role_data['description']))
            
            # Get role ID
            cursor = await db.execute("SELECT id FROM roles WHERE name = ?", (role_name,))
            role_row = await cursor.fetchone()
            if role_row:
                role_id = role_row[0]
                
                # Insert permissions for this role
                for permission in role_data['permissions']:
                    await db.execute("""
                        INSERT OR IGNORE INTO role_permissions (role_id, permission_key, is_granted)
                        VALUES (?, ?, 1)
                    """, (role_id, permission))
                
                logger.info(f"  ✅ Created role: {role_data['display_name']} with {len(role_data['permissions'])} permissions")
        
        # 5. Migrate existing users to use role_id
        logger.info("Migrating existing users to role_id...")
        for role_name in PREDEFINED_ROLES.keys():
            cursor = await db.execute("SELECT id FROM roles WHERE name = ?", (role_name,))
            role_row = await cursor.fetchone()
            if role_row:
                role_id = role_row[0]
                
                # Update users with this role
                await db.execute("""
                    UPDATE users 
                    SET role_id = ? 
                    WHERE role = ? AND role_id IS NULL
                """, (role_id, role_name))
                
                cursor = await db.execute("SELECT COUNT(*) FROM users WHERE role_id = ?", (role_id,))
                count = (await cursor.fetchone())[0]
                if count > 0:
                    logger.info(f"  ✅ Migrated {count} users to {role_name} role")
        
        # 6. Create indexes
        logger.info("Creating indexes...")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_roles_name ON roles(name)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_role_permissions_role_id ON role_permissions(role_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_role_permissions_permission_key ON role_permissions(permission_key)")
        
        await db.commit()
        logger.info("✅ RBAC migration completed successfully!")
        
        # Print summary
        cursor = await db.execute("SELECT COUNT(*) FROM roles")
        roles_count = (await cursor.fetchone())[0]
        
        cursor = await db.execute("SELECT COUNT(*) FROM role_permissions")
        perms_count = (await cursor.fetchone())[0]
        
        cursor = await db.execute("SELECT COUNT(*) FROM users WHERE role_id IS NOT NULL")
        users_migrated = (await cursor.fetchone())[0]
        
        logger.info(f"""
        📊 Migration Summary:
        - Roles created: {roles_count}
        - Permissions assigned: {perms_count}
        - Users migrated: {users_migrated}
        """)


if __name__ == "__main__":
    import asyncio
    logging.basicConfig(level=logging.INFO)
    asyncio.run(migrate())
