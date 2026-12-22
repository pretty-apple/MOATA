"""실시간 서버: 이벤트 스트림(Redis Streams)을 읽어 해당 사용자의 앱(WebSocket)에만 넘긴다.

파드마다 스트림 전체를 따로 읽으므로(XREAD, 소비자 그룹 없음) 어느 파드에 붙은 앱이든 이벤트를 받는다.
앱은 연결하자마자 첫 메시지로 접속 토큰(JWT)을 보낸다. 주소에 넣으면 ALB 접속 기록에 토큰이 남는다.
"""
import asyncio
import json
import time
from contextlib import asynccontextmanager

import jwt
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect

import auth
import metrics
from common import EVENTS, get_redis

by_user: dict[str, set[WebSocket]] = {}
watchers: set[WebSocket] = set()  # 운영자·부하 테스트: 모든 이벤트
relay_task: asyncio.Task | None = None


def targets(e: dict) -> set[WebSocket]:
    out = set(watchers)
    for u in e.get("users", []):
        out |= by_user.get(u, set())
    return out


def drop(ws: WebSocket, user: dict) -> None:
    watchers.discard(ws)
    conns = by_user.get(user["sub"], set())
    conns.discard(ws)
    if not conns:
        by_user.pop(user["sub"], None)


async def relay():
    r = get_redis()
    last = "$"  # 지금부터 오는 것만. 연결 전에 지난 이벤트는 푸시가 맡는다. block은 redis-py 기본 소켓 시간 초과(5초)보다 짧게
    while True:
        for _, entries in await r.xread({EVENTS: last}, block=2000, count=500) or []:
            for entry_id, fields in entries:
                last = entry_id
                for ws in targets(json.loads(fields["data"])):
                    try:
                        await ws.send_text(fields["data"])
                        metrics.ws_events_sent.inc()
                    except Exception:
                        pass  # 끊긴 연결은 ws_endpoint가 정리한다


@asynccontextmanager
async def lifespan(app):
    global relay_task
    relay_task = asyncio.create_task(relay())
    yield
    relay_task.cancel()
    # 파드가 내려갈 때 앱이 다른 파드로 다시 붙게 알린다 (1012 = 서비스 재시작)
    for ws in list(watchers) + [ws for conns in by_user.values() for ws in conns]:
        try:
            await ws.close(code=1012)
        except Exception:
            pass


app = FastAPI(title="nmm realtime", lifespan=lifespan)
app.add_api_route("/metrics", metrics.endpoint, include_in_schema=False)
def count() -> int:
    return len(watchers) + sum(len(c) for c in by_user.values())


metrics.ws_connections.set_function(count)


@app.get("/ws-health")  # ALB가 /ws* 만 realtime으로 보낸다
async def health():
    if relay_task is None or relay_task.done():
        raise HTTPException(503, "이벤트 스트림 읽기가 멈췄어요")
    return {"ok": True, "clients": count()}


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    try:
        user = auth.verify(await asyncio.wait_for(ws.receive_text(), timeout=10))
    except (asyncio.TimeoutError, jwt.InvalidTokenError, WebSocketDisconnect):
        await ws.close(code=4401)  # 앱은 토큰을 새로 받아 다시 붙는다
        return
    (watchers if user["role"] in auth.WATCHERS else by_user.setdefault(user["sub"], set())).add(ws)
    try:
        async with asyncio.timeout(user["exp"] - time.time()):  # 토큰이 만료되면 끊는다
            while True:
                await ws.receive_text()  # 앱이 보내는 ping. ALB 연결 유지 시간 안에 계속 와야 한다
    except TimeoutError:
        await ws.close(code=4401)
    except WebSocketDisconnect:
        pass
    finally:
        drop(ws, user)
