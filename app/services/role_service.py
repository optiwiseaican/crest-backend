import aiosqlite
from typing import List, Optional, Dict
from datetime import datetime
import logging

from ..models.role import Role, RolePermission, Permission, AVAILABLE_PERMISSIONS

logger = logging.getLogger(__name__)


class RoleService:
    """Service for managing roles and permissions"""
    
    @staticmethod
    async def get_all_roles(db: aiosqlite.Connection, include_inactive: bool = False) -> List[Role]:
        """Get all roles with their permissions"""
        query = "SELECT * FROM roles"
        if not include_inactive:
            query += " WHERE is_active = 1"
        query += " ORDER BY is_predefined DESC, name ASC"
        
        cursor = await db.execute(query)
        rows = await cursor.fetchall()
        
        roles = []
        for row in rows:
            role = Role(
                id=row['id'],
                name=row['name'],
                display_name=row['display_name'],
                description=row['description'],
                is_predefined=bool(row['is_predefined']),
                is_active=bool(row['is_active']),
                created_at=row['created_at'],
                updated_at=row['updated_at'],
                permissions=[]
            )
            
            # Load permissions for this role
            role.permissions = await RoleService.get_role_permissions(db, role.id)
            roles.append(role)
        
        return roles
    
    @staticmethod
    async def get_role_by_id(db: aiosqlite.Connection, role_id: int) -> Optional[Role]:
        """Get a specific role by ID"""
        cursor = await db.execute("SELECT * FROM roles WHERE id = ?", (role_id,))
        row = await cursor.fetchone()
        
        if not row:
            return None
        
        role = Role(
            id=row['id'],
            name=row['name'],
            display_name=row['display_name'],
            description=row['description'],
            is_predefined=bool(row['is_predefined']),
            is_active=bool(row['is_active']),
            created_at=row['created_at'],
            updated_at=row['updated_at'],
            permissions=[]
        )
        
        # Load permissions
        role.permissions = await RoleService.get_role_permissions(db, role.id)
        return role
    
    @staticmethod
    async def get_role_by_name(db: aiosqlite.Connection, name: str) -> Optional[Role]:
        """Get a specific role by name"""
        cursor = await db.execute("SELECT * FROM roles WHERE name = ?", (name,))
        row = await cursor.fetchone()
        
        if not row:
            return None
        
        role = Role(
            id=row['id'],
            name=row['name'],
            display_name=row['display_name'],
            description=row['description'],
            is_predefined=bool(row['is_predefined']),
            is_active=bool(row['is_active']),
            created_at=row['created_at'],
            updated_at=row['updated_at'],
            permissions=[]
        )
        
        # Load permissions
        role.permissions = await RoleService.get_role_permissions(db, role.id)
        return role
    
    @staticmethod
    async def create_role(
        db: aiosqlite.Connection,
        name: str,
        display_name: str,
        description: Optional[str],
        permissions: List[str]
    ) -> Role:
        """Create a new custom role"""
        # Insert role
        cursor = await db.execute("""
            INSERT INTO roles (name, display_name, description, is_predefined, is_active)
            VALUES (?, ?, ?, 0, 1)
        """, (name, display_name, description))
        
        role_id = cursor.lastrowid
        
        # Insert permissions
        for permission_key in permissions:
            await db.execute("""
                INSERT INTO role_permissions (role_id, permission_key, is_granted)
                VALUES (?, ?, 1)
            """, (role_id, permission_key))
        
        await db.commit()
        
        logger.info(f"Created role: {display_name} (ID: {role_id}) with {len(permissions)} permissions")
        
        # Return the created role
        return await RoleService.get_role_by_id(db, role_id)
    
    @staticmethod
    async def update_role(
        db: aiosqlite.Connection,
        role_id: int,
        display_name: Optional[str] = None,
        description: Optional[str] = None
    ) -> bool:
        """Update role details (not permissions)"""
        updates = []
        params = []
        
        if display_name is not None:
            updates.append("display_name = ?")
            params.append(display_name)
        
        if description is not None:
            updates.append("description = ?")
            params.append(description)
        
        if not updates:
            return False
        
        updates.append("updated_at = CURRENT_TIMESTAMP")
        params.append(role_id)
        
        query = f"UPDATE roles SET {', '.join(updates)} WHERE id = ?"
        await db.execute(query, params)
        await db.commit()
        
        logger.info(f"Updated role ID: {role_id}")
        return True
    
    @staticmethod
    async def update_role_permissions(
        db: aiosqlite.Connection,
        role_id: int,
        permissions: List[str]
    ) -> bool:
        """Update permissions for a role"""
        # Delete existing permissions
        await db.execute("DELETE FROM role_permissions WHERE role_id = ?", (role_id,))
        
        # Insert new permissions
        for permission_key in permissions:
            await db.execute("""
                INSERT INTO role_permissions (role_id, permission_key, is_granted)
                VALUES (?, ?, 1)
            """, (role_id, permission_key))
        
        # Update role's updated_at timestamp
        await db.execute("""
            UPDATE roles SET updated_at = CURRENT_TIMESTAMP WHERE id = ?
        """, (role_id,))
        
        await db.commit()
        
        logger.info(f"Updated permissions for role ID: {role_id} - {len(permissions)} permissions")
        return True
    
    @staticmethod
    async def delete_role(db: aiosqlite.Connection, role_id: int) -> bool:
        """Delete a custom role (cannot delete predefined roles)"""
        # Check if role is predefined
        cursor = await db.execute("""
            SELECT is_predefined FROM roles WHERE id = ?
        """, (role_id,))
        row = await cursor.fetchone()
        
        if not row:
            return False
        
        if row['is_predefined']:
            raise ValueError("Cannot delete predefined roles")
        
        # Check if any users are assigned to this role
        cursor = await db.execute("""
            SELECT COUNT(*) as count FROM users WHERE role_id = ?
        """, (role_id,))
        count = (await cursor.fetchone())['count']
        
        if count > 0:
            raise ValueError(f"Cannot delete role: {count} users are assigned to this role")
        
        # Delete role (permissions will be cascade deleted)
        await db.execute("DELETE FROM roles WHERE id = ?", (role_id,))
        await db.commit()
        
        logger.info(f"Deleted role ID: {role_id}")
        return True
    
    @staticmethod
    async def get_role_permissions(db: aiosqlite.Connection, role_id: int) -> List[str]:
        """Get list of permission keys for a role"""
        cursor = await db.execute("""
            SELECT permission_key 
            FROM role_permissions 
            WHERE role_id = ? AND is_granted = 1
        """, (role_id,))
        rows = await cursor.fetchall()
        
        return [row['permission_key'] for row in rows]
    
    @staticmethod
    async def get_user_permissions(db: aiosqlite.Connection, user_id: int) -> List[str]:
        """Get all permissions for a user based on their role"""
        cursor = await db.execute("""
            SELECT rp.permission_key
            FROM users u
            JOIN roles r ON u.role_id = r.id
            JOIN role_permissions rp ON r.id = rp.role_id
            WHERE u.id = ? AND rp.is_granted = 1 AND r.is_active = 1
        """, (user_id,))
        rows = await cursor.fetchall()
        
        return [row['permission_key'] for row in rows]
    
    @staticmethod
    def get_all_permissions() -> List[Permission]:
        """Get all available permissions"""
        return AVAILABLE_PERMISSIONS
    
    @staticmethod
    async def has_permission(db: aiosqlite.Connection, user_id: int, permission_key: str) -> bool:
        """Check if a user has a specific permission"""
        permissions = await RoleService.get_user_permissions(db, user_id)
        return permission_key in permissions
