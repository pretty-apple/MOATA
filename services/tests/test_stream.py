"""앱별 WebSocket의 연결 순서와 종료 코드 (노션 실시간 통신 명세서 2.2, 2.3)."""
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

    async def check(app, user_id, sid):  # 세션 확인은 test_accounts.py에서 실제 DB로 본다
        if sid == "ses_closed":
            raise ApiError(401, "UNAUTHORIZED", "")
    monkeypatch.setattr(realtime, "check_session", check)

    class NoDb:  # 여기 테스트는 DB를 쓰지 않는다. 진짜 풀은 한 번 닫으면 다시 못 연다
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
    with client:  # 두 연결이 같은 이벤트 루프를 쓰게 한다
        with client.websocket_connect("/api/v1/customer/stream") as a, client.websocket_connect("/api/v1/customer/stream") as b:
            for ws, sid in ((a, "ses_a"), (b, "ses_b")):
                ws.send_json(auth("customer", sid))
                assert ws.receive_json()["type"] == "auth.ok"
            client.portal.call(realtime.close_session, "ses_a")
            assert close_code(a) == 4401
            assert list(realtime.streams.values()) == ["ses_b"]


def test_relay_reconnects(monkeypatch):
    """Redis가 끊기면 연결을 닫아 앱이 다시 붙게 하고(그사이 놓친 알림이 있다), 다시 구독한다."""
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
        with pytest.raises(HTTPException):  # 구독하지 못하는 동안은 새 연결을 받지 않는다
            await realtime.health()
    asyncio.run(run())
    assert len(calls) > 1 and closed == [1012]
