import logging
from typing import List, Optional

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from ...deps import (
    client_info, get_current_user, require_change_reason, require_permission, require_recent_reauth,
)
from ...infrastructure.database import get_db
from ...services.audit_service import AuditService
from ...services.role_service import RoleError, RoleService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/roles", tags=["roles"])

# Either permission lets a user manage roles.
manage_roles = require_permission("assign_roles", "manage_roles")


class CreateRoleRequest(BaseModel):
    name: str = Field(min_length=1, max_length=50)
    display_name: str = Field(min_length=1, max_length=100)
    description: Optional[str] = Field(default=None, max_length=500)
    permissions: List[str]


class UpdateRoleRequest(BaseModel):
    display_name: Optional[str] = Field(default=None, max_length=100)
    description: Optional[str] = Field(default=None, max_length=500)


class UpdatePermissionsRequest(BaseModel):
    permissions: List[str]


def _http_error(error: RoleError) -> HTTPException:
    return HTTPException(status_code=error.status_code, detail=str(error))


async def _role_or_404(db: aiosqlite.Connection, role_id: int):
    role = await RoleService.get_role_by_id(db, role_id)
    if not role:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Role not found")
    return role


# NOTE: declared before "/{role_id}" so it can never be captured by that route.
@router.get("/permissions/available")
async def get_available_permissions(current_user: dict = Depends(get_current_user)):
    """Every permission key that can be granted to a role."""
    return {"permissions": [p.to_dict() for p in RoleService.get_all_permissions()]}


@router.get("")
async def get_all_roles(
    db: aiosqlite.Connection = Depends(get_db),
    current_user: dict = Depends(manage_roles),
):
    roles = await RoleService.get_all_roles(db)
    return {"roles": [role.to_dict() for role in roles]}


@router.get("/{role_id}")
async def get_role(
    role_id: int,
    db: aiosqlite.Connection = Depends(get_db),
    current_user: dict = Depends(manage_roles),
):
    return (await _role_or_404(db, role_id)).to_dict()


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_role(
    payload: CreateRoleRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    current_user: dict = Depends(manage_roles),
):
    """Create a custom role."""
    try:
        role = await RoleService.create_role(
            db, payload.name, payload.display_name, payload.description, payload.permissions)
    except RoleError as error:
        await db.rollback()
        raise _http_error(error)

    await AuditService.log_action(
        db=db, user_id=current_user["id"], action="create_role", entity_type="role",
        entity_id=str(role.id),
        new_value=f"{role.display_name} ({len(role.permissions or [])} permissions)",
        **client_info(request))
    return role.to_dict()


@router.put("/{role_id}", dependencies=[Depends(require_change_reason)])
async def update_role(
    role_id: int,
    payload: UpdateRoleRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    current_user: dict = Depends(manage_roles),
):
    """Update a role's display name and description."""
    role = await _role_or_404(db, role_id)
    try:
        changed = await RoleService.update_role(db, role_id, payload.display_name, payload.description)
    except RoleError as error:
        await db.rollback()
        raise _http_error(error)
    if not changed:
        return {"message": "No changes made"}

    await AuditService.log_action(
        db=db, user_id=current_user["id"], action="update_role", entity_type="role",
        entity_id=str(role_id), old_value=role.display_name,
        new_value=payload.display_name or role.display_name, **client_info(request))
    return {"message": "Role updated successfully"}


@router.delete("/{role_id}", dependencies=[Depends(require_change_reason)])
async def delete_role(
    role_id: int,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    current_user: dict = Depends(manage_roles),
):
    """Delete a custom role that no user is assigned to."""
    role = await _role_or_404(db, role_id)
    try:
        await RoleService.delete_role(db, role_id)
    except RoleError as error:
        await db.rollback()
        raise _http_error(error)

    await AuditService.log_action(
        db=db, user_id=current_user["id"], action="delete_role", entity_type="role",
        entity_id=str(role_id), old_value=role.display_name, **client_info(request))
    return {"message": "Role deleted successfully"}


@router.get("/{role_id}/permissions")
async def get_role_permissions(
    role_id: int,
    db: aiosqlite.Connection = Depends(get_db),
    current_user: dict = Depends(manage_roles),
):
    await _role_or_404(db, role_id)
    return {"permissions": await RoleService.get_role_permissions(db, role_id)}


@router.put("/{role_id}/permissions", dependencies=[Depends(require_change_reason), Depends(require_recent_reauth())])
async def update_role_permissions(
    role_id: int,
    payload: UpdatePermissionsRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
    current_user: dict = Depends(manage_roles),
):
    """Replace the permissions of a role."""
    role = await _role_or_404(db, role_id)
    try:
        await RoleService.update_role_permissions(db, role_id, payload.permissions)
    except RoleError as error:
        await db.rollback()
        raise _http_error(error)

    await AuditService.log_action(
        db=db, user_id=current_user["id"], action="update_role_permissions", entity_type="role",
        entity_id=str(role_id),
        old_value=f"{len(role.permissions or [])} permissions",
        new_value=(f"{len(set(payload.permissions))} permissions; "
                   f"granted=[{', '.join(sorted(set(payload.permissions) - set(role.permissions or [])))}]; "
                   f"revoked=[{', '.join(sorted(set(role.permissions or []) - set(payload.permissions)))}]"),
        **client_info(request))
    return {"message": "Permissions updated successfully"}
