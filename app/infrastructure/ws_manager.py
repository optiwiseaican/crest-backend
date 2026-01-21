# WebSocket manager for broadcasting real-time updates including alerts

from typing import Set
from fastapi import WebSocket
import json

class WSManager:
    def __init__(self):
        self.active: Set[WebSocket] = set()

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self.active.add(ws)

    def disconnect(self, ws: WebSocket):
        self.active.discard(ws)

    async def broadcast(self, data):
        """Broadcast general sensor data to all connected clients"""
        for ws in list(self.active):
            try:
                await ws.send_json(data)
            except Exception:
                self.disconnect(ws)

    async def broadcast_alert(self, alert_data: dict, event_type: str = "alert_created"):
        """
        Broadcast alert-specific events to all connected clients
        
        Args:
            alert_data: Alert information (id, title, message, severity, sensor_id, etc.)
            event_type: Type of alert event (alert_created, alert_acknowledged, alert_resolved)
        """
        message = {
            "type": event_type,
            "data": alert_data,
            "timestamp": alert_data.get("created_at") or alert_data.get("updated_at")
        }
        
        for ws in list(self.active):
            try:
                await ws.send_json(message)
            except Exception:
                self.disconnect(ws)
