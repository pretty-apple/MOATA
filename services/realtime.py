"""실시간 서버: Redis Pub/Sub 이벤트를 연결된 앱(WebSocket)에 넘긴다.

여러 대로 늘려도 각 서버가 같은 채널을 구독하므로 어느 서버에 붙은 앱이든 이벤트를 받는다.
shortcut: 지금은 모든 이벤트를 모든 앱에 보낸다. 앱이 붙으면 사용자·조별로 나눠 보낸다.
"""
import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect

from core import metrics
from core.auth import check_session, read_token
from core.db import db
from core.http import ApiError, utc_z
from core.redis import EVENTS, REVOKED, get_redis

AUTH_SECONDS = 5
RETRY_SECONDS = 1

log = logging.getLogger("uvicorn.error")

clients: set[WebSocket] = set()
streams: dict[WebSocket, str] = {}  # /api/v1 연결과 세션 번호
relay_task: asyncio.Task | None = None
subscribed = False


async def close_session(session_id: str):
    """로그아웃·탈퇴한 세션의 연결을 바로 닫는다. 앱은 4401을 받으면 토큰 갱신부터 한다."""
    for ws in [ws for ws, sid in streams.items() if sid == session_id]:
        streams.pop(ws, None)
        try:
            await ws.close(code=4401)
        except Exception:  # 이미 끊긴 연결
            pass


async def relay():
    global subscribed
    while True:
        try:
            await _relay()
        except Exception:
            log.exception("Redis 구독이 끊겨 다시 연결함")
        subscribed = False
        # 끊긴 동안의 알림(로그아웃 포함)은 다시 오지 않는다. 앱이 다시 붙어 세션부터 확인하게 한다
        for ws in list(streams):
            streams.pop(ws, None)
            try:
                await ws.close(code=1012)
            except Exception:
                pass
        await asyncio.sleep(RETRY_SECONDS)


async def _relay():
    global subscribed
    async with get_redis().pubsub() as ps:
        await ps.subscribe(EVENTS, REVOKED)
        subscribed = True
        async for msg in ps.listen():
            if msg["type"] != "message":
                continue
            if msg["channel"] == REVOKED:
                await close_session(msg["data"])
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
    await db.open()
    relay_task = asyncio.create_task(relay())
    yield
    relay_task.cancel()
    # 파드가 내려갈 때 앱이 다른 파드로 다시 붙게 알린다 (1012 = 서비스 재시작)
    for ws in [*clients, *streams]:
        try:
            await ws.close(code=1012)
        except Exception:
            pass
    await db.close()


app = FastAPI(title="nmm realtime", lifespan=lifespan)
app.add_api_route("/metrics", metrics.endpoint, include_in_schema=False)
metrics.ws_connections.set_function(lambda: len(clients) + len(streams))


@app.get("/ws-health")  # ALB가 /ws* 만 realtime으로 보낸다
async def health():
    if relay_task is None or relay_task.done() or not subscribed:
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
        claims = read_token(app_name, first["data"]["access_token"])
    except WebSocketDisconnect:
        return
    except TimeoutError:
        return await ws.close(code=4408)
    except (ApiError, KeyError, TypeError, ValueError):
        return await ws.close(code=4401)
    streams[ws] = claims["sid"]  # 확인하는 사이에 온 로그아웃도 놓치지 않게 먼저 적는다
    try:
        await check_session(app_name, claims["sub"], claims["sid"])
        await ws.send_json({"type": "auth.ok", "data": {"connection_id": f"conn_{uuid.uuid4().hex}", "server_time": utc_z()}})
        async with asyncio.timeout(claims["exp"] - datetime.now(timezone.utc).timestamp()):
            while True:
                await ws.receive_text()
    except (ApiError, TimeoutError):  # 끝난 세션이거나 토큰이 만료됐다
        if ws in streams:
            await ws.close(code=4401)
    except (WebSocketDisconnect, RuntimeError):  # 앱이 끊었거나 close_session이 먼저 닫았다
        pass
    finally:
        streams.pop(ws, None)


@app.websocket("/api/v1/customer/stream")  # ALB가 이 두 주소를 realtime으로 보낸다
async def customer_stream(ws: WebSocket):
    await stream(ws, "customer")


@app.websocket("/api/v1/driver/stream")
async def driver_stream(ws: WebSocket):
    await stream(ws, "driver")
