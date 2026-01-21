"""
Database Migration: Multi-Sensor Alert System Enhancement
Adds per-sensor alert configuration and advanced alert features
"""

import aiosqlite
import logging
from pathlib import Path
from datetime import datetime

logger = logging.getLogger(__name__)

# Use absolute path or relative to backend directory
DATABASE_PATH = Path(__file__).parent.parent.parent.parent / "data" / "app_database.db"


async def migrate():
    """Run the migration"""
    logger.info("🔧 Starting Multi-Sensor Alert System migration...")
    
    async with aiosqlite.connect(DATABASE_PATH) as db:
        # Set row_factory to access columns by name
        db.row_factory = aiosqlite.Row
        
        # 1. Add new columns to alert_settings table
        logger.info("Enhancing alert_settings table...")
        
        # Add sensor_id column (nullable for backward compatibility)
        try:
            await db.execute("ALTER TABLE alert_settings ADD COLUMN sensor_id TEXT")
            logger.info("  ✅ Added sensor_id column")
        except aiosqlite.OperationalError:
            logger.info("  ℹ️  sensor_id column already exists")
        
        # Add escalation columns
        try:
            await db.execute("ALTER TABLE alert_settings ADD COLUMN escalation_enabled BOOLEAN DEFAULT FALSE")
            logger.info("  ✅ Added escalation_enabled column")
        except aiosqlite.OperationalError:
            logger.info("  ℹ️  escalation_enabled column already exists")
        
        try:
            await db.execute("ALTER TABLE alert_settings ADD COLUMN escalation_time_minutes INTEGER DEFAULT 30")
            logger.info("  ✅ Added escalation_time_minutes column")
        except aiosqlite.OperationalError:
            logger.info("  ℹ️  escalation_time_minutes column already exists")
        
        try:
            await db.execute("ALTER TABLE alert_settings ADD COLUMN escalation_severity TEXT DEFAULT 'Critical'")
            logger.info("  ✅ Added escalation_severity column")
        except aiosqlite.OperationalError:
            logger.info("  ℹ️  escalation_severity column already exists")
        
        # Add rate limiting column
        try:
            await db.execute("ALTER TABLE alert_settings ADD COLUMN rate_limit_minutes INTEGER DEFAULT 5")
            logger.info("  ✅ Added rate_limit_minutes column")
        except aiosqlite.OperationalError:
            logger.info("  ℹ️  rate_limit_minutes column already exists")
        
        # Add auto-acknowledgment column
        try:
            await db.execute("ALTER TABLE alert_settings ADD COLUMN auto_acknowledge_minutes INTEGER DEFAULT 0")
            logger.info("  ✅ Added auto_acknowledge_minutes column (0 = disabled)")
        except aiosqlite.OperationalError:
            logger.info("  ℹ️  auto_acknowledge_minutes column already exists")
        
        # 2. Recreate alert_settings table without UNIQUE constraint on sensor_type
        # This allows multiple settings per sensor_type (one for each sensor_id)
        logger.info("Recreating alert_settings table to support per-sensor configuration...")
        
        # Get existing data
        cursor = await db.execute("SELECT * FROM alert_settings")
        existing_settings = await cursor.fetchall()
        
        if existing_settings:
            logger.info(f"  Backing up {len(existing_settings)} existing settings...")
        
        # Drop old table
        await db.execute("DROP TABLE IF EXISTS alert_settings")
        
        # Create new table with updated schema (no UNIQUE on sensor_type alone)
        await db.execute("""
            CREATE TABLE alert_settings (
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
                created_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                updated_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                created_by INTEGER REFERENCES users(id),
                updated_by INTEGER REFERENCES users(id),
                UNIQUE(sensor_type, sensor_id)
            )
        """)
        logger.info("  ✅ Created new alert_settings table with per-sensor support")
        
        # Restore existing settings (they will have NULL sensor_id initially)
        for setting in existing_settings:
            await db.execute("""
                INSERT INTO alert_settings (
                    sensor_type, mode, min_value, max_value, enabled, severity,
                    escalation_enabled, escalation_time_minutes, escalation_severity,
                    rate_limit_minutes, auto_acknowledge_minutes, created_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                setting['sensor_type'],
                setting['mode'],
                setting['min_value'],
                setting['max_value'],
                setting['enabled'],
                setting['severity'],
                False,  # escalation_enabled (new column)
                30,     # escalation_time_minutes (new column)
                'Critical',  # escalation_severity (new column)
                5,      # rate_limit_minutes (new column)
                0,      # auto_acknowledge_minutes (new column)
                setting['created_by'] if 'created_by' in setting.keys() else None
            ))
        
        if existing_settings:
            logger.info(f"  ✅ Restored {len(existing_settings)} settings")
        
        # 3. Create alert_escalation_history table
        logger.info("Creating alert_escalation_history table...")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS alert_escalation_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                alert_id INTEGER NOT NULL REFERENCES alerts(id) ON DELETE CASCADE,
                from_severity TEXT NOT NULL,
                to_severity TEXT NOT NULL,
                escalated_at TIMESTAMP DEFAULT (STRFTIME('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
                reason TEXT
            )
        """)
        logger.info("  ✅ Created alert_escalation_history table")
        
        # Create index for escalation history
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_escalation_alert_id 
            ON alert_escalation_history(alert_id)
        """)
        
        # 4. Migrate existing alert settings to support all 4 pH sensors
        logger.info("Migrating existing alert settings to support 4 pH sensors...")
        
        # Get existing pH settings (if any)
        cursor = await db.execute("""
            SELECT * FROM alert_settings 
            WHERE sensor_type = 'ph' AND (sensor_id IS NULL OR sensor_id = '')
            LIMIT 1
        """)
        existing_ph_settings = await cursor.fetchone()
        
        if existing_ph_settings:
            # Access row data properly
            logger.info(f"  Found existing pH settings")
            
            # Extract values from row
            mode = existing_ph_settings['mode']
            min_value = existing_ph_settings['min_value']
            max_value = existing_ph_settings['max_value']
            enabled = existing_ph_settings['enabled']
            severity = existing_ph_settings['severity']
            created_by = existing_ph_settings['created_by'] if 'created_by' in existing_ph_settings.keys() else None
            
            # Create settings for each of the 4 pH sensors
            sensor_ids = ['PH-1', 'PH-2', 'PH-3', 'PH-4']
            
            for sensor_id in sensor_ids:
                # Check if settings already exist for this sensor
                cursor = await db.execute("""
                    SELECT id FROM alert_settings 
                    WHERE sensor_type = 'ph' AND sensor_id = ?
                """, (sensor_id,))
                existing = await cursor.fetchone()
                
                if not existing:
                    # Create new settings for this sensor
                    await db.execute("""
                        INSERT INTO alert_settings (
                            sensor_type, sensor_id, mode, min_value, max_value, 
                            enabled, severity, escalation_enabled, 
                            escalation_time_minutes, escalation_severity, 
                            rate_limit_minutes, auto_acknowledge_minutes,
                            created_by
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        'ph',
                        sensor_id,
                        mode,
                        min_value,
                        max_value,
                        enabled,
                        severity,
                        False,  # escalation_enabled
                        30,     # escalation_time_minutes
                        'Critical',  # escalation_severity
                        5,      # rate_limit_minutes
                        0,      # auto_acknowledge_minutes (0 = disabled)
                        created_by
                    ))
                    logger.info(f"    ✅ Created settings for {sensor_id}")
                else:
                    logger.info(f"    ℹ️  Settings already exist for {sensor_id}")
        else:
            # No existing settings, create default settings for all 4 sensors
            logger.info("  No existing pH settings found, creating defaults for 4 sensors...")
            sensor_ids = ['PH-1', 'PH-2', 'PH-3', 'PH-4']
            
            for sensor_id in sensor_ids:
                await db.execute("""
                    INSERT INTO alert_settings (
                        sensor_type, sensor_id, mode, min_value, max_value, 
                        enabled, severity, escalation_enabled, 
                        escalation_time_minutes, escalation_severity, 
                        rate_limit_minutes, auto_acknowledge_minutes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    'ph',
                    sensor_id,
                    'Both',
                    6.0,
                    8.0,
                    True,
                    'Warning',
                    False,
                    30,
                    'Critical',
                    5,
                    0
                ))
                logger.info(f"    ✅ Created default settings for {sensor_id}")
        
        # 5. Update temperature settings to include new columns
        logger.info("Updating temperature alert settings...")
        cursor = await db.execute("""
            SELECT id FROM alert_settings 
            WHERE sensor_type = 'temperature'
        """)
        temp_settings = await cursor.fetchone()
        
        if temp_settings:
            await db.execute("""
                UPDATE alert_settings
                SET escalation_enabled = ?,
                    escalation_time_minutes = ?,
                    escalation_severity = ?,
                    rate_limit_minutes = ?,
                    auto_acknowledge_minutes = ?
                WHERE sensor_type = 'temperature'
            """, (False, 30, 'Critical', 5, 0))
            logger.info("  ✅ Updated temperature settings with new columns")
        
        await db.commit()
        logger.info("✅ Multi-Sensor Alert System migration completed successfully!")
        
        # Print summary
        cursor = await db.execute("""
            SELECT COUNT(*) FROM alert_settings WHERE sensor_type = 'ph'
        """)
        ph_settings_count = (await cursor.fetchone())[0]
        
        cursor = await db.execute("""
            SELECT COUNT(*) FROM alert_settings WHERE sensor_type = 'temperature'
        """)
        temp_settings_count = (await cursor.fetchone())[0]
        
        logger.info(f"""
        📊 Migration Summary:
        - pH sensor alert settings: {ph_settings_count}
        - Temperature sensor alert settings: {temp_settings_count}
        - Escalation tracking enabled
        - Rate limiting configured (5 min default)
        - Auto-acknowledgment available (disabled by default)
        """)


if __name__ == "__main__":
    import asyncio
    logging.basicConfig(level=logging.INFO)
    asyncio.run(migrate())
