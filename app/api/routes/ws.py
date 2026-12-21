import asyncio
import logging
import time
from typing import Any, Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ...config import settings
from ...deps import bearer_token, user_from_token
from ...infrastructure.database import LOCAL_NOW, db_instance
from ...infrastructure.json_store import JsonStore
from ...infrastructure.ws_manager import WSManager
from .status import build_live_payload

logger = logging.getLogger(__name__)

# Close code sent when the token is missing, invalid or the session has ended.
WS_UNAUTHORIZED = 4401
SESSION_RECHECK_SEC = 10.0


def make_json_safe(obj: Any) -> Any:
    """Convert any object to something `send_json` accepts."""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {str(k): make_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [make_json_safe(item) for item in obj]
    return str(obj)


async def _session_user(token: Optional[str]) -> Optional[dict]:
    """The user behind a token, using a pooled connection only for the duration of the check."""
    if not token:
        return None
    db = await db_instance.get_connection()
    try:
        return await user_from_token(db, token)
    finally:
        await db_instance.return_connection(db)


async def _session_alive(user_id: int) -> bool:
    """True while the user still has a live session. Checked per user rather than per token so a
    token refresh does not drop the stream; logout, expiry and deactivation still end it."""
    db = await db_instance.get_connection()
    try:
        row = await (await db.execute(f"""
            SELECT 1 FROM sessions s JOIN users u ON u.id = s.user_id
            WHERE s.user_id = ? AND s.is_active = TRUE AND u.is_active = TRUE
              AND s.expires_at > {LOCAL_NOW}
            LIMIT 1
        """, (user_id,))).fetchone()
        return row is not None
    finally:
        await db_instance.return_connection(db)


def get_router(store: JsonStore, ws_manager: Optional[WSManager] = None) -> APIRouter:
    router = APIRouter()
    manager = ws_manager or WSManager()

    @router.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        """Live data stream. Connect with `/ws?token=<access_token>` (or an Authorization header).

        Regular frames have a `sensors` object; alert events are `{type, data, timestamp}`.
        The socket is closed with code 4401 when the token is missing/invalid or the session ends.
        """
        token = websocket.query_params.get("token") or bearer_token(
            websocket.headers.get("authorization"))

        await websocket.accept()
        try:
            user = await _session_user(token)
        except Exception:
            logger.exception("WebSocket authentication failed")
            user = None
        if not user:
            await websocket.close(code=WS_UNAUTHORIZED, reason="Not authenticated")
            return

        manager.register(websocket)
        last_check = time.monotonic()
        try:
            while True:
                if time.monotonic() - last_check >= SESSION_RECHECK_SEC:
                    last_check = time.monotonic()
                    if not await _session_alive(user["id"]):
                        await websocket.close(code=WS_UNAUTHORIZED, reason="Session expired")
                        return

                await manager.send(websocket, make_json_safe(await build_live_payload(store)))
                await asyncio.sleep(settings.TICK_INTERVAL_SEC)
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            # A send on a socket the client already dropped also lands here.
            logger.info("WebSocket closed: %s", exc)
        finally:
            manager.disconnect(websocket)

    return router
