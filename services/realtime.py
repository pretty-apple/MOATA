"""실시간 서버: Redis Pub/Sub 이벤트를 연결된 앱(WebSocket)에 넘긴다.

여러 대로 늘려도 각 서버가 같은 채널을 구독하므로 어느 서버에 붙은 앱이든 이벤트를 받는다.
shortcut: 지금은 모든 이벤트를 모든 앱에 보낸다. 앱이 붙으면 사용자·조별로 나눠 보낸다.
"""
import asyncio
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect

from core import metrics
from core.auth import check_session, read_token
from core.db import db
from core.http import ApiError, utc_z
from core.redis import EVENTS, LOCATIONS, REVOKED, STREAM_EVENTS, get_redis, r
from dispatch import presence, recipients

from notifications.events import CASE_EVENTS

AUTH_SECONDS = 5
RETRY_SECONDS = 1
DELIVER_RETRY_SECONDS = 0.5
SEND_SECONDS = 5
CLOSE_SECONDS = 1
LOCATION_REPORT = "driver.location.report"
LOCATION_UPDATED = "driver.location.updated"
READERS = {
    "CALL": ("customer", "select member_id from calls join party_members using (party_id)"
                         " where call_id = %s and invite_status = 'ACCEPTED' and member_id is not null"),
    "CONTACT": ("customer", "select member_id from contact_attempts join meet_sessions using (session_id)"
                            " join trip_passengers using (ride_id) join party_members using (participant_id) where request_id = %s"),
    "SHARE": ("customer", "select member_id from order_shares join trip_passengers using (ride_id)"
                          " join party_members using (participant_id) where share_id = %s and member_id is not null"),
    "SHIFT": ("driver", "select driver_id from shifts where shift_id = %s"),
    "DRIVER": ("driver", "select driver_id from drivers where driver_id = %s"),
    "CASE": ("customer", f"select member_id from ({CASE_EVENTS}) e where case_id = %s and event_id = %s"),
}

log = logging.getLogger("uvicorn.error")

clients: set[WebSocket] = set()
streams: dict[WebSocket, str] = {}
relay_task: asyncio.Task | None = None
location_task: asyncio.Task | None = None
subscribed = False


async def _close(ws: WebSocket, code: int):
    clients.discard(ws)
    streams.pop(ws, None)
    try:
        async with asyncio.timeout(CLOSE_SECONDS):
            await ws.close(code=code)
    except Exception:
        pass


async def close_session(session_id: str):
    await asyncio.gather(*[_close(ws, 4401) for ws, sid in list(streams.items()) if sid == session_id])


async def _send(ws: WebSocket, text: str):
    try:
        async with asyncio.timeout(SEND_SECONDS):
            await ws.send_text(text)
        metrics.ws_events_sent.inc()
    except Exception:
        await _close(ws, 1012)


def _is_connected(app_name: str | None) -> bool:
    return any(getattr(ws.state, "user", ("",))[0] == app_name for ws in streams)


async def deliver(text: str):
    event = json.loads(text)
    args = None
    if event["scope"] == "CASE" or event.get("type") == "case.replied":
        if event["scope"] != "CASE" or event.get("type") != "case.replied" or event.get("data") != {}:
            return
        if event.get("state_version") is not None or not event.get("event_id"):
            return
        args = (event["scope_id"], event["event_id"])
        text = json.dumps({k: event[k] for k in ("event_id", "type", "occurred_at", "scope", "scope_id", "state_version", "data") if k in event})
    app_name, query = READERS.get(event["scope"], (None, None))
    if not _is_connected(app_name):
        return
    async with db.connection() as conn:
        rows = await (await conn.execute(query, args or (event["scope_id"],))).fetchall()
    users = {(app_name, user_id) for user_id, in rows}
    await asyncio.gather(*[_send(ws, text) for ws in list(streams) if getattr(ws.state, "user", None) in users])


async def deliver_with_retry(text: str):
    for left in (2, 1, 0):
        try:
            return await deliver(text)
        except Exception:
            if not left:
                raise
            log.exception("이벤트를 보내지 못해 다시 시도함")
            await asyncio.sleep(DELIVER_RETRY_SECONDS)


async def deliver_location(text: str):
    if not _is_connected("customer"):
        return
    saved = json.loads(text)
    cached = await presence.read_cached(r, saved["shift_id"], saved["seq"], datetime.fromisoformat(saved["recorded_at"]))
    async with db.connection() as conn:
        messages = await recipients.location_messages(conn, saved["shift_id"], saved["seq"])
    event = {"event_id": f"evt_{uuid.uuid4().hex}", "type": LOCATION_UPDATED, "occurred_at": utc_z(), "scope": "TRIP", "state_version": None}
    texts = {("customer", member_id): json.dumps({**event, "scope_id": data["trip_id"], "data": {
        **data, "recorded_at": utc_z(data["recorded_at"]), "heading_degrees": cached and cached["heading_degrees"]}})
        for member_id, data in messages}
    await asyncio.gather(*[_send(ws, texts[user]) for ws in list(streams) if (user := getattr(ws.state, "user", None)) in texts])


async def relay_locations():
    while True:
        try:
            async with get_redis().pubsub() as ps:
                await ps.subscribe(LOCATIONS)
                async for msg in ps.listen():
                    if msg["type"] == "message":
                        await deliver_location(msg["data"])
        except Exception as e:
            log.warning("기사 위치를 전달하지 못함: %s", type(e).__name__)
        await asyncio.sleep(RETRY_SECONDS)


