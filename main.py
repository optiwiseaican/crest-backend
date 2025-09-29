import asyncio
import math
import time
from fastapi import FastAPI, WebSocket, WebSocketDisconnect

app = FastAPI(title="CREST Demo Backend")

@app.get("/health")
async def health():
    return {"ok": True, "ts": time.time()}

# WebSocket endpoint that streams ONLY a demo pH value
@app.websocket("/ws/live")
async def live(ws: WebSocket):
    await ws.accept()
    t = 0.0
    try:
        while True:
            ph = 7.0 + 0.05 * math.sin(t)  # small oscillation around 7.00
            msg = {
                "ts": time.time(),
                "ph": round(ph, 3)
            }
            await ws.send_json(msg)   # send {"ts": ..., "ph": 7.012}
            await asyncio.sleep(0.2)  # 5 updates per second
            t += 0.2
    except WebSocketDisconnect:
        # client closed; just exit the loop
        return
