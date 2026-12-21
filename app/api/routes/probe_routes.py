"""Probe registry (/api/probes). Reading needs `view_device_status`; changes need
`manage_probes` and, except for registering, a reason."""
from typing import Optional

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ... import background
from ...config import settings
from ...deps import require_permission
from ...infrastructure.database import get_db
from ...services import probe_service as probes
from ...services.audit_policies import ReasonError, validate_reason
from ...services.audit_service import AuditService
from ...services.probe_service import ProbeError


class RegisterProbeRequest(BaseModel):
    probe_id: str = Field(min_length=1, max_length=60)
    serial_number: str = Field(min_length=1, max_length=80)
    manufacturer: Optional[str] = Field(default=None, max_length=80)
    model: Optional[str] = Field(default=None, max_length=80)
    sensor_id: Optional[str] = Field(default=None, max_length=30)
    notes: Optional[str] = Field(default=None, max_length=500)


class ProbeStatusRequest(BaseModel):
    status: str = Field(max_length=20)
    reason: str = Field(max_length=500)


class ProbeAssignRequest(BaseModel):
    sensor_id: Optional[str] = Field(default=None, max_length=30)
    reason: str = Field(max_length=500)


def get_router() -> APIRouter:
    router = APIRouter(prefix="/api/probes", tags=["probes"])
    can_view = require_permission("view_device_status")
    can_manage = require_permission("manage_probes")

    def _check_sensor(sensor_id: Optional[str]) -> None:
        if sensor_id is not None and sensor_id not in settings.SENSOR_IDS:
            raise HTTPException(status_code=404, detail=f"Sensor {sensor_id} not found")

    def _reason(text: str) -> str:
        try:
            return validate_reason(text)
        except ReasonError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    def _refuse(exc: ProbeError) -> HTTPException:
        return HTTPException(status_code=exc.status_code, detail=exc.message)

    @router.get("")
    async def list_probes(
            sensor_id: Optional[str] = Query(None),
            status: Optional[str] = Query(None),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        return {"probes": await probes.list_probes(db, sensor_id, status),
                "statuses": [{"key": s, "meaning": probes.STATUS_MEANING[s],
                              "allowed_transitions": list(probes.TRANSITIONS[s])}
                             for s in probes.STATUSES]}

    @router.post("")
    async def register_probe(
            payload: RegisterProbeRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_manage),
    ):
        """Record a new probe. It starts as Registered and is not in service yet."""
        _check_sensor(payload.sensor_id)
        try:
            probe = await probes.register(db, user=current_user, **payload.model_dump())
            await AuditService.log_action(
                db=db, user_id=current_user["id"], action="probe_registered", module="PROBE",
                entity_type="probe", entity_id=probe["probe_id"], sensor_id=probe.get("sensor_id"),
                new_value=(f"serial_number={probe['serial_number']}; manufacturer={probe['manufacturer'] or ''}; "
                           f"model={probe['model'] or ''}; sensor_id={probe['sensor_id'] or ''}; "
                           f"status={probe['status']}"), status="success")
        except ProbeError as exc:
            await db.rollback()
            raise _refuse(exc)
        return {"message": "Probe registered", "probe": probe}

    @router.get("/{probe_id}")
    async def get_probe(probe_id: str, db: aiosqlite.Connection = Depends(get_db),
                        current_user: dict = Depends(can_view)):
        try:
            return {"probe": await probes.get_probe(db, probe_id),
                    "events": await probes.events(db, probe_id)}
        except ProbeError as exc:
            raise _refuse(exc)

    @router.put("/{probe_id}/status")
    async def change_probe_status(
            probe_id: str, payload: ProbeStatusRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_manage),
    ):
        """Activate, restrict, deactivate or retire a probe. A reason is mandatory."""
        reason = _reason(payload.reason)
        try:
            before = await probes.change_status(db, probe_id, payload.status.strip().capitalize(),
                                                reason, current_user)
            after = await probes.get_probe(db, probe_id)
            await AuditService.log_action(
                db=db, user_id=current_user["id"], action="probe_status_changed", module="PROBE",
                entity_type="probe", entity_id=probe_id, sensor_id=after.get("sensor_id"),
                old_value=f"status={before['status']}", new_value=f"status={after['status']}",
                changes={"status": (before["status"], after["status"])},
                reason=reason, require_reason=True, status="success")
        except ProbeError as exc:
            await db.rollback()
            raise _refuse(exc)
        background.invalidate_caches()
        return {"message": f"Probe is now {after['status']}", "probe": after}

    @router.put("/{probe_id}/assignment")
    async def assign_probe(
            probe_id: str, payload: ProbeAssignRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_manage),
    ):
        """Move an out-of-service probe to a sensor channel (or to none). A reason is mandatory."""
        reason = _reason(payload.reason)
        _check_sensor(payload.sensor_id)
        try:
            before = await probes.assign(db, probe_id, payload.sensor_id, reason, current_user)
            after = await probes.get_probe(db, probe_id)
            await AuditService.log_action(
                db=db, user_id=current_user["id"], action="probe_assigned", module="PROBE",
                entity_type="probe", entity_id=probe_id, sensor_id=payload.sensor_id,
                old_value=f"sensor_id={before['sensor_id'] or ''}",
                new_value=f"sensor_id={after['sensor_id'] or ''}",
                changes={"sensor_id": (before["sensor_id"], after["sensor_id"])},
                reason=reason, require_reason=True, status="success")
        except ProbeError as exc:
            await db.rollback()
            raise _refuse(exc)
        background.invalidate_caches()
        return {"message": "Probe assignment updated", "probe": after}

    return router
