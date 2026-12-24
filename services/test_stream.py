"""앱별 WebSocket의 연결 순서와 종료 코드 (노션 실시간 통신 명세서 2.2, 2.3)."""
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import realtime
from core.auth import create_access_token


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "test-secret-test-secret-test-secret")
    monkeypatch.setattr(realtime, "AUTH_SECONDS", 0.3)
    return TestClient(realtime.app)


def auth(app):
    return {"type": "auth", "data": {"access_token": create_access_token(app, "id_1")[0]}}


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
