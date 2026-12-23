"""실시간 서버: Redis Pub/Sub 이벤트를 연결된 앱(WebSocket)에 넘긴다.

여러 대로 늘려도 각 서버가 같은 채널을 구독하므로 어느 서버에 붙은 앱이든 이벤트를 받는다.
shortcut: 지금은 모든 이벤트를 모든 앱에 보낸다. 앱이 붙으면 사용자·조별로 나눠 보낸다.
"""
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect

import metrics

from common import EVENTS, get_redis

clients: set[WebSocket] = set()
relay_task: asyncio.Task | None = None


async def relay():
    async with get_redis().pubsub() as ps:
        await ps.subscribe(EVENTS)
        async for msg in ps.listen():
            if msg["type"] != "message":
                continue
            for ws in list(clients):
                try:
                    await ws.send_text(msg["data"])
                    metrics.ws_events_sent.inc()
                except Exception:
                    clients.discard(ws)


@asynccontextmanager
async def lifespan(app):
    global relay_task
    relay_task = asyncio.create_task(relay())
    yield
    relay_task.cancel()
    # 파드가 내려갈 때 앱이 다른 파드로 다시 붙게 알린다 (1012 = 서비스 재시작)
    for ws in list(clients):
        try:
            await ws.close(code=1012)
        except Exception:
            pass


app = FastAPI(title="nmm realtime", lifespan=lifespan)
app.add_api_route("/metrics", metrics.endpoint, include_in_schema=False)
metrics.ws_connections.set_function(lambda: len(clients))


@app.get("/ws-health")  # ALB가 /ws* 만 realtime으로 보낸다
async def health():
    if relay_task is None or relay_task.done():
        raise HTTPException(503, "Redis 구독이 끊겼어요")
    return {"ok": True, "clients": len(clients)}


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    clients.add(ws)
    try:
        while True:
            await ws.receive_text()  # 앱이 보내는 ping. ALB 연결 유지 시간 안에 계속 와야 한다
    except WebSocketDisconnect:
        clients.discard(ws)
