import asyncio
import json
import os
from types import SimpleNamespace

import pytest
from test_dispatch_presence import Pool, report
from test_dispatch_views import confirm, dsn, w  # noqa: F401

import realtime
from core import auth
from core.redis import LOCATIONS, get_redis

needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
needs_redis = pytest.mark.skipif(not os.getenv("REDIS_URL"), reason="Redis 없음")


class Socket:
    def __init__(self, app, user_id):
        self.state, self.got = SimpleNamespace(user=(app, user_id)), []

    async def send_text(self, text):
        self.got.append(json.loads(text))


class Cache:
    def __init__(self, found=None):
        self.found = found

    async def hgetall(self, key):
        if self.found is None:
            raise ConnectionError("down")
        return self.found


PEOPLE = [("customer", "M-P1"), ("customer", "M-P2"), ("customer", "M-P3"), ("customer", "M-OUT"), ("driver", "M-P1"), ("driver", "D-V1")]


def measured_at(w):  # noqa: F811
    return w.sql("select recorded_at from dispatch_presence where shift_id = 'S-V1'")[0][0].isoformat()


def deliver(w, monkeypatch, seq=1, cache=None, shift="S-V1"):  # noqa: F811
    sockets = {who: Socket(*who) for who in PEOPLE}
    monkeypatch.setattr(realtime, "db", Pool(w))
    monkeypatch.setattr(realtime, "r", cache or Cache())
    monkeypatch.setattr(realtime, "streams", {ws: "ses" for ws in sockets.values()})
    asyncio.run(realtime.deliver_location(json.dumps({"shift_id": shift, "seq": seq, "recorded_at": measured_at(w)})))
    return {who: ws.got for who, ws in sockets.items() if ws.got}


@needs_db
def test_both_parties_get_it_and_nobody_else(w, monkeypatch):  # noqa: F811
    trip = confirm(w)
    got = deliver(w, monkeypatch)
    assert set(got) == {("customer", "M-P1"), ("customer", "M-P2"), ("customer", "M-P3")}
    event, = got["customer", "M-P1"]
    assert set(event) == {"event_id", "type", "occurred_at", "scope", "scope_id", "state_version", "data"}
    assert (event["type"], event["scope"], event["scope_id"], event["state_version"]) == ("driver.location.updated", "TRIP", trip, None)
    assert set(event["data"]) == {"trip_id", "seq", "recorded_at", "lat", "lng", "heading_degrees", "eta_seconds"}
    assert event["data"]["recorded_at"].endswith("Z") and event["data"]["heading_degrees"] is None


@needs_db
@pytest.mark.parametrize("change, left", [
    ("update trip_passengers set status = 'ALIGHTED' where participant_id = 'P1'", ["M-P2", "M-P3"]),
    ("update trip_passengers set status = 'NO_SHOW' where participant_id = 'P3'", ["M-P1", "M-P2"]),
    ("update trip_parties set left_at = now() where call_id = 'C-1042'", ["M-P3"]),
    ("update trips set status = 'CANCELED'", []),
    ("update dispatch_presence set seq = 2", [])])
def test_stops_right_after_the_change(w, monkeypatch, change, left):  # noqa: F811
    confirm(w)
    w.sql(change)
    assert sorted(user for _, user in deliver(w, monkeypatch)) == left


@needs_db
def test_a_change_while_reading_the_cache_is_seen(w, monkeypatch):  # noqa: F811
    confirm(w)

    class Slow(Cache):
        async def hgetall(self, key):
            w.sql("update trips set status = 'CANCELED'")
            return {}
    assert deliver(w, monkeypatch, cache=Slow()) == {}


@needs_db
@pytest.mark.parametrize("matches, heading", [(True, 132), (False, None)])
def test_heading_only_from_the_same_measurement(w, monkeypatch, matches, heading):  # noqa: F811
    from dispatch import presence
    confirm(w)
    at = w.conn.execute("select recorded_at from dispatch_presence where shift_id = 'S-V1'").fetchone()[0]
    seq, at = presence._ordered(1 if matches else 2, at)
    got = deliver(w, monkeypatch, cache=Cache({"seq": seq, "at": at, "heading_degrees": "132"}))
    assert got["customer", "M-P1"][0]["data"]["heading_degrees"] == heading


@pytest.mark.parametrize("is_saved", [True, False])
def test_only_a_saved_location_is_announced_without_coordinates(monkeypatch, is_saved):
    sent = []

    class Redis:
        async def publish(self, channel, text):
            sent.append((channel, json.loads(text)))

    async def receive(*args, **context):
        return is_saved
    monkeypatch.setattr(realtime, "r", Redis())
    monkeypatch.setattr(realtime.presence, "receive", receive)
    text = json.dumps({"type": realtime.LOCATION_REPORT, "data": report(seq=7)})
    at = json.loads(text)["data"]["recorded_at"]
    asyncio.run(realtime._report_location(text, {"driver_id": "d", "session_id": "s", "shift_id": "shf_1"}))
    assert sent == ([(LOCATIONS, {"shift_id": "shf_1", "seq": 7, "recorded_at": at})] if is_saved else [])


@needs_db
@needs_redis
def test_from_the_driver_app_to_the_passenger_app(w, monkeypatch):  # noqa: F811
    from fastapi.testclient import TestClient

    class OpenPool(Pool):
        async def open(self): pass
        async def close(self): pass
    trip = confirm(w)
    for session, owner, user in (("SES-P3", "member_id", "M-P3"), ("SES-1", "driver_id", "D-V1")):
        w.add("sessions", session_id=session, **{owner: user}, refresh_token_hash=session, expires_at="2099-01-01T00:00:00Z")
    for module in (realtime, auth):
        monkeypatch.setattr(module, "db", OpenPool(w))
    monkeypatch.setattr(realtime, "r", get_redis())

    def hello(app, user, sid):
        return {"type": "auth", "data": {"access_token": auth.create_access_token(app, user, sid)[0]}}
    with TestClient(realtime.app) as client:
        client.portal.call(wait_until_subscribed)
        with client.websocket_connect("/api/v1/customer/stream") as rider, client.websocket_connect("/api/v1/driver/stream") as driver:
            rider.send_json(hello("customer", "M-P3", "SES-P3"))
            driver.send_json(hello("driver", "D-V1", "SES-1"))
            assert rider.receive_json()["type"] == driver.receive_json()["type"] == "auth.ok"
            driver.send_json({"type": realtime.LOCATION_REPORT, "data": report(seq=5, heading_degrees=90)})
            event = rider.receive_json()
        client.portal.call(realtime.r.delete, "presence:S-V1")
        client.portal.call(realtime.r.aclose)
    assert (event["type"], event["scope_id"]) == ("driver.location.updated", trip)
    assert event["data"] == {"trip_id": trip, "seq": 5, "recorded_at": "2026-12-24T13:04:01Z", "lat": 37.5154, "lng": 127.0731,
                             "heading_degrees": 90, "eta_seconds": None}


async def wait_until_subscribed():
    async with asyncio.timeout(5):
        while not realtime.subscribed or not (await realtime.r.pubsub_numsub(LOCATIONS))[0][1]:
            await asyncio.sleep(0.02)
