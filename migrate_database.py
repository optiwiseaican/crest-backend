"""
Database Migration Script - User Management Enhancement
Migrates from old role system (super_admin, admin, operator) to new system (admin, lab_tech, viewer)
"""

import asyncio
import aiosqlite
from pathlib import Path

DATABASE_PATH = Path("data/app_database.db")


async def migrate_database():
    """Run database migration"""
    print("🔄 Starting database migration...")

    async with aiosqlite.connect(DATABASE_PATH) as db:
        # Check if we need to migrate
        cursor = await db.execute("PRAGMA table_info(users)")
        columns = await cursor.fetchall()
        column_names = [col[1] for col in columns]

        # Check if biometric_enrolled column exists
        if 'biometric_enrolled' not in column_names:
            print("📝 Adding biometric columns...")
            await db.execute("""
                             ALTER TABLE users
                                 ADD COLUMN biometric_enrolled BOOLEAN DEFAULT FALSE
                             """)
            await db.execute("""
                             ALTER TABLE users
                                 ADD COLUMN biometric_data TEXT
                             """)
            print("✅ Biometric columns added")

        # Check if session_timeout column exists
        if 'session_timeout' not in column_names:
            print("📝 Adding session_timeout column...")
            await db.execute("""
                             ALTER TABLE users
                                 ADD COLUMN session_timeout INTEGER DEFAULT 3600
                             """)
            print("✅ Session timeout column added")

        # Migrate roles: super_admin → admin, operator → lab_tech
        print("📝 Migrating user roles...")

        # Get current users
        cursor = await db.execute("SELECT id, role FROM users")
        users = await cursor.fetchall()

        migrations = []
        for user_id, role in users:
            new_role = role
            if role == 'super_admin':
                new_role = 'admin'
                migrations.append((user_id, role, new_role))
            elif role == 'operator':
                new_role = 'lab_tech'
                migrations.append((user_id, role, new_role))

        if migrations:
            for user_id, old_role, new_role in migrations:
                await db.execute(
                    "UPDATE users SET role = ? WHERE id = ?",
                    (new_role, user_id)
                )
                print(f"   User {user_id}: {old_role} → {new_role}")
            print(f"✅ Migrated {len(migrations)} user roles")
        else:
            print("ℹ️ No role migrations needed")

        # Create module_permissions table if not exists
        print("📝 Creating module_permissions table...")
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

        # Check if permissions already exist
        cursor = await db.execute("SELECT COUNT(*) FROM module_permissions")
        count = (await cursor.fetchone())[0]

        if count == 0:
            print("📝 Inserting default module permissions...")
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
                                 INSERT INTO module_permissions (role, module_name, access_level)
                                 VALUES (?, ?, ?)
                                 """, (role, module, access))

            print(f"✅ Inserted {len(permissions)} permission entries")
        else:
            print("ℹ️ Module permissions already exist")

        await db.commit()
        print("\n✅ Migration completed successfully!")
        print("\n📊 Summary:")
        print(f"   • Biometric support: Added")
        print(f"   • Session timeout: Added")
        print(f"   • Role system: Updated (admin, lab_tech, viewer)")
        print(f"   • Module permissions: Configured")


if __name__ == "__main__":
    asyncio.run(migrate_database())