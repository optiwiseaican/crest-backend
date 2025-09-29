import asyncio, json, websockets

async def go():
    uri = "ws://127.0.0.1:8080/ws/live"
    async with websockets.connect(uri) as ws:
        for _ in range(10):
            print(json.loads(await ws.recv()))
asyncio.run(go())
