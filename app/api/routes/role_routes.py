from fastapi import APIRouter, Depends, HTTPException, status, Header
from pydantic import BaseModel
from typing import List, Optional
import aiosqlite

from ...infrastructure.database import get_db
from ...services.role_service import RoleService
from ...services.auth_service import AuthService

router = APIRouter(prefix="/api/roles", tags=["roles"])


# Dependency to get current authenticated user
async def get_current_user(
    authorization: Optional[str] = Header(None),
    db: aiosqlite.Connection = Depends(get_db)
):
    """Dependency to get current authenticated user"""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated"
        )

    token = authorization.replace("Bearer ", "")
    user = await AuthService.get_current_user(db, token)

    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token"
        )

    return user


# Request/Response Models
class CreateRoleRequest(BaseModel):
    name: str
    display_name: str
    description: Optional[str] = None
    permissions: List[str]


class UpdateRoleRequest(BaseModel):
    display_name: Optional[str] = None
    description: Optional[str] = None


class UpdatePermissionsRequest(BaseModel):
    permissions: List[str]


# Routes
@router.get("")
async def get_all_roles(
    db: aiosqlite.Connection = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """Get all roles (Admin only)"""
    # Check if user has permission to view roles
    if not await RoleService.has_permission(db, current_user["id"], "assign_roles"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to view roles"
        )
    
    roles = await RoleService.get_all_roles(db)
    return {"roles": [role.to_dict() for role in roles]}


@router.get("/{role_id}")
async def get_role(
    role_id: int,
    db: aiosqlite.Connection = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """Get a specific role by ID (Admin only)"""
    if not await RoleService.has_permission(db, current_user["id"], "assign_roles"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to view roles"
        )
    
    role = await RoleService.get_role_by_id(db, role_id)
    if not role:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Role not found"
        )
    
    return role.to_dict()


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_role(
    request: CreateRoleRequest,
    db: aiosqlite.Connection = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """Create a new custom role (Admin only)"""
    if not await RoleService.has_permission(db, current_user["id"], "assign_roles"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to create roles"
        )
    
    # Check if role name already exists
    existing_role = await RoleService.get_role_by_name(db, request.name)
    if existing_role:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Role with this name already exists"
        )
    
    # Validate permissions
    valid_permissions = [p.key for p in RoleService.get_all_permissions()]
    invalid_perms = [p for p in request.permissions if p not in valid_permissions]
    if invalid_perms:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid permissions: {', '.join(invalid_perms)}"
        )
    
    try:
        role = await RoleService.create_role(
            db,
            request.name,
            request.display_name,
            request.description,
            request.permissions
        )
        
        # Log to audit trail
        await db.execute("""
            INSERT INTO audit_logs (user_id, action, entity_type, entity_id, new_value)
            VALUES (?, ?, ?, ?, ?)
        """, (current_user["id"], "create_role", "role", str(role.id), role.display_name))
        await db.commit()
        
        return role.to_dict()
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create role: {str(e)}"
        )


@router.put("/{role_id}")
async def update_role(
    role_id: int,
    request: UpdateRoleRequest,
    db: aiosqlite.Connection = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """Update role details (Admin only)"""
    if not await RoleService.has_permission(db, current_user["id"], "assign_roles"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to update roles"
        )
    
    # Check if role exists
    role = await RoleService.get_role_by_id(db, role_id)
    if not role:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Role not found"
        )
    
    try:
        success = await RoleService.update_role(
            db,
            role_id,
            request.display_name,
            request.description
        )
        
        if success:
            # Log to audit trail
            await db.execute("""
                INSERT INTO audit_logs (user_id, action, entity_type, entity_id, new_value)
                VALUES (?, ?, ?, ?, ?)
            """, (current_user["id"], "update_role", "role", str(role_id), request.display_name or role.display_name))
            await db.commit()
            
            return {"message": "Role updated successfully"}
        else:
            return {"message": "No changes made"}
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update role: {str(e)}"
        )


@router.delete("/{role_id}")
async def delete_role(
    role_id: int,
    db: aiosqlite.Connection = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """Delete a custom role (Admin only, cannot delete predefined roles)"""
    if not await RoleService.has_permission(db, current_user["id"], "assign_roles"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to delete roles"
        )
    
    try:
        success = await RoleService.delete_role(db, role_id)
        
        if success:
            # Log to audit trail
            await db.execute("""
                INSERT INTO audit_logs (user_id, action, entity_type, entity_id)
                VALUES (?, ?, ?, ?)
            """, (current_user["id"], "delete_role", "role", str(role_id)))
            await db.commit()
            
            return {"message": "Role deleted successfully"}
        else:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Role not found"
            )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete role: {str(e)}"
        )


@router.get("/{role_id}/permissions")
async def get_role_permissions(
    role_id: int,
    db: aiosqlite.Connection = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """Get permissions for a specific role"""
    if not await RoleService.has_permission(db, current_user["id"], "assign_roles"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to view role permissions"
        )
    
    permissions = await RoleService.get_role_permissions(db, role_id)
    return {"permissions": permissions}


@router.put("/{role_id}/permissions")
async def update_role_permissions(
    role_id: int,
    request: UpdatePermissionsRequest,
    db: aiosqlite.Connection = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """Update permissions for a role (Admin only)"""
    if not await RoleService.has_permission(db, current_user["id"], "assign_roles"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to update role permissions"
        )
    
    # Validate permissions
    valid_permissions = [p.key for p in RoleService.get_all_permissions()]
    invalid_perms = [p for p in request.permissions if p not in valid_permissions]
    if invalid_perms:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid permissions: {', '.join(invalid_perms)}"
        )
    
    try:
        success = await RoleService.update_role_permissions(db, role_id, request.permissions)
        
        if success:
            # Log to audit trail
            await db.execute("""
                INSERT INTO audit_logs (user_id, action, entity_type, entity_id, new_value)
                VALUES (?, ?, ?, ?, ?)
            """, (current_user["id"], "update_role_permissions", "role", str(role_id), f"{len(request.permissions)} permissions"))
            await db.commit()
            
            return {"message": "Permissions updated successfully"}
        else:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Role not found"
            )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update permissions: {str(e)}"
        )


@router.get("/permissions/available")
async def get_available_permissions(
    current_user: dict = Depends(get_current_user)
):
    """Get all available permissions"""
    permissions = RoleService.get_all_permissions()
    return {"permissions": [p.to_dict() for p in permissions]}
