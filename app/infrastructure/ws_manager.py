"""Tracks connected WebSocket clients so server-side events (alerts) can be pushed to them."""
import asyncio
import logging
from typing import Dict

from fastapi import WebSocket

logger = logging.getLogger(__name__)


class WSManager:
    def __init__(self):
        # One lock per socket: the live-data loop and alert broadcasts must not write at once.
        self._clients: Dict[WebSocket, asyncio.Lock] = {}

    @property
    def active(self):
        return set(self._clients)

    def register(self, ws: WebSocket) -> None:
        """Start tracking an already-accepted socket."""
        self._clients[ws] = asyncio.Lock()

    async def connect(self, ws: WebSocket) -> None:
        """Accept a socket and start tracking it."""
        await ws.accept()
        self.register(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self._clients.pop(ws, None)

    async def send(self, ws: WebSocket, data) -> None:
        """Send JSON to one tracked client. Raises if the socket is gone."""
        lock = self._clients.get(ws)
        if lock is None:
            await ws.send_json(data)
            return
        async with lock:
            await ws.send_json(data)

    async def broadcast(self, data) -> None:
        """Send JSON to every connected client, dropping the ones that fail."""
        for ws in list(self._clients):
            try:
                await self.send(ws, data)
            except Exception:
                self.disconnect(ws)

    async def broadcast_alert(self, alert_data: dict, event_type: str = "alert_created") -> None:
        """Push an alert event ({type, data, timestamp}) to every connected client.

        event_type: alert_created, alert_acknowledged or alert_resolved.
        """
        await self.broadcast({
            "type": event_type,
            "data": alert_data,
            "timestamp": alert_data.get("created_at") or alert_data.get("updated_at"),
        })
