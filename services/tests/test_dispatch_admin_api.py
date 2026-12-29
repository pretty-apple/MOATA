import os
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_dispatch_driver_api import reply  # noqa: F401
from test_dispatch_pipeline import connect, to_asked, w  # noqa: F401
from test_dispatch_store import dsn  # noqa: F401

from core import auth, http, permissions
from core.auth import create_token
from dispatch import admin_api, driver_api

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


@pytest.fixture
def client(w, connect, monkeypatch):  # noqa: F811
    for module in (auth, permissions, admin_api, driver_api):
        monkeypatch.setattr(module, "db", SimpleNamespace(connection=connect))
    app = FastAPI()
    http.install(app)
    app.include_router(admin_api.router)
    app.include_router(driver_api.router)
    with TestClient(app, raise_server_exceptions=False) as http_client:
        yield http_client


def operator(w, role="ADMIN"):  # noqa: F811
    op = w.sql("insert into operators (auth_subject, password_hash, display_name, role) values (%s, 'x', '운영', %s) returning operator_id",
               f"op-{role}", role)[0][0]

    session = w.sql("insert into admin_sessions (operator_id, role, expires_at) values (%s, %s, now() + interval '1 hour')"
                    " returning admin_session_id", op, role)[0][0]
    return create_token("admin", op, session, timedelta(hours=1))[0]


def get(client, token, path, status=200, error=None):
    res = client.get("/api/v1/admin" + path, headers={"Authorization": f"Bearer {token}"})
    body = res.json()
    assert (res.status_code, body["error"]) == (status, error), body
    return body["data"]


def test_operator_follows_a_call_to_its_trip(client, w, connect):  # noqa: F811
    to_asked(w, connect)
    trip = reply(client, w)["trip_id"]
    token = operator(w)
    listed = get(client, token, "/calls?keyword=C-1042")
    assert [c["call_id"] for c in listed["items"]] == ["C-1042"]
    detail = get(client, token, "/calls/C-1042")
    assert detail["trip"]["trip_id"] == trip and detail["attempts"][0]["decision"] == "ACCEPTED"
    for path in ("/calls/C-1042/dispatch-events", "/calls/C-1042/events", f"/trips/{trip}/events"):
        assert get(client, token, path)["items"], path
    assert "pin" not in str(detail).lower()


def test_missing_and_wrong_requests(client, w):  # noqa: F811
    token = operator(w)
    get(client, token, "/calls/none", 404, "CALL_NOT_FOUND")
    get(client, token, "/trips/none/events", 404, "TRIP_NOT_FOUND")
    get(client, token, "/calls?size=101", 400, "INVALID_REQUEST")
    assert client.get("/api/v1/admin/calls").status_code == 401


def test_permission_is_required(client, w, monkeypatch):  # noqa: F811
    monkeypatch.setitem(permissions.PERMISSIONS, "CUSTOMER_SUPPORT", [])
    get(client, operator(w, "CUSTOMER_SUPPORT"), "/calls", 403, "PERMISSION_DENIED")
