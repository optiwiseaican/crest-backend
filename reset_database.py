#!/usr/bin/env python3
"""
Database Reset Script for Raspberry Pi
This script will backup the old database and create a fresh one with the new role system.
"""

import os
import shutil
from pathlib import Path
from datetime import datetime

def reset_database():
    """Reset the database by backing up the old one and creating a fresh database"""
    
    db_path = Path("data/app_database.db")
    
    if not db_path.exists():
        print("❌ Database file not found at data/app_database.db")
        print("ℹ️  Database will be created automatically when the server starts")
        return
    
    # Create backup
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = Path(f"data/app_database_backup_{timestamp}.db")
    
    print(f"📦 Creating backup: {backup_path}")
    shutil.copy2(db_path, backup_path)
    print(f"✅ Backup created successfully")
    
    # Delete old database
    print(f"🗑️  Deleting old database: {db_path}")
    os.remove(db_path)
    print(f"✅ Old database deleted")
    
    print("\n" + "="*60)
    print("✅ Database reset complete!")
    print("="*60)
    print("\nNext steps:")
    print("1. Restart the backend server (it will create a fresh database)")
    print("2. Login with: username='admin', password='admin123'")
    print("3. The new database will have 3 roles:")
    print("   - Admin (25 permissions)")
    print("   - Lab Manager (17 permissions)")
    print("   - Viewer (7 permissions)")
    print("\n⚠️  Your old database is backed up at:")
    print(f"   {backup_path}")
    print("="*60)

if __name__ == "__main__":
    print("\n" + "="*60)
    print("🔧 CREST Database Reset Tool")
    print("="*60)
    print("\nThis will:")
    print("  1. Backup your current database")
    print("  2. Delete the old database")
    print("  3. Allow the server to create a fresh database with new role system")
    print("\n⚠️  WARNING: You will lose all current users, logs, and calibration data!")
    print("   (A backup will be created)")
    print("="*60)
    
    response = input("\nDo you want to continue? (yes/no): ").strip().lower()
    
    if response in ['yes', 'y']:
        reset_database()
    else:
        print("\n❌ Operation cancelled")
