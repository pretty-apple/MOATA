import asyncio
import os
import uuid
from types import SimpleNamespace

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_dispatch_pipeline import connect, to_asked, w  # noqa: F401
from test_dispatch_store import dsn  # noqa: F401

from accounts import sessions
from core import auth, http
from dispatch import cancel, driver_api, driver_trip

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
PLACE = {"lat": 37.5, "lng": 127.0, "accuracy_meters": 8}


@pytest.fixture
def client(w, connect, monkeypatch):  # noqa: F811
    for module in (auth, cancel, driver_api, driver_trip):
        monkeypatch.setattr(module, "db", SimpleNamespace(connection=connect))
    app = FastAPI()
    http.install(app)
    app.include_router(driver_api.router)
    app.include_router(driver_trip.router)
    with TestClient(app, raise_server_exceptions=False) as http_client:
        yield http_client


def token(w, driver="D-V1"):  # noqa: F811
    async def open_one():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            return await sessions.open_session(conn, "driver", driver)
    return asyncio.run(open_one())["access_token"]


def call(client, w, method, path, status=200, error=None, driver="D-V1", key=None, **kw):  # noqa: F811
    headers = {"Authorization": f"Bearer {token(w, driver)}", **({"Idempotency-Key": str(key)} if key else {})}
    res = client.request(method, "/api/v1/driver" + path, headers=headers, **kw)
    body = res.json()
    assert (res.status_code, body["error"]) == (status, error), body
    return body["data"]


def reply(client, w, key=None, status=200, error=None, driver="D-V1", **body):  # noqa: F811
    body = {"version": 1, "attempt_no": 1, "decision": "ACCEPTED", **body}
    return call(client, w, "POST", f"/dispatch-proposals/{w.pid()}/responses", status, error, driver, key or uuid.uuid4(), json=body)


def test_without_a_token_nothing_is_shown(client):
    for method, path in (("GET", "/auth/me"), ("GET", "/dispatch/current"), ("POST", "/shifts")):
        assert client.request(method, "/api/v1/driver" + path, json=PLACE).status_code == 401


def test_me_start_and_end(client, w):  # noqa: F811
    me = call(client, w, "GET", "/auth/me")
    shift = me["shift"]["shift_id"]
    assert me["driver_id"] == "D-V1" and call(client, w, "POST", "/shifts", json=PLACE)["shift_id"] == shift
    key = uuid.uuid4()
    ended = call(client, w, "POST", "/shifts/current/end", key=key, json={"shift_id": shift})
    assert ended["duty_status"] == "OFFLINE"
    assert call(client, w, "POST", "/shifts/current/end", key=key, json={"shift_id": shift}) == ended
    now = call(client, w, "GET", "/dispatch/current")
    assert (now["duty_status"], now["shift_id"], now["pending_request"], now["trip"]) == ("OFFLINE", None, None, None)
    new = call(client, w, "POST", "/shifts", json=PLACE)["shift_id"]
    assert new != shift
    call(client, w, "POST", "/shifts/current/end", 409, "SHIFT_NOT_ACTIVE", key=uuid.uuid4(), json={"shift_id": shift})


@pytest.mark.parametrize("body", [{}, {"lat": 91, "lng": 0, "accuracy_meters": 1}, {"lat": 0, "lng": 0}])
def test_start_needs_a_whole_location(client, w, body):  # noqa: F811
    call(client, w, "POST", "/shifts", 400, "INVALID_REQUEST", json=body)


def test_request_then_accept_then_trip(client, w, connect):  # noqa: F811
    to_asked(w, connect)
    pending = call(client, w, "GET", "/dispatch/current")["pending_request"]
    assert pending["can_respond"] and pending["proposal_id"] == w.pid()
    key = uuid.uuid4()
    done = reply(client, w, key)
    assert (done["result"], done["decision"], done["duty_status"]) == ("CONFIRMED", "ACCEPTED", "ASSIGNED") and done["state_version"]
    assert reply(client, w, key) == done
    now = call(client, w, "GET", "/dispatch/current")
    trip = now["trip"]
    assert (trip["trip_id"], trip["trip_status"], now["pending_request"]) == (done["trip_id"], "ASSIGNED", None)
    assert [p["call_id"] for p in trip["parties"]] == ["C-1042", "C-1043"] and trip["stops"][0]["kind"] == "PICKUP"
    assert "pin" not in str(now).lower()
    assert {s["name"] for s in trip["stops"] if s["kind"] == "DROPOFF"} == {"하차 지점"}
    shift = call(client, w, "GET", "/auth/me")["shift"]["shift_id"]
    call(client, w, "POST", "/shifts/current/end", 409, "ACTIVE_TRIP_EXISTS", key=uuid.uuid4(), json={"shift_id": shift})


def test_trip_counts_everyone_on_a_solo_call(client, w, connect):  # noqa: F811
    to_asked(w, connect)
    reply(client, w)

    def counts():
        parties = call(client, w, "GET", "/dispatch/current")["trip"]["parties"]
        return {p["call_id"]: (p["passenger_count"], len(p["passengers"])) for p in parties}
    before = counts()
    assert all(count == listed for count, listed in before.values()) and before["C-1043"] == (1, 1)
    w.sql("update calls set mode = 'SOLO' where call_id = 'C-1043'")
    w.sql("update call_conditions set headcount = 3 where call_id = 'C-1043'")
    assert counts() == {**before, "C-1043": (3, 1)}


