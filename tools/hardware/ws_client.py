"""Print a few frames from the backend WebSocket.

    CREST_USER=admin CREST_PASSWORD=... python tools/hardware/ws_client.py

The WebSocket needs a login token, passed as ?token=<access_token>.
"""
import asyncio
import json
import os
import urllib.request

import websockets

HOST = os.environ.get("CREST_HOST", "127.0.0.1:8000")


def login() -> str:
    body = json.dumps({"username": os.environ.get("CREST_USER", "admin"),
                       "password": os.environ["CREST_PASSWORD"]}).encode()
    request = urllib.request.Request(f"http://{HOST}/api/auth/login", data=body,
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)["access_token"]


async def main() -> None:
    token = login()
    async with websockets.connect(f"ws://{HOST}/ws?token={token}") as ws:
        for _ in range(10):
            print(json.loads(await ws.recv()))


if __name__ == "__main__":
    asyncio.run(main())
