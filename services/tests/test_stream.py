"""앱별 WebSocket의 연결 순서와 종료 코드 (노션 실시간 통신 명세서 2.2, 2.3)."""
import asyncio
import time
from datetime import timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import realtime
from core.auth import create_access_token, create_token
from core.http import ApiError


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "test-secret-test-secret-test-secret")
    monkeypatch.setattr(realtime, "AUTH_SECONDS", 0.3)
    monkeypatch.setattr(realtime, "subscribed", True)

    async def check(app, user_id, sid):
        if sid == "ses_closed":
            raise ApiError(401, "UNAUTHORIZED", "")
    monkeypatch.setattr(realtime, "check_session", check)

    class NoDb:
        async def open(self): pass
        async def close(self): pass
    monkeypatch.setattr(realtime, "db", NoDb())
    return TestClient(realtime.app)


def auth(app, sid="ses_1"):
    return {"type": "auth", "data": {"access_token": create_access_token(app, "id_1", sid)[0]}}


def close_code(ws):
    with pytest.raises(WebSocketDisconnect) as e:
        ws.receive_json()
    return e.value.code


@pytest.mark.parametrize("app", ["customer", "driver"])
def test_auth_ok(client, app):
    with client.websocket_connect(f"/api/v1/{app}/stream") as ws:
        ws.send_json(auth(app))
        msg = ws.receive_json()
        assert msg["type"] == "auth.ok"
        assert msg["data"]["connection_id"].startswith("conn_") and msg["data"]["server_time"].endswith("Z")
        assert len(realtime.streams) == 1 and not realtime.clients  # 옛 /ws의 전체 방송을 받지 않는다
    assert not realtime.streams


@pytest.mark.parametrize("first", [
    auth_msg for auth_msg in (
        {"type": "auth", "data": {"access_token": "abc"}}, {"type": "auth", "data": {"access_token": None}},
        {"type": "auth"}, {"type": "subscribe", "data": {}}, [], "x")])
def test_bad_first_message(client, first):
    with client.websocket_connect("/api/v1/customer/stream") as ws:
        ws.send_json(first)
        assert close_code(ws) == 4401


def test_not_json(client):
    with client.websocket_connect("/api/v1/customer/stream") as ws:
        ws.send_text("{")
        assert close_code(ws) == 4401


def test_other_apps_token(client):
    with client.websocket_connect("/api/v1/driver/stream") as ws:
        ws.send_json(auth("customer"))
        assert close_code(ws) == 4401


def test_no_auth_in_time(client):
    with client.websocket_connect("/api/v1/customer/stream") as ws:
        assert close_code(ws) == 4408


def test_closed_session(client):
    with client.websocket_connect("/api/v1/customer/stream") as ws:
        ws.send_json(auth("customer", "ses_closed"))
        assert close_code(ws) == 4401


def test_closes_when_token_expires(client):
    token, _ = create_token("customer", "id_1", "ses_1", timedelta(seconds=2))
    with client.websocket_connect("/api/v1/customer/stream") as ws:
        ws.send_json({"type": "auth", "data": {"access_token": token}})
        assert ws.receive_json()["type"] == "auth.ok"
        assert close_code(ws) == 4401


def test_logout_closes_only_that_session(client):
    with client:
        with client.websocket_connect("/api/v1/customer/stream") as a, client.websocket_connect("/api/v1/customer/stream") as b:
            for ws, sid in ((a, "ses_a"), (b, "ses_b")):
                ws.send_json(auth("customer", sid))
                assert ws.receive_json()["type"] == "auth.ok"
            client.portal.call(realtime.close_session, "ses_a")
            assert close_code(a) == 4401
            assert list(realtime.streams.values()) == ["ses_b"]


def test_relay_reconnects(monkeypatch):
    import asyncio
    calls, closed = [], []

    class Broken:
        def pubsub(self):
            calls.append(1)
            raise ConnectionError()

    class Socket:
        async def close(self, code): closed.append(code)
    monkeypatch.setattr(realtime, "get_redis", Broken)
    monkeypatch.setattr(realtime, "RETRY_SECONDS", 0.01)
    monkeypatch.setattr(realtime, "streams", {Socket(): "ses_1"})

    async def run():
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.2):
                await realtime.relay()
        with pytest.raises(HTTPException):
            await realtime.health()
    asyncio.run(run())
    assert len(calls) > 1 and closed == [1012]


def test_short_database_error_keeps_the_event(monkeypatch):
    import asyncio
    tries = []

    async def deliver(text):
        tries.append(text)
        if len(tries) < 3:
            raise OSError
    monkeypatch.setattr(realtime, "deliver", deliver)
    monkeypatch.setattr(realtime, "DELIVER_RETRY_SECONDS", 0, raising=False)
    asyncio.run(realtime.deliver_with_retry("event"))
    assert tries == ["event"] * 3


@pytest.fixture
def locations(monkeypatch):
    """근무를 가진 기사와 저장을 대신하는 자리. (저장 요청 목록, 근무)를 준다."""
    got, shift = [], {"id": "shf_1"}

    async def open_shift(driver_id):
        return shift["id"]

    async def receive(pool, cache, data, **context):
        if data == "fail":
            raise TimeoutError("37.5")
        got.append((data, context))
    monkeypatch.setattr(realtime, "_open_shift", open_shift)
    monkeypatch.setattr(realtime.presence, "receive", receive)
    return got, shift


def report(data):
    return {"type": "driver.location.report", "data": data}


def settle(ws):
    """닫고 서버가 연결을 정리할 때까지 기다린다. 그 전에 보낸 메시지는 모두 처리된 뒤다."""
    ws.close()
    deadline = time.monotonic() + 5
    while (realtime.streams or realtime.clients) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not realtime.streams and not realtime.clients


