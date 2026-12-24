"""Probe management (/api/probes).

Permissions: reading needs `view_device_status`. Registering, editing, photos, assignments and
status changes need `manage_probes`; retiring needs `retire_probes`. Naming the probe for a
calibration needs `perform_calibration` (or `manage_probes`). Using an expired probe needs
`override_probe_restriction`. The report needs `export_data` or `manage_probes`.

Every change except registering and photos needs a reason (10-500 characters).
"""
import asyncio
import base64
import binascii
from datetime import datetime
from typing import Optional

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from ... import background
from ...config import settings
from ...deps import record_denied_access, require_permission, user_has_permission
from ...infrastructure.database import get_db
from ...services import file_service as files
from ...services import probe_service as probes
from ...services.audit_policies import ReasonError, validate_reason
from ...services.audit_service import AuditService
from ...services.calibration_compliance import USAGE_SESSION_STALE_SEC
from ...services.probe_service import ProbeError
from ...utils.probe_report import ProbeReport

MODULE = "PROBE_MANAGEMENT"


class ProbeDetails(BaseModel):
    name: Optional[str] = Field(default=None, max_length=80)
    serial_number: Optional[str] = Field(default=None, max_length=80)
    probe_type: Optional[str] = Field(default=None, max_length=40)
    manufacturer: Optional[str] = Field(default=None, max_length=80)
    model: Optional[str] = Field(default=None, max_length=80)
    technology: Optional[str] = Field(default=None, max_length=40)
    measurement_type: Optional[str] = Field(default=None, max_length=2)
    measurement_range: Optional[str] = Field(default=None, max_length=60)
    temperature_range: Optional[str] = Field(default=None, max_length=60)
    manufacturing_date: Optional[str] = Field(default=None, max_length=10)
    purchase_date: Optional[str] = Field(default=None, max_length=10)
    activation_date: Optional[str] = Field(default=None, max_length=10)
    manufacturer_expiry_date: Optional[str] = Field(default=None, max_length=10)
    operational_life_months: Optional[int] = None
    calibration_interval_days: Optional[int] = None
    notes: Optional[str] = Field(default=None, max_length=500)


class RegisterProbeRequest(ProbeDetails):
    probe_id: Optional[str] = Field(default=None, max_length=60)    # blank: next PRB-0001
    sensor_id: Optional[str] = Field(default=None, max_length=30)


class UpdateProbeRequest(ProbeDetails):
    """Fields left out stay as they are; null or blank clears an optional one."""
    reason: str = Field(max_length=500)


class ProbeStatusRequest(BaseModel):
    status: str = Field(max_length=20)
    reason: str = Field(max_length=500)


class ProbeAssignRequest(BaseModel):
    sensor_id: Optional[str] = Field(default=None, max_length=30)
    reason: str = Field(max_length=500)


class SelectProbeRequest(BaseModel):
    sensor_id: str = Field(max_length=30)
    probe_id: str = Field(max_length=60)
    # True at the start of a calibration: the selection itself is then recorded too.
    for_calibration: bool = False


class SensorRequest(BaseModel):
    sensor_id: str = Field(max_length=30)


class OverrideRequest(SensorRequest):
    reason: str = Field(max_length=500)


