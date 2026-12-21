import logging
import re
from typing import List, Optional

import aiosqlite

from ..infrastructure.database import ADMIN_LOCKED_PERMISSIONS, LOCAL_NOW
from ..models.role import AVAILABLE_PERMISSIONS, Permission, Role

logger = logging.getLogger(__name__)

ROLE_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,49}$")


class RoleError(Exception):
    """A role operation that is not allowed. `status_code` is the HTTP status to return."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _to_role(row: aiosqlite.Row, permissions: List[str]) -> Role:
    return Role(
        id=row["id"],
        name=row["name"],
        display_name=row["display_name"],
        description=row["description"],
        is_predefined=bool(row["is_predefined"]),
        is_active=bool(row["is_active"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        permissions=permissions,
    )


class RoleService:
    """Roles and the permission keys granted to them."""

    @staticmethod
    async def get_all_roles(db: aiosqlite.Connection, include_inactive: bool = False) -> List[Role]:
        query = "SELECT * FROM roles"
        if not include_inactive:
            query += " WHERE is_active = 1"
        query += " ORDER BY is_predefined DESC, name ASC"
        rows = await (await db.execute(query)).fetchall()

        # One query for every role's permissions instead of one per role.
        granted: dict = {}
        cursor = await db.execute(
            "SELECT role_id, permission_key FROM role_permissions WHERE is_granted = 1")
        for perm in await cursor.fetchall():
            granted.setdefault(perm["role_id"], []).append(perm["permission_key"])

        return [_to_role(row, granted.get(row["id"], [])) for row in rows]

    @staticmethod
    async def _get_role(db: aiosqlite.Connection, where: str, value) -> Optional[Role]:
        row = await (await db.execute(f"SELECT * FROM roles WHERE {where} = ?", (value,))).fetchone()
        if not row:
            return None
        return _to_role(row, await RoleService.get_role_permissions(db, row["id"]))

    @staticmethod
    async def get_role_by_id(db: aiosqlite.Connection, role_id: int) -> Optional[Role]:
        return await RoleService._get_role(db, "id", role_id)

    @staticmethod
    async def get_role_by_name(db: aiosqlite.Connection, name: str) -> Optional[Role]:
        return await RoleService._get_role(db, "name", name)

    @staticmethod
    def validate_permission_keys(permissions: List[str]) -> List[str]:
        """De-duplicated keys; raises RoleError for unknown ones."""
        valid = {p.key for p in AVAILABLE_PERMISSIONS}
        unknown = sorted({p for p in permissions if p not in valid})
        if unknown:
            raise RoleError(f"Invalid permissions: {', '.join(unknown)}")
        return list(dict.fromkeys(permissions))

    @staticmethod
    async def create_role(
        db: aiosqlite.Connection,
        name: str,
        display_name: str,
        description: Optional[str],
        permissions: List[str],
    ) -> Role:
        """Create a custom role. The caller commits."""
        name = (name or "").strip().lower()
        display_name = (display_name or "").strip()
        if not ROLE_NAME_PATTERN.match(name):
            raise RoleError("Role name must be 2-50 characters: lowercase letters, digits and "
                            "underscores, starting with a letter")
        if not display_name or len(display_name) > 100:
            raise RoleError("Display name is required (maximum 100 characters)")
        permissions = RoleService.validate_permission_keys(permissions)

        try:
            cursor = await db.execute(
                "INSERT INTO roles (name, display_name, description, is_predefined, is_active) "
                "VALUES (?, ?, ?, 0, 1)",
                (name, display_name, description),
            )
        except aiosqlite.IntegrityError:
            raise RoleError("Role with this name already exists", 409)
        role_id = cursor.lastrowid
        await db.executemany(
            "INSERT INTO role_permissions (role_id, permission_key, is_granted) VALUES (?, ?, 1)",
            [(role_id, key) for key in permissions],
        )
        logger.info("Created role %s (id %s) with %d permissions", name, role_id, len(permissions))
        return await RoleService.get_role_by_id(db, role_id)

    @staticmethod
    async def update_role(
        db: aiosqlite.Connection,
        role_id: int,
        display_name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> bool:
        """Update a role's display name / description. False if nothing was sent. The caller commits."""
        updates, params = [], []
        if display_name is not None:
            display_name = display_name.strip()
            if not display_name or len(display_name) > 100:
                raise RoleError("Display name is required (maximum 100 characters)")
            updates.append("display_name = ?")
            params.append(display_name)
        if description is not None:
            updates.append("description = ?")
            params.append(description)
        if not updates:
            return False

        updates.append(f"updated_at = {LOCAL_NOW}")
        params.append(role_id)
        cursor = await db.execute(f"UPDATE roles SET {', '.join(updates)} WHERE id = ?", params)
        if cursor.rowcount == 0:
            raise RoleError("Role not found", 404)
        return True

    @staticmethod
    async def update_role_permissions(
        db: aiosqlite.Connection,
        role_id: int,
        permissions: List[str],
    ) -> bool:
        """Replace a role's permissions. The caller commits."""
        row = await (await db.execute("SELECT name FROM roles WHERE id = ?", (role_id,))).fetchone()
        if not row:
            raise RoleError("Role not found", 404)
        permissions = RoleService.validate_permission_keys(permissions)

        if row["name"] == "admin":
            missing = [key for key in ADMIN_LOCKED_PERMISSIONS if key not in permissions]
            if missing:
                raise RoleError(
                    "The Admin role must keep these permissions: " + ", ".join(ADMIN_LOCKED_PERMISSIONS))

        await db.execute("DELETE FROM role_permissions WHERE role_id = ?", (role_id,))
        await db.executemany(
            "INSERT INTO role_permissions (role_id, permission_key, is_granted) VALUES (?, ?, 1)",
            [(role_id, key) for key in permissions],
        )
        await db.execute(f"UPDATE roles SET updated_at = {LOCAL_NOW} WHERE id = ?", (role_id,))

        # Never leave the instrument without anyone who can manage users.
        admins = (await (await db.execute("""
            SELECT COUNT(*) FROM users u
            JOIN roles r ON r.id = u.role_id AND r.is_active = 1
            JOIN role_permissions rp ON rp.role_id = r.id
            WHERE u.is_active = 1 AND rp.permission_key = 'manage_users' AND rp.is_granted = 1
        """)).fetchone())[0]
        if admins == 0:
            raise RoleError("This change would leave no active user able to manage users", 409)

        logger.info("Updated permissions for role id %s (%d permissions)", role_id, len(permissions))
        return True

    @staticmethod
    async def delete_role(db: aiosqlite.Connection, role_id: int) -> bool:
        """Delete a custom role nobody is assigned to. The caller commits."""
        row = await (await db.execute(
            "SELECT is_predefined FROM roles WHERE id = ?", (role_id,))).fetchone()
        if not row:
            raise RoleError("Role not found", 404)
        if row["is_predefined"]:
            raise RoleError("Built-in roles cannot be deleted")

        count = (await (await db.execute(
            "SELECT COUNT(*) FROM users WHERE role_id = ?", (role_id,))).fetchone())[0]
        if count:
            raise RoleError(f"Cannot delete role: {count} user(s) are assigned to it", 409)

        await db.execute("DELETE FROM role_permissions WHERE role_id = ?", (role_id,))
        await db.execute("DELETE FROM roles WHERE id = ?", (role_id,))
        logger.info("Deleted role id %s", role_id)
        return True

    @staticmethod
    async def get_role_permissions(db: aiosqlite.Connection, role_id: int) -> List[str]:
        cursor = await db.execute(
            "SELECT permission_key FROM role_permissions WHERE role_id = ? AND is_granted = 1",
            (role_id,))
        return [row["permission_key"] for row in await cursor.fetchall()]

    @staticmethod
    def get_all_permissions() -> List[Permission]:
        return AVAILABLE_PERMISSIONS
