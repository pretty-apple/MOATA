import asyncio
import os
import uuid
from types import SimpleNamespace

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_dispatch_driver_api import reply  # noqa: F401
from test_dispatch_pipeline import connect, to_asked, w  # noqa: F401
from test_dispatch_store import dsn  # noqa: F401

from accounts import sessions
from core import auth, http
from dispatch import cancel, driver_api
from dispatch import router as customer_api

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


@pytest.fixture
def client(w, connect, monkeypatch):  # noqa: F811
    for module in (auth, cancel, customer_api, driver_api):
        monkeypatch.setattr(module, "db", SimpleNamespace(connection=connect))
    app = FastAPI()
    http.install(app)
    app.include_router(customer_api.router)
    app.include_router(driver_api.router)
    with TestClient(app, raise_server_exceptions=False) as http_client:
        yield http_client


def token(w, person):  # noqa: F811
    async def open_one():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            return await sessions.open_session(conn, "customer", w.member(person))
    return asyncio.run(open_one())["access_token"]


def ask(client, w, person, method, path, status=200, error=None, **kw):  # noqa: F811
    headers = {"Authorization": f"Bearer {token(w, person)}", **kw.pop("headers", {})}
    res = client.request(method, "/api/v1/customer" + path, headers=headers, **kw)
    body = res.json()
    assert (res.status_code, body["error"]) == (status, error), body
    return body["data"]


def test_assignment_after_accept(client, w, connect):  # noqa: F811
    to_asked(w, connect)
    ask(client, w, "P1", "GET", "/calls/C-1042/assignment", 409, "ASSIGNMENT_NOT_READY")
    trip = reply(client, w)["trip_id"]
    mine = ask(client, w, "P1", "GET", "/calls/C-1042/assignment")
    assert (mine["trip_id"], mine["call_status"], mine["trip_status"]) == (trip, "CONFIRMED", "ASSIGNED")
    assert mine["pickup"]["pickup_zone_id"] and mine["stops"] and mine["state_version"]
    other = ask(client, w, "P3", "GET", "/calls/C-1043/assignment")
    assert mine["party_pin"] != other["party_pin"]
    ask(client, w, "P1", "GET", "/calls/C-1043/assignment", 403, "NOT_CALL_MEMBER")
    ask(client, w, "P1", "GET", "/calls/none/assignment", 404, "CALL_NOT_FOUND")


def test_estimate_matches_what_cancel_accepts(client, w, connect):  # noqa: F811
    to_asked(w, connect)
    trip = reply(client, w)["trip_id"]
    before = w.count("trip_events")
    found = ask(client, w, "P2", "GET", "/calls/C-1042/cancellation-estimate")
    assert found["trip_id"] == trip and w.count("trip_events") == before
    body = {"reason": "CHANGE_OF_PLAN", "confirmed_fee_krw": found["fee_krw"], "trip_id": found["trip_id"]}
    done = ask(client, w, "P2", "POST", "/calls/C-1042/cancellations", json=body, headers={"Idempotency-Key": str(uuid.uuid4())})
    assert done["fee_krw"] == found["fee_krw"]
    ask(client, w, "P2", "GET", "/calls/C-1042/cancellation-estimate", 409, "CALL_NOT_CANCELABLE")