class PhotoRequest(BaseModel):
    image_base64: str = Field(max_length=probes.MAX_PHOTO_BYTES * 4 // 3 + 8)


def get_router(calibration_service=None) -> APIRouter:
    """`calibration_service` tells which sensor is being calibrated: its probe stays put."""
    router = APIRouter(prefix="/api/probes", tags=["probes"])
    can_view = require_permission("view_device_status")
    can_manage = require_permission("manage_probes")
    can_change_status = require_permission("manage_probes", "retire_probes")
    can_select = require_permission("perform_calibration", "manage_probes")
    can_override = require_permission("override_probe_restriction")
    can_use = require_permission("view_live_data", "view_sensor_details", "create_manual_logs",
                                 "perform_calibration")
    can_report = require_permission("export_data", "manage_probes")

    def _check_sensor(sensor_id: Optional[str]) -> None:
        if sensor_id is not None and sensor_id not in settings.SENSOR_IDS:
            raise HTTPException(status_code=404, detail=f"Sensor {sensor_id} not found")

    def _check_not_calibrating(*sensor_ids: Optional[str]) -> None:
        active = calibration_service.active_sensor_id() if calibration_service else None
        if active and active in sensor_ids:
            raise HTTPException(status_code=409, detail=(
                f"Sensor {active} is being calibrated. Finish or cancel the calibration before "
                "changing its probe."))

    def _reason(text: str) -> str:
        try:
            return validate_reason(text)
        except ReasonError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    def _refuse(exc: ProbeError) -> HTTPException:
        return HTTPException(status_code=exc.status_code, detail=exc.message)

    async def _audit(db, user: dict, action: str, probe: dict, **fields) -> None:
        """The probe's audit entry; it commits the change made with it."""
        fields.setdefault("status", "success")
        fields.setdefault("sensor_id", probe.get("sensor_id"))
        await AuditService.log_action(db=db, user_id=user["id"], action=action, module=MODULE,
                                      entity_type="probe", entity_id=probe["probe_id"], **fields)

    @router.get("")
    async def list_probes(
            sensor_id: Optional[str] = Query(None),
            status: Optional[str] = Query(None),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        """Every probe with its expiry, calibration state, slope trend and usage."""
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
        """Record a new probe. It starts as Registered and must be activated before use."""
        _check_sensor(payload.sensor_id)
        try:
            probe = await probes.register(
                db, probe_id=payload.probe_id, sensor_id=payload.sensor_id, user=current_user,
                details=payload.model_dump(exclude={"probe_id", "sensor_id"}))
        except ProbeError as exc:
            await db.rollback()
            raise _refuse(exc)
        await _audit(db, current_user, "probe_registered", probe, new_value="; ".join(
            f"{key}={probe[key]}" for key in ("status", "sensor_id", *probes.MASTER_FIELDS) if probe[key]))
        return {"message": f"Probe {probe['probe_id']} registered", "probe": probe}

    # -- choosing and using a probe on a sensor (before /{probe_id}) --------

    @router.get("/selectable")
    async def selectable_probes(
            sensor_id: str = Query(...),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_select),
    ):
        """The probes that may be named for a calibration of the sensor, the fitted one first."""
        _check_sensor(sensor_id)
        return {"probes": await probes.selectable(db, sensor_id, current_user["id"])}

    @router.post("/select")
    async def select_probe(
            payload: SelectProbeRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_select),
    ):
        """Name the probe connected to a sensor. A different one is fitted in place of the
        current probe, and the sensor then needs a calibration made with it."""
        _check_sensor(payload.sensor_id)
        _check_not_calibrating(payload.sensor_id)
        where = "at the start of a calibration" if payload.for_calibration else "on the calibration screen"
        try:
            before = await probes.in_service_probe(db, payload.sensor_id)
            replaced = before["probe_id"] if before else "no probe"
            probe, previous, switched = await probes.select_for_sensor(
                db, payload.sensor_id, payload.probe_id, f"Probe selected {where} in place of {replaced}",
                current_user)
        except ProbeError as exc:
            await db.rollback()
            raise _refuse(exc)
        if switched:
            reason = f"Probe selected {where} in place of {replaced}"
            if before:
                await _audit(db, current_user, "probe_removed", before, commit=False, reason=reason,
                             old_value=f"sensor_id={payload.sensor_id}", new_value="sensor_id=")
            await _audit(db, current_user, "probe_replaced", probe, reason=reason,
                         commit=not payload.for_calibration, old_value=f"probe_id={previous or ''}",
                         new_value=f"probe_id={probe['probe_id']}")
        if payload.for_calibration:
            await _audit(
                db, current_user, "calibration_probe_selected", probe, sensor_id=payload.sensor_id,
                old_value=f"probe_id={previous or ''}", new_value=probes.describe(probe),
                reason=("Operator selected a different probe before calibration" if switched
                        else "Operator confirmed the fitted probe before calibration"))
        background.invalidate_caches()
        return {"message": (f"Probe {probe['probe_id']} is now fitted. Calibrate it before measuring."
                            if switched else f"Probe {probe['probe_id']} confirmed"),
                "switched": switched, "probe": probe}

    @router.post("/override")
    async def override_probe_restriction(
            payload: OverrideRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_override),
    ):
        """Go on with an expired probe. Counts for this user until the sensor page is closed."""
        _check_sensor(payload.sensor_id)
        reason = _reason(payload.reason)
        try:
            probe, blocked_because = await probes.override_use(db, payload.sensor_id, reason, current_user)
        except ProbeError as exc:
            await db.rollback()
            raise _refuse(exc)
        await _audit(db, current_user, "probe_use_override", probe, old_value=blocked_because,
                     new_value=f"Use permitted on {payload.sensor_id} for the current session",
                     reason=reason, require_reason=True, result="WARNING")
        background.invalidate_caches()
        return {"message": "Override recorded. You can now continue."}

    @router.post("/usage")
    async def start_usage(
            payload: SensorRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_use),
    ):
        """The sensor's page was opened. `session_id` is null when it has no probe."""
        _check_sensor(payload.sensor_id)
        session = await probes.start_usage(db, payload.sensor_id, current_user)
        return {"session_id": None, "probe_id": None, **(session or {}),
                "heartbeat_seconds": USAGE_SESSION_STALE_SEC // 3}

    @router.put("/usage/{session_id}")
    async def touch_usage(
            session_id: int,
            end: bool = Query(False, description="True when the page is closed"),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_use),
    ):
        """Keep a session alive, or end it. `open` is false when it is over: start a new one."""
        found = await probes.touch_usage(db, session_id, current_user, end)
        if end:
            background.invalidate_caches()
        return {"open": found and not end}

    # -- one probe ----------------------------------------------------------

    @router.get("/{probe_id}")
    async def get_probe(probe_id: str, db: aiosqlite.Connection = Depends(get_db),
                        current_user: dict = Depends(can_view)):
        """The probe with its latest calibrations, assignments, sessions and events."""
        try:
            return await probes.profile(db, probe_id)
        except ProbeError as exc:
            raise _refuse(exc)

    @router.put("/{probe_id}")
    async def update_probe(
            probe_id: str, payload: UpdateProbeRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_manage),
    ):
        """Change master data. Only the fields that differ are written to the audit trail."""
        reason = _reason(payload.reason)
        try:
            probe, changes = await probes.update(
                db, probe_id, payload.model_dump(exclude_unset=True, exclude={"reason"}), reason, current_user)
        except ProbeError as exc:
            await db.rollback()
            raise _refuse(exc)
        text = lambda index: "; ".join(  # noqa: E731
            f"{key}={'' if pair[index] is None else pair[index]}" for key, pair in changes.items())
        await _audit(db, current_user, "probe_updated", probe, old_value=text(0), new_value=text(1),
                     changes=changes, reason=reason, require_reason=True)
        background.invalidate_caches()
        return {"message": f"Probe {probe['probe_id']} updated", "probe": probe}

    @router.get("/{probe_id}/audit")
    async def probe_audit_trail(
            probe_id: str, page: int = Query(0, ge=0), page_size: int = Query(20, ge=1, le=100),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        try:
            return await probes.audit_page(db, probe_id, page, page_size)
        except ProbeError as exc:
            raise _refuse(exc)

    @router.put("/{probe_id}/status")
    async def change_probe_status(
            request: Request, probe_id: str, payload: ProbeStatusRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_change_status),
    ):
        """Activate, restrict, deactivate or retire a probe."""
        reason, target = _reason(payload.reason), payload.status.strip().capitalize()
        needed = "retire_probes" if target == probes.RETIRED else "manage_probes"
        if not await user_has_permission(db, current_user, needed):
            await record_denied_access(db, current_user, request, (needed,))
            raise HTTPException(status_code=403, detail=(
                "You do not have permission to retire probes" if target == probes.RETIRED
                else "You do not have permission to change the status of probes"))
        try:
            _check_not_calibrating(probes.fitted_sensor(await probes.get_probe(db, probe_id)))
            before = await probes.change_status(db, probe_id, target, reason, current_user)
            after = await probes.get_probe(db, probe_id)
        except ProbeError as exc:
            await db.rollback()
            raise _refuse(exc)
        await _audit(
            db, current_user, "probe_status_changed", after,
            old_value=f"status={before['status']}; activation_date={before['activation_date'] or ''}",
            new_value=f"status={after['status']}; activation_date={after['activation_date'] or ''}",
            reason=reason, require_reason=True)
        background.invalidate_caches()
        return {"message": f"Probe is now {after['status']}", "probe": after}

    @router.put("/{probe_id}/assignment")
    async def assign_probe(
            probe_id: str, payload: ProbeAssignRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_manage),
    ):
        """Fit a probe to a free sensor channel, or take it off (`sensor_id` null)."""
        reason = _reason(payload.reason)
        _check_sensor(payload.sensor_id)
        try:
            _check_not_calibrating(payload.sensor_id,
                                   probes.fitted_sensor(await probes.get_probe(db, probe_id)))
            before = await probes.assign(db, probe_id, payload.sensor_id, reason, current_user)
            after = await probes.get_probe(db, probe_id)
        except ProbeError as exc:
            await db.rollback()
            raise _refuse(exc)
        await _audit(db, current_user, "probe_assigned", after,
                     old_value=f"sensor_id={before['sensor_id'] or ''}",
                     new_value=f"sensor_id={after['sensor_id'] or ''}",
                     reason=reason, require_reason=True)
        background.invalidate_caches()
        return {"message": "Probe assignment updated", "probe": after}

    @router.get("/{probe_id}/photo")
    async def get_photo(probe_id: str, db: aiosqlite.Connection = Depends(get_db),
                        current_user: dict = Depends(can_view)):
        image = await probes.photo(db, probe_id)
        if image is None:
            raise HTTPException(status_code=404, detail="The probe has no photo")
        return Response(content=image, media_type="image/jpeg", headers={"Cache-Control": "private, no-cache"})

    @router.put("/{probe_id}/photo")
    async def save_photo(
            probe_id: str, payload: PhotoRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_manage),
    ):
        """Add or replace the photo that helps people pick the right probe."""
        try:
            content = base64.b64decode(payload.image_base64, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(status_code=400, detail="image_base64 is not valid base64")
        try:
            probe, replaced = await probes.save_photo(db, probe_id, content, current_user)
        except ProbeError as exc:
            await db.rollback()
            raise _refuse(exc)
        await _audit(db, current_user, "probe_photo_saved", probe,
                     old_value="Photo on file" if replaced else "No photo", new_value="New photo saved",
                     reason=f"Probe photo {'replaced' if replaced else 'added'} for identification")
        return {"message": "Probe photo saved", "probe": probe}

    @router.get("/{probe_id}/report")
    async def probe_report(
            probe_id: str,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_report),
    ):
        """The Probe Details Report (PDF): current state and complete history. Every report is
        also kept in the file manager; `X-File-Id` and `X-Report-Id` name it."""
        try:
            profile = await probes.profile(db, probe_id, limit=-1)
        except ProbeError as exc:
            raise _refuse(exc)
        probe = profile["probe"]
        events = (await probes.audit_page(db, probe_id, page_size=-1))["rows"]
        image = await probes.photo(db, probe["probe_id"])
        report_id = f"PROBE-{probe['probe_id']}-{datetime.now():%Y%m%d-%H%M%S}"
        pdf = await asyncio.to_thread(lambda: ProbeReport().build(
            profile, events, image, report_id=report_id,
            generated_by=current_user.get("full_name") or current_user.get("username") or ""))
        stored = await files.register(
            db, content=pdf, base_name=f"probe_details_{probe['probe_id']}", extension="pdf",
            category=files.SYSTEM_EXPORT, report_type="probe_details_pdf", user=current_user,
            related_record_id=probe["probe_id"], sensor_id=probe["fitted_sensor_id"])
        await _audit(db, current_user, "probe_report_generated", probe, new_value=(
            f"report_id={report_id}; file_id={stored['file_id']}; "
            f"calibrations={len(profile['calibrations'])}; sessions={len(profile['sessions'])}; "
            f"assignments={len(profile['assignments'])}; audit_events={len(events)}"))
        return Response(content=pdf, media_type="application/pdf", headers={
            "Content-Disposition": f'attachment; filename="{stored["file_name"]}"',
            "X-File-Id": stored["file_id"], "X-Report-Id": report_id})

    return router
