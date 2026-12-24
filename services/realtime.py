"""실시간 서버: Redis Pub/Sub 이벤트를 연결된 앱(WebSocket)에 넘긴다.

여러 대로 늘려도 각 서버가 같은 채널을 구독하므로 어느 서버에 붙은 앱이든 이벤트를 받는다.
shortcut: 지금은 모든 이벤트를 모든 앱에 보낸다. 앱이 붙으면 사용자·조별로 나눠 보낸다.
"""
import asyncio
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect

from core import metrics
from core.auth import read_access_token
from core.http import ApiError, utc_z
from core.redis import EVENTS, get_redis

AUTH_SECONDS = 5

clients: set[WebSocket] = set()
streams: set[WebSocket] = set()  # /api/v1 연결 (토큰 확인을 통과한 것만)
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
    for ws in [*clients, *streams]:
        try:
            await ws.close(code=1012)
        except Exception:
            pass


app = FastAPI(title="nmm realtime", lifespan=lifespan)
app.add_api_route("/metrics", metrics.endpoint, include_in_schema=False)
metrics.ws_connections.set_function(lambda: len(clients) + len(streams))


@app.get("/ws-health")  # ALB가 /ws* 만 realtime으로 보낸다
async def health():
    if relay_task is None or relay_task.done():
        raise HTTPException(503, "Redis 구독이 끊겼어요")
    return {"ok": True, "clients": len(clients) + len(streams)}


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    clients.add(ws)
    try:
        while True:
            await ws.receive_text()  # 앱이 보내는 ping. ALB 연결 유지 시간 안에 계속 와야 한다
    except WebSocketDisconnect:
        clients.discard(ws)


async def stream(ws: WebSocket, app_name: str):
    """앱별 연결. 토큰은 주소에 넣으면 로그에 남으므로 첫 메시지로 받는다 (실시간 통신 명세서 2.2).

    shortcut: 인증까지만 한다. 이벤트 전달은 배차·매칭 기능에서 STREAM_EVENTS를 구독해 본인 것만 골라 보낸다.
    """
    await ws.accept()
    try:
        async with asyncio.timeout(AUTH_SECONDS):
            first = await ws.receive_json()
        if first["type"] != "auth":
            raise ValueError("첫 메시지가 auth가 아님")
        read_access_token(app_name, first["data"]["access_token"])
    except WebSocketDisconnect:
        return
    except TimeoutError:
        return await ws.close(code=4408)
    except (ApiError, KeyError, TypeError, ValueError):
        return await ws.close(code=4401)
    streams.add(ws)
    try:
        await ws.send_json({"type": "auth.ok", "data": {"connection_id": f"conn_{uuid.uuid4().hex}", "server_time": utc_z()}})
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        streams.discard(ws)


@app.websocket("/api/v1/customer/stream")  # ALB가 이 두 주소를 realtime으로 보낸다
async def customer_stream(ws: WebSocket):
    await stream(ws, "customer")


@app.websocket("/api/v1/driver/stream")
async def driver_stream(ws: WebSocket):
    await stream(ws, "driver")
