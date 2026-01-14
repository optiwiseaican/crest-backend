"""
Database Migration: Enhanced RBAC Permissions
Adds more granular permissions for better access control
"""

import aiosqlite
import logging
from pathlib import Path
from datetime import datetime

logger = logging.getLogger(__name__)

DATABASE_PATH = Path("data/app_database.db")

# NEW Enhanced permission keys with more granular control
ENHANCED_PERMISSIONS = [
    # Data Access (View)
    'view_live_data',
    'view_historical_data',
    'view_device_status',
    'view_calibration_reports',
    'view_audit_trail',
    'view_sensor_details',
    'view_alert_history',
    
    # Operations (Actions)
    'perform_calibration',
    'add_sample_metadata',
    'export_data',
    'reconnect_sensor',
    'acknowledge_alerts',
    'print_reports',
    'create_manual_logs',
    'delete_logs',
    'edit_sensor_settings',
    'configure_alerts',
    
    # Administration
    'manage_users',
    'assign_roles',
    'configure_device',
    'firmware_update',
    'manage_roles',
    'view_system_logs',
    'backup_restore_data',
    'configure_network',
]

# Updated predefined roles - Only 3 default roles
# Admin has ALL permissions, Lab Manager has operations permissions, Viewer has read-only
ENHANCED_ROLES = {
    'admin': {
        'display_name': 'Admin',
        'description': 'Full access to all system functionalities and configurations',
        'permissions': [
            # All 25 permissions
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
        'display_name': 'Lab Manager',
        'description': 'Manage lab operations, calibration, and data management',
        'permissions': [
            'view_live_data', 'view_historical_data', 'view_device_status',
            'view_calibration_reports', 'view_audit_trail', 'view_sensor_details',
            'view_alert_history', 'perform_calibration', 'add_sample_metadata',
            'export_data', 'reconnect_sensor', 'acknowledge_alerts',
            'print_reports', 'create_manual_logs', 'delete_logs',
            'edit_sensor_settings', 'configure_alerts'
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


async def migrate():
    """Run the migration"""
    logger.info("🔧 Starting Enhanced RBAC migration...")
    
    async with aiosqlite.connect(DATABASE_PATH) as db:
        # 1. Update existing roles or create new ones
        logger.info("Updating roles...")
        for role_name, role_data in ENHANCED_ROLES.items():
            # Check if role exists
            cursor = await db.execute("SELECT id FROM roles WHERE name = ?", (role_name,))
            role_row = await cursor.fetchone()
            
            if role_row:
                # Update existing role
                role_id = role_row[0]
                await db.execute("""
                    UPDATE roles 
                    SET display_name = ?, description = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                """, (role_data['display_name'], role_data['description'], role_id))
                logger.info(f"  ✅ Updated role: {role_data['display_name']}")
            else:
                # Create new role
                cursor = await db.execute("""
                    INSERT INTO roles (name, display_name, description, is_predefined, is_active)
                    VALUES (?, ?, ?, 1, 1)
                """, (role_name, role_data['display_name'], role_data['description']))
                role_id = cursor.lastrowid
                logger.info(f"  ✅ Created role: {role_data['display_name']}")
            
            # Clear existing permissions for this role
            await db.execute("DELETE FROM role_permissions WHERE role_id = ?", (role_id,))
            
            # Insert new permissions
            for permission in role_data['permissions']:
                await db.execute("""
                    INSERT INTO role_permissions (role_id, permission_key, is_granted)
                    VALUES (?, ?, 1)
                """, (role_id, permission))
            
            logger.info(f"    → Assigned {len(role_data['permissions'])} permissions")
        
        # 2. Migrate old 'system_administrator' role to 'admin'
        logger.info("Migrating system_administrator users to admin...")
        cursor = await db.execute("SELECT id FROM roles WHERE name = 'system_administrator'")
        old_sysadmin_row = await cursor.fetchone()
        
        cursor = await db.execute("SELECT id FROM roles WHERE name = 'admin'")
        new_admin_row = await cursor.fetchone()
        
        if old_sysadmin_row and new_admin_row:
            old_sysadmin_id = old_sysadmin_row[0]
            new_admin_id = new_admin_row[0]
            
            # Update users - update role_id to new admin role
            await db.execute("""
                UPDATE users 
                SET role_id = ?
                WHERE role_id = ? OR role = 'admin'
            """, (new_admin_id, old_sysadmin_id))
            
            cursor = await db.execute("SELECT COUNT(*) FROM users WHERE role_id = ?", (new_admin_id,))
            count = (await cursor.fetchone())[0]
            logger.info(f"  ✅ Migrated {count} users to admin role")
            
            # Deactivate old system_administrator role
            await db.execute("""
                UPDATE roles SET is_active = 0 WHERE id = ?
            """, (old_sysadmin_id,))
        
        # 3. Migrate 'lab_tech' to 'lab_manager' if exists
        logger.info("Migrating lab_tech users to lab_manager...")
        cursor = await db.execute("SELECT id FROM roles WHERE name = 'lab_manager'")
        lab_manager_row = await cursor.fetchone()
        
        if lab_manager_row:
            lab_manager_id = lab_manager_row[0]
            
            # Update users with lab_tech role
            await db.execute("""
                UPDATE users 
                SET role_id = ?
                WHERE role = 'lab_tech'
            """, (lab_manager_id,))
            
            cursor = await db.execute("SELECT COUNT(*) FROM users WHERE role_id = ?", (lab_manager_id,))
            count = (await cursor.fetchone())[0]
            if count > 0:
                logger.info(f"  ✅ Migrated {count} lab_tech users to lab_manager")
        
        # 4. Migrate 'operator' users to 'lab_manager' (operator is no longer predefined)
        logger.info("Migrating operator users to lab_manager...")
        cursor = await db.execute("SELECT id FROM roles WHERE name = 'operator'")
        operator_row = await cursor.fetchone()
        
        if operator_row and lab_manager_row:
            operator_id = operator_row[0]
            lab_manager_id = lab_manager_row[0]
            
            # Update users with operator role
            await db.execute("""
                UPDATE users 
                SET role_id = ?
                WHERE role_id = ?
            """, (lab_manager_id, operator_id))
            
            cursor = await db.execute("SELECT COUNT(*) FROM users WHERE role_id = ?", (lab_manager_id,))
            count = (await cursor.fetchone())[0]
            logger.info(f"  ✅ Migrated operator users to lab_manager")
            
            # Deactivate old operator role (can be recreated as custom role if needed)
            await db.execute("""
                UPDATE roles SET is_active = 0, is_predefined = 0 WHERE id = ?
            """, (operator_id,))
        
        await db.commit()
        logger.info("✅ Enhanced RBAC migration completed successfully!")
        
        # Print summary
        cursor = await db.execute("SELECT COUNT(*) FROM roles WHERE is_active = 1")
        roles_count = (await cursor.fetchone())[0]
        
        cursor = await db.execute("SELECT COUNT(*) FROM role_permissions")
        perms_count = (await cursor.fetchone())[0]
        
        logger.info(f"""
        📊 Migration Summary:
        - Active roles: {roles_count}
        - Total permissions assigned: {perms_count}
        - Enhanced permissions available: {len(ENHANCED_PERMISSIONS)}
        """)


if __name__ == "__main__":
    import asyncio
    logging.basicConfig(level=logging.INFO)
    asyncio.run(migrate())