async def relay():
    global subscribed
    while True:
        try:
            await _relay()
        except Exception:
            log.exception("Redis 구독이 끊겨 다시 연결함")
        subscribed = False
        await asyncio.gather(*[_close(ws, 1012) for ws in list(streams)])
        await asyncio.sleep(RETRY_SECONDS)


async def _relay():
    global subscribed
    async with get_redis().pubsub() as ps:
        await ps.subscribe(EVENTS, REVOKED, STREAM_EVENTS)
        subscribed = True
        async for msg in ps.listen():
            if msg["type"] != "message":
                continue
            if msg["channel"] == REVOKED:
                await close_session(msg["data"])
                continue
            if msg["channel"] == STREAM_EVENTS:
                await deliver_with_retry(msg["data"])
                continue
            await asyncio.gather(*[_send(ws, msg["data"]) for ws in list(clients)])


@asynccontextmanager
async def lifespan(app):
    global relay_task, location_task
    await db.open()
    relay_task = asyncio.create_task(relay())
    location_task = asyncio.create_task(relay_locations())
    yield
    relay_task.cancel()
    location_task.cancel()
    # 파드가 내려갈 때 앱이 다른 파드로 다시 붙게 알린다 (1012 = 서비스 재시작)
    await asyncio.gather(*[_close(ws, 1012) for ws in [*clients, *streams]])
    await db.close()


app = FastAPI(title="nmm realtime", lifespan=lifespan)
app.add_api_route("/metrics", metrics.endpoint, include_in_schema=False)
metrics.ws_connections.set_function(lambda: len(clients) + len(streams))


@app.get("/ws-health")  # ALB가 /ws* 만 realtime으로 보낸다
async def health():
    if relay_task is None or relay_task.done() or not subscribed:
        raise HTTPException(503, "Redis 구독이 끊겼어요")
    return {"ok": True, "clients": len(clients) + len(streams)}


async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    clients.add(ws)
    try:
        while True:
            await ws.receive_text()  # 앱이 보내는 ping. ALB 연결 유지 시간 안에 계속 와야 한다
    except WebSocketDisconnect:
        clients.discard(ws)


if os.getenv("TEST_ROUTES") == "1":
    app.add_api_websocket_route("/ws", ws_endpoint)


async def _open_shift(driver_id: str) -> str | None:
    """못 읽어도 연결과 이벤트 전달은 유지한다. 이 연결의 위치만 받지 않는다."""
    try:
        async with db.connection() as conn:
            return await presence.open_shift_id(conn, driver_id)
    except Exception as e:
        log.warning("기사의 근무를 읽지 못함: %s", type(e).__name__)
        return None


async def _report_location(text: str, context: dict):
    """위치 보고가 아닌 메시지(ping 등)는 그대로 흘린다. 답을 보내지 않고, 실패해도 연결을 끊지 않는다."""
    try:
        message = json.loads(text)
    except (ValueError, RecursionError):
        return
    if not isinstance(message, dict) or message.get("type") != LOCATION_REPORT:
        return
    try:
        if await presence.receive(db, r, message.get("data"), **context):
            data = message["data"]
            await r.publish(LOCATIONS, json.dumps({"shift_id": context["shift_id"], "seq": data["seq"], "recorded_at": data["recorded_at"]}))
    except Exception as e:  # 오류 글에 좌표가 들 수 있어 종류만 남긴다
        log.warning("위치를 저장하거나 알리지 못함: %s", type(e).__name__)


async def stream(ws: WebSocket, app_name: str):
    """앱별 연결. 토큰은 주소에 넣으면 로그에 남으므로 첫 메시지로 받는다 (실시간 통신 명세서 2.2)."""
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
    if not subscribed:
        return await _close(ws, 1012)
    streams[ws] = claims["sid"]
    try:
        await check_session(app_name, claims["sub"], claims["sid"])
        # 근무는 연결할 때 한 번 정한다. 근무를 새로 열면 다시 인증한 연결에서만 위치를 받는다
        shift_id = None
        if app_name == "driver":
            async with asyncio.timeout(claims["exp"] - datetime.now(timezone.utc).timestamp()):
                shift_id = await _open_shift(claims["sub"])
                await check_session(app_name, claims["sub"], claims["sid"])  # 읽는 동안 철회됐을 수 있다
        if ws not in streams:
            return
        # 여기부터 이벤트를 받는다. auth.ok를 보내기 전에 다른 일을 기다리지 않는다
        ws.state.user = (app_name, claims["sub"])
        context = shift_id and {"driver_id": claims["sub"], "session_id": claims["sid"], "shift_id": shift_id}
        await ws.send_json({"type": "auth.ok", "data": {"connection_id": f"conn_{uuid.uuid4().hex}", "server_time": utc_z()}})
        async with asyncio.timeout(claims["exp"] - datetime.now(timezone.utc).timestamp()):
            while True:
                text = await ws.receive_text()
                if context and ws in streams:  # 세션이 철회되면 streams에서 빠진다
                    await _report_location(text, context)
    except (ApiError, TimeoutError):
        if ws in streams:
            await ws.close(code=4401)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        streams.pop(ws, None)


@app.websocket("/api/v1/customer/stream")  # ALB가 이 두 주소를 realtime으로 보낸다
async def customer_stream(ws: WebSocket):
    await stream(ws, "customer")


@app.websocket("/api/v1/driver/stream")
async def driver_stream(ws: WebSocket):
    await stream(ws, "driver")