def test_decline_and_others_are_refused(client, w, connect):  # noqa: F811
    w.driver("V2", zone="B", phase="WAITING", arrived="13:01:00")
    to_asked(w, connect)
    first = w.one("select driver_id from driver_requests")
    other = "D-V2" if first == "D-V1" else "D-V1"
    reply(client, w, status=403, error="NOT_REQUESTED_DRIVER", driver=other)
    done = reply(client, w, driver=first, decision="DECLINED", decline_reason="UNAVAILABLE")
    assert done["attempt_status"] == "DECLINED"
    reply(client, w, status=409, error="DECISION_CONFLICT", driver=first)


def test_preferences_change_only_what_was_sent(client, w):  # noqa: F811
    w.driver("V2", zone="B", phase="WAITING", arrived="13:01:00")
    path, pool, notify = "/me/dispatch-preferences", "is_pool_dispatch_enabled", "is_dispatch_notification_enabled"
    off = call(client, w, "PATCH", path, json={pool: False})
    assert (off[pool], off[notify]) == (False, True)
    assert call(client, w, "PATCH", path, json={pool: False}) == off == call(client, w, "GET", path)
    quiet = call(client, w, "PATCH", path, json={notify: False})
    assert (quiet[pool], quiet[notify]) == (False, False)
    assert call(client, w, "GET", path, driver="D-V2")[pool] is True
    for bad in ({}, {pool: "no"}, {pool: None}, {notify: 1}, {pool: True, "other": 1}):
        call(client, w, "PATCH", path, 400, "INVALID_REQUEST", json=bad)


@pytest.mark.parametrize("lat", [True, "37.5", 10**400])
def test_location_must_be_numbers(client, w, lat):  # noqa: F811
    call(client, w, "POST", "/shifts", 400, "INVALID_REQUEST", json={**PLACE, "lat": lat})


def test_start_replays_only_the_same_request_when_keyed(client, w):  # noqa: F811
    key = uuid.uuid4()
    first = call(client, w, "POST", "/shifts", key=key, json=PLACE)
    assert call(client, w, "POST", "/shifts", key=key, json=PLACE) == first
    call(client, w, "POST", "/shifts", 409, "IDEMPOTENCY_KEY_REUSED", key=key, json={**PLACE, "lat": 37.6})


def assigned(client, w, connect):  # noqa: F811
    to_asked(w, connect)
    trip = reply(client, w)["trip_id"]
    version = call(client, w, "GET", f"/trips/{trip}")["state_version"]
    assert call(client, w, "GET", "/dispatch/current")["trip"]["state_version"] == version
    return trip, version


@pytest.mark.parametrize("reason, duty, status", [("CANNOT_ARRIVE_ON_TIME", "ONLINE", "REQUESTED"),
                                                  ("VEHICLE_BREAKDOWN", "OFFLINE", "UNMATCHED")])
def test_driver_cancels_before_departure(client, w, connect, reason, duty, status):  # noqa: F811
    trip, version = assigned(client, w, connect)
    path, key, body = f"/trips/{trip}/cancellation", uuid.uuid4(), {"state_version": version, "reason": reason}
    done = call(client, w, "POST", path, key=key, json=body)
    assert (done["status"], done["duty_status"], done["is_auto_rematching"]) == ("CANCELED", duty, False)
    assert call(client, w, "POST", path, key=key, json=body) == done
    assert [r[0] for r in w.sql("select status from calls order by call_id")] == [status, status]
    assert w.count("trips", "status = 'ASSIGNED'") == w.count("reservations", "status <> 'RELEASED'") == 0
    assert w.count("trip_parties", "left_at is null") == 0


def test_driver_cancel_is_refused_without_change(client, w, connect):  # noqa: F811
    w.driver("V2", zone="B", phase="WAITING", arrived="13:01:00")
    trip, version = assigned(client, w, connect)
    mine = w.one("select s.driver_id from trips t join shifts s using (shift_id)")
    other = "D-V2" if mine == "D-V1" else "D-V1"
    path = f"/trips/{trip}/cancellation"
    for driver, status, error, sent in ((other, 403, "NOT_ASSIGNED_DRIVER", version), (mine, 409, "STATE_VERSION_CONFLICT", version + 1)):
        call(client, w, "POST", path, status, error, driver, uuid.uuid4(), json={"state_version": sent, "reason": "ETC"})
    assert w.count("trips", "status = 'ASSIGNED'") == 1


def test_waiting_after_driver_cancel_ends_once_at_the_limit(client, w, connect):  # noqa: F811
    trip, version = assigned(client, w, connect)
    call(client, w, "POST", f"/trips/{trip}/cancellation", key=uuid.uuid4(), json={"state_version": version, "reason": "ETC"})

    async def clean():
        async with connect() as conn:
            return await cancel.close_expired_waiting(conn)
    assert asyncio.run(clean()) == 0
    w.sql("update calls set wait_limit_at = clock_timestamp() - interval '1 second'")
    assert (asyncio.run(clean()), asyncio.run(clean())) == (2, 0)
    assert [r[0] for r in w.sql("select status from calls order by call_id")] == ["UNMATCHED", "UNMATCHED"]
