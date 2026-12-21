"""Alert endpoints.

Permissions: reading needs `view_alert_history`; changing thresholds or deleting
needs `configure_alerts` (or `configure_device`); acknowledging/dismissing needs
`acknowledge_alerts`.
"""
from typing import Callable, Dict, List, Literal, Optional

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ...deps import require_permission, require_change_reason
from ...infrastructure.database import get_db
from ...services.alert_service import (
    ALLOWED_MODES, ALLOWED_SEVERITIES, AlertService, normalise_sensor_id, validate_setting,
)
from ...services.audit_service import AuditService


class AlertThresholdSettingModel(BaseModel):
    mode: Literal["Min Only", "Max Only", "Both"]
    min_value: float
    max_value: float
    enabled: bool
    severity: Literal["Info", "Warning", "Critical"]
    sensor_id: Optional[str] = None


class AlertSettingsRequest(BaseModel):
    # {"ph": {...}, "temperature": {...}}
    settings: Dict[str, AlertThresholdSettingModel]


class BulkAcknowledgeRequest(BaseModel):
    alert_ids: List[int] = Field(..., min_length=1, max_length=500)


def get_router(get_current_user_dependency: Callable = None) -> APIRouter:
    router = APIRouter(prefix="/api/alerts")

    can_view = require_permission("view_alert_history")
    can_configure = require_permission("configure_alerts", "configure_device")
    can_acknowledge = require_permission("acknowledge_alerts")

    async def _audit(db, user, action: str, entity_id: Optional[str], new_value: str,
                     old_value: Optional[str] = None) -> None:
        await AuditService.log_action(
            db=db, user_id=user["id"], action=action, entity_type="alert",
            entity_id=entity_id, old_value=old_value, new_value=new_value, status="success")

    @router.get("")
    async def get_alerts(
            active_only: Optional[bool] = None,
            severity: Optional[str] = None,
            sensor_id: Optional[str] = None,
            limit: int = Query(50, ge=1, le=500),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        """Alerts, newest first, with optional filters."""
        alerts = await AlertService(db).get_alerts(
            active_only=active_only, severity=severity, sensor_id=sensor_id, limit=limit)
        return {"alerts": alerts}

    # Static routes must be declared before /{alert_id}.

    @router.get("/active-count")
    async def get_active_alert_count(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        return {"active_count": await AlertService(db).get_active_alert_count()}

    @router.get("/unacknowledged")
    async def get_unacknowledged_alerts(
            limit: int = Query(50, ge=1, le=500),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        return {"alerts": await AlertService(db).get_unacknowledged_alerts(limit=limit)}

    @router.get("/summary")
    async def get_alert_summary(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        return {"summary": await AlertService(db).get_alert_summary()}

    @router.get("/history")
    async def get_alert_history(
            days: int = Query(7, ge=1, le=365),
            sensor_id: Optional[str] = None,
            limit: int = Query(500, ge=1, le=5000),
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        history = await AlertService(db).get_alert_history(days, sensor_id=sensor_id, limit=limit)
        return {"history": history}

    @router.get("/stats/summary")
    async def get_alert_statistics(
            sensor_id: Optional[str] = None,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        return {"statistics": await AlertService(db).get_alert_statistics(sensor_id=sensor_id)}

    # -- threshold settings ------------------------------------------------

    @router.get("/settings")
    async def get_alert_settings(
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        """Global thresholds per sensor type, each with its per-sensor overrides under "sensors"."""
        return {
            "settings": await AlertService(db).get_alert_settings(),
            "allowed_modes": list(ALLOWED_MODES),
            "allowed_severities": list(ALLOWED_SEVERITIES),
        }

    async def _save(db, user, settings: Dict[str, dict]) -> None:
        service = AlertService(db)
        try:
            for sensor_type, config in settings.items():
                validate_setting(sensor_type, config, normalise_sensor_id(config.get("sensor_id")))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        before = {
            f"{t}:{normalise_sensor_id(c.get('sensor_id')) or 'all'}":
                await service.get_sensor_alert_settings(t, c.get("sensor_id"))
            for t, c in settings.items()
        }
        await service.save_alert_settings(settings, user["id"])
        for key, config in zip(before, settings.values()):
            old = before[key]
            await _audit(
                db, user, "alert_settings_update", key,
                new_value=f"mode={config['mode']}, min={config['min_value']}, max={config['max_value']}, "
                          f"enabled={config['enabled']}, severity={config['severity']}",
                old_value=(f"mode={old['mode']}, min={old['min_value']}, max={old['max_value']}, "
                           f"enabled={old['enabled']}, severity={old['severity']}") if old else None,
            )

    @router.post("/settings", dependencies=[Depends(require_change_reason)])
    async def save_alert_settings(
            request: AlertSettingsRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_configure),
    ):
        await _save(db, current_user, {k: v.model_dump() for k, v in request.settings.items()})
        return {"message": "Alert settings saved successfully"}

    @router.get("/settings/{sensor_type}")
    async def get_sensor_alert_settings(
            sensor_type: str,
            sensor_id: Optional[str] = None,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        """Thresholds that apply to a sensor. When the sensor has no row of its own the
        global row is returned with `"inherited": true`."""
        found = await AlertService(db).resolve_settings(sensor_type, sensor_id, fresh=True)
        if not found:
            raise HTTPException(status_code=404, detail="No alert settings exist for this sensor type")
        return {"settings": found}

    @router.put("/settings/{sensor_type}", dependencies=[Depends(require_change_reason)])
    async def update_sensor_alert_settings(
            sensor_type: str,
            request: AlertThresholdSettingModel,
            sensor_id: Optional[str] = None,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_configure),
    ):
        config = request.model_dump()
        config["sensor_id"] = normalise_sensor_id(sensor_id or request.sensor_id)
        await _save(db, current_user, {sensor_type: config})
        target = f"{sensor_type} ({config['sensor_id']})" if config["sensor_id"] else sensor_type
        return {"message": f"Alert settings for {target} updated successfully",
                "sensor_id": config["sensor_id"]}

    @router.post("/bulk-acknowledge")
    async def bulk_acknowledge_alerts(
            request: BulkAcknowledgeRequest,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_acknowledge),
    ):
        count = await AlertService(db).bulk_acknowledge_alerts(request.alert_ids, current_user["id"])
        await _audit(db, current_user, "alert_bulk_acknowledge", None,
                     new_value=f"Acknowledged {count} alert(s): {request.alert_ids}")
        return {"message": f"{count} alerts acknowledged successfully", "count": count}

    # -- single alert (parameterised routes last) ---------------------------

    @router.get("/{alert_id}")
    async def get_alert(
            alert_id: int,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_view),
    ):
        alert = await AlertService(db).get_alert_by_id(alert_id)
        if not alert:
            raise HTTPException(status_code=404, detail="Alert not found")
        return {"alert": alert}

    @router.post("/{alert_id}/dismiss")
    async def dismiss_alert(
            alert_id: int,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_acknowledge),
    ):
        if not await AlertService(db).dismiss_alert(alert_id, current_user["id"]):
            raise HTTPException(status_code=404, detail="Alert not found")
        await _audit(db, current_user, "alert_dismiss", str(alert_id), new_value="Dismissed")
        return {"message": "Alert dismissed successfully"}

    @router.post("/{alert_id}/acknowledge")
    async def acknowledge_alert(
            alert_id: int,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_acknowledge),
    ):
        if not await AlertService(db).acknowledge_alert(alert_id, current_user["id"]):
            raise HTTPException(status_code=404, detail="Alert not found")
        await _audit(db, current_user, "alert_acknowledge", str(alert_id), new_value="Acknowledged")
        return {"message": "Alert acknowledged successfully"}

    @router.delete("/{alert_id}")
    async def delete_alert(
            alert_id: int,
            db: aiosqlite.Connection = Depends(get_db),
            current_user: dict = Depends(can_configure),
    ):
        service = AlertService(db)
        alert = await service.get_alert_by_id(alert_id)
        if not alert:
            raise HTTPException(status_code=404, detail="Alert not found")
        await service.delete_alert(alert_id)
        await _audit(db, current_user, "alert_delete", str(alert_id), new_value="Deleted",
                     old_value=f"{alert.get('title')} ({alert.get('created_at')})")
        return {"message": "Alert deleted successfully"}

    return router