def test_driver_location_is_bound_to_the_shift_at_auth(client, locations):
    got, shift = locations
    with client.websocket_connect("/api/v1/driver/stream") as ws:
        ws.send_json(auth("driver"))
        assert ws.receive_json()["type"] == "auth.ok"
        shift["id"] = "shf_2"
        for sent in ("ping", "[1]", '{"type": "ping"}'):
            ws.send_text(sent)
        ws.send_json(report("fail"))  # 저장 실패에도 연결은 유지한다
        ws.send_json(report({"seq": 1, "shift_id": "shf_9"}))
        settle(ws)
    assert got == [({"seq": 1, "shift_id": "shf_9"}, {"driver_id": "id_1", "session_id": "ses_1", "shift_id": "shf_1"})]


@pytest.mark.parametrize("app, path, shift_id", [("customer", "/api/v1/customer/stream", "shf_1"), ("driver", "/api/v1/driver/stream", None)])
def test_no_location_without_a_driver_shift(client, locations, app, path, shift_id):
    got, shift = locations
    shift["id"] = shift_id
    with client.websocket_connect(path) as ws:
        ws.send_json(auth(app))
        ws.receive_json()
        ws.send_json(report({"seq": 1}))
        settle(ws)
    assert got == []


@pytest.mark.parametrize("path", ["/ws"])
def test_old_address_takes_no_location(client, locations, path):
    with client.websocket_connect(path) as ws:
        ws.send_json(report({"seq": 1}))
        settle(ws)
    assert locations[0] == []


def test_no_location_from_a_closed_session(client, locations):
    with client.websocket_connect("/api/v1/driver/stream") as ws:
        ws.send_json(auth("driver", "ses_closed"))
        assert close_code(ws) == 4401
    assert locations[0] == []


def test_no_event_target_before_auth_ok(client, locations, monkeypatch):
    seen = []

    async def slow(driver_id):
        await asyncio.sleep(0.05)
        seen.extend(getattr(ws.state, "user", None) for ws in realtime.streams)
        return "shf_1"
    monkeypatch.setattr(realtime, "_open_shift", slow)
    with client.websocket_connect("/api/v1/driver/stream") as ws:
        ws.send_json(auth("driver"))
        assert ws.receive_json()["type"] == "auth.ok"
        settle(ws)
    assert seen == [None]


def test_session_closed_during_the_shift_lookup(client, locations, monkeypatch):
    closed = []

    async def check(app, user_id, sid):
        if closed:
            raise ApiError(401, "UNAUTHORIZED", "")

    async def lookup(driver_id):
        closed.append(True)
        return "shf_1"
    monkeypatch.setattr(realtime, "check_session", check)
    monkeypatch.setattr(realtime, "_open_shift", lookup)
    with client.websocket_connect("/api/v1/driver/stream") as ws:
        ws.send_json(auth("driver"))
        assert close_code(ws) == 4401


def test_token_expires_during_the_shift_lookup(client, locations, monkeypatch):
    async def lookup(driver_id):
        await asyncio.sleep(3)
        return "shf_1"
    monkeypatch.setattr(realtime, "_open_shift", lookup)
    token = create_token("driver", "id_1", "ses_1", timedelta(seconds=2))[0]
    with client.websocket_connect("/api/v1/driver/stream") as ws:
        ws.send_json({"type": "auth", "data": {"access_token": token}})
        assert close_code(ws) == 4401


def test_no_auth_ok_while_redis_is_down(client, monkeypatch):
    monkeypatch.setattr(realtime, "subscribed", False)
    with client.websocket_connect("/api/v1/customer/stream") as ws:
        ws.send_json(auth("customer"))
        assert close_code(ws) == 1012
    assert not realtime.streams


def test_stuck_old_client_does_not_block_streams(monkeypatch):
    import asyncio
    sent, delivered = [], []

    class Stuck:
        async def send_text(self, text): await asyncio.sleep(60)
        async def close(self, code): await asyncio.sleep(60)

    class Healthy:
        async def send_text(self, text): sent.append(text)

    class PubSub:
        async def __aenter__(self): return self
        async def __aexit__(self, *_): pass
        async def subscribe(self, *_): pass

        async def listen(self):
            yield {"type": "message", "channel": realtime.EVENTS, "data": "old"}
            yield {"type": "message", "channel": realtime.STREAM_EVENTS, "data": "new"}

    class Redis:
        def pubsub(self): return PubSub()

    async def deliver(text): delivered.append(text)
    stuck, healthy = Stuck(), Healthy()
    monkeypatch.setattr(realtime, "clients", {stuck, healthy})
    monkeypatch.setattr(realtime, "get_redis", Redis)
    monkeypatch.setattr(realtime, "deliver", deliver)
    monkeypatch.setattr(realtime, "subscribed", False)
    monkeypatch.setattr(realtime, "SEND_SECONDS", 0.05)
    asyncio.run(asyncio.wait_for(realtime._relay(), 3))
    assert (sent, delivered, realtime.clients) == (["old"], ["new"], {healthy})


def test_stuck_clients_do_not_hold_up_closing(monkeypatch):
    import asyncio
    closed = []

    class Stuck:
        async def close(self, code): await asyncio.sleep(60)

    class Healthy:
        async def close(self, code): closed.append(code)
    monkeypatch.setattr(realtime, "streams", {**{Stuck(): "ses_a" for _ in range(5)}, Healthy(): "ses_a"})
    asyncio.run(asyncio.wait_for(realtime.close_session("ses_a"), 3))
    assert (closed, realtime.streams) == ([4401], {})
