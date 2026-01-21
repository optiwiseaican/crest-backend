"""
Alert Routes - API endpoints for alert management
"""
from fastapi import APIRouter, Depends, HTTPException
from typing import Optional, Callable
import aiosqlite
from datetime import datetime
from pydantic import BaseModel

from app.infrastructure.database import get_db
from app.services.alert_service import AlertService


class AlertThresholdSettingModel(BaseModel):
    mode: str  # 'Min Only', 'Max Only', 'Both'
    min_value: float
    max_value: float
    enabled: bool
    severity: str  # 'Info', 'Warning', 'Critical'


class AlertSettingsRequest(BaseModel):
    settings: dict  # {"ph": AlertThresholdSettingModel, "temperature": AlertThresholdSettingModel}


class BulkAcknowledgeRequest(BaseModel):
    alert_ids: list  # List of alert IDs to acknowledge


def get_router(get_current_user_dependency: Callable) -> APIRouter:
    router = APIRouter(prefix="/api/alerts")

    @router.get("")
    async def get_alerts(
        active_only: Optional[bool] = None,
        severity: Optional[str] = None,
        limit: int = 50,
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get all alerts with optional filters"""
        service = AlertService(db)
        alerts = await service.get_alerts(
            active_only=active_only,
            severity=severity,
            limit=limit
        )
        return {"alerts": alerts}

    # Static routes MUST come before parameterized routes like /{alert_id}
    
    @router.get("/active-count")
    async def get_active_alert_count(
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get count of active alerts"""
        service = AlertService(db)
        count = await service.get_active_alert_count()
        return {"active_count": count}

    @router.get("/unacknowledged")
    async def get_unacknowledged_alerts(
        limit: int = 50,
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get all unacknowledged active alerts"""
        service = AlertService(db)
        alerts = await service.get_unacknowledged_alerts(limit=limit)
        return {"alerts": alerts}

    @router.get("/summary")
    async def get_alert_summary(
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get alert summary for dashboard widget"""
        service = AlertService(db)
        summary = await service.get_alert_summary()
        return {"summary": summary}

    @router.get("/history")
    async def get_alert_history(
        days: int = 7,
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get alert history for the past N days"""
        service = AlertService(db)
        history = await service.get_alert_history(days)
        return {"history": history}

    @router.get("/stats/summary")
    async def get_alert_statistics(
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get alert statistics"""
        service = AlertService(db)
        stats = await service.get_alert_statistics()
        return {"statistics": stats}

    # Alert Settings Endpoints (static routes)

    @router.get("/settings")
    async def get_alert_settings(
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get alert threshold settings"""
        service = AlertService(db)
        settings = await service.get_alert_settings()
        return {"settings": settings}

    @router.post("/settings")
    async def save_alert_settings(
        request: AlertSettingsRequest,
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user_dependency)
    ):
        """Save alert threshold settings"""
        service = AlertService(db)
        await service.save_alert_settings(request.settings, current_user["id"])
        return {"message": "Alert settings saved successfully"}

    @router.get("/settings/{sensor_type}")
    async def get_sensor_alert_settings(
        sensor_type: str,
        sensor_id: Optional[str] = None,
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get alert settings for specific sensor"""
        service = AlertService(db)
        settings = await service.get_sensor_alert_settings(sensor_type, sensor_id)
        if not settings:
            raise HTTPException(status_code=404, detail="Settings not found for this sensor")
        return {"settings": settings}

    @router.put("/settings/{sensor_type}")
    async def update_sensor_alert_settings(
        sensor_type: str,
        request: AlertThresholdSettingModel,
        sensor_id: Optional[str] = None,
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user_dependency)
    ):
        """Update alert settings for specific sensor type"""
        service = AlertService(db)
        settings_dict = {sensor_type: {**request.dict(), 'sensor_id': sensor_id}}
        await service.save_alert_settings(settings_dict, current_user["id"])
        sensor_desc = f"{sensor_type} ({sensor_id})" if sensor_id else sensor_type
        return {"message": f"Alert settings for {sensor_desc} updated successfully"}

    @router.post("/bulk-acknowledge")
    async def bulk_acknowledge_alerts(
        request: BulkAcknowledgeRequest,
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user_dependency)
    ):
        """Acknowledge multiple alerts at once"""
        service = AlertService(db)
        count = await service.bulk_acknowledge_alerts(request.alert_ids, current_user["id"])
        return {"message": f"{count} alerts acknowledged successfully", "count": count}

    # Parameterized routes MUST come after all static routes

    @router.get("/{alert_id}")
    async def get_alert(
        alert_id: int,
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user_dependency)
    ):
        """Get specific alert by ID"""
        service = AlertService(db)
        alert = await service.get_alert_by_id(alert_id)
        if not alert:
            raise HTTPException(status_code=404, detail="Alert not found")
        return {"alert": alert}

    @router.post("/{alert_id}/dismiss")
    async def dismiss_alert(
        alert_id: int,
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user_dependency)
    ):
        """Dismiss/resolve an alert"""
        service = AlertService(db)
        success = await service.dismiss_alert(alert_id, current_user["id"])
        if not success:
            raise HTTPException(status_code=404, detail="Alert not found")
        return {"message": "Alert dismissed successfully"}

    @router.post("/{alert_id}/acknowledge")
    async def acknowledge_alert(
        alert_id: int,
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user_dependency)
    ):
        """Acknowledge an alert"""
        service = AlertService(db)
        success = await service.acknowledge_alert(alert_id, current_user["id"])
        if not success:
            raise HTTPException(status_code=404, detail="Alert not found")
        return {"message": "Alert acknowledged successfully"}

    @router.delete("/{alert_id}")
    async def delete_alert(
        alert_id: int,
        db: aiosqlite.Connection = Depends(get_db),
        current_user: dict = Depends(get_current_user_dependency)
    ):
        """Delete an alert (admin only)"""
        # Check if user is admin
        if current_user["role"] != "admin":
            raise HTTPException(status_code=403, detail="Admin access required")

        service = AlertService(db)
        success = await service.delete_alert(alert_id)
        if not success:
            raise HTTPException(status_code=404, detail="Alert not found")
        return {"message": "Alert deleted successfully"}

    return router