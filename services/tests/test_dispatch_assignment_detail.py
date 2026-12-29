import asyncio
import os
import time
from datetime import datetime, timedelta

import pytest
from test_dispatch_customer_api import ask, client  # noqa: F401
from test_dispatch_driver_api import reply  # noqa: F401
from test_dispatch_pipeline import connect, to_asked, w  # noqa: F401
from test_dispatch_store import dsn  # noqa: F401

from core.http import utc_z
from dispatch import driver_eta
from dispatch import router as customer_api

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


class Cache:
    def __init__(self):
        self.kept = {}

    async def get(self, key):
        return self.kept.get(key)

    async def set(self, key, value, ex):
        assert 0 < ex <= 60
        self.kept[key] = value


class Broken:
    async def get(self, key):
        raise ConnectionError("down")

    async def set(self, key, value, ex):
        raise ConnectionError("down")


@pytest.fixture
def ride(client, w, connect, monkeypatch):  # noqa: F811
    to_asked(w, connect)
    trip = reply(client, w)["trip_id"]
    asked = []

    def answer(status="OK", seconds=420):
        async def estimate(pickup, cars, depart_at):
            asked.append((pickup, cars))
            return [{"status": status, "eta": utc_z(depart_at + timedelta(seconds=seconds)) if status == "OK" else None}]
        monkeypatch.setattr(driver_eta, "estimate", estimate)
    answer()
    monkeypatch.setattr(customer_api, "r", Cache())
    shift, = w.sql("select shift_id from trips where trip_id = %s", trip)[0]
    w.sql("update dispatch_presence set recorded_at = clock_timestamp() where shift_id = %s", shift)

    def read(person="P1", call="C-1042"):
        return ask(client, w, person, "GET", f"/calls/{call}/assignment")
    return type("Ride", (), {"trip": trip, "shift": shift, "asked": asked, "answer": staticmethod(answer), "read": staticmethod(read)})


def review(w, trip, person, rating):  # noqa: F811
    ride_id, = w.sql("select ride_id from trip_passengers join trip_parties using (trip_party_id) where trip_id = %s and participant_id = %s", trip, person)[0]
    w.sql("insert into reviews (ride_id, rating) values (%s, %s)", ride_id, rating)


def test_rating_is_the_average_or_unknown(ride, w):  # noqa: F811
    assert ride.read()["driver"]["rating"] is None
    review(w, ride.trip, "P1", 5)
    review(w, ride.trip, "P2", 4)
    review(w, ride.trip, "P3", 5)
    assert ride.read()["driver"]["rating"] == 4.7


def test_vehicle_and_place(ride):
    out = ride.read()
    assert out["vehicle"]["taxi_type"] == "MEDIUM"
    assert (round(out["pickup"]["lat"]), round(out["pickup"]["lng"])) == (38, 127)


def test_eta_is_asked_once_for_the_riders_of_a_trip(ride):
    assert ride.read()["driver_eta_seconds"] == 420
    assert ride.read("P3", "C-1043")["driver_eta_seconds"] == 420
    assert len(ride.asked) == 1


def test_a_broken_cache_does_not_hide_the_eta(ride, monkeypatch):
    monkeypatch.setattr(customer_api, "r", Broken())
    assert ride.read()["driver_eta_seconds"] == 420


def test_a_stuck_cache_does_not_hold_the_answer(ride, monkeypatch):
    class Stuck:
        async def get(self, key):
            await asyncio.sleep(5)

        async def set(self, key, value, ex):
            await asyncio.sleep(5)
    monkeypatch.setattr(customer_api, "r", Stuck())
    monkeypatch.setattr(driver_eta, "CACHE_SECONDS", 0.05, raising=False)
    started = time.monotonic()
    assert ride.read()["driver_eta_seconds"] == 420
    assert time.monotonic() - started < 4


@pytest.mark.parametrize("status", ["NO_ROUTE", "TIMEOUT", "ERROR"])
def test_no_answer_is_unknown_not_zero(ride, status):
    ride.answer(status)
    assert ride.read()["driver_eta_seconds"] is None


def test_a_failed_estimate_does_not_hide_the_assignment(ride, monkeypatch):
    async def broken(*args):
        raise RuntimeError("no map")
    monkeypatch.setattr(driver_eta, "estimate", broken)
    assert ride.read()["driver_eta_seconds"] is None


@pytest.mark.parametrize("kept", ["soon", "2026-12-29T09:00:00"])
def test_an_unreadable_cached_time_is_unknown(ride, monkeypatch, kept):
    cache = Cache()
    cache.get = lambda key: asyncio.sleep(0, kept)
    monkeypatch.setattr(customer_api, "r", cache)
    assert ride.read()["driver_eta_seconds"] is None


@pytest.mark.parametrize("change", [
    "update dispatch_presence set recorded_at = clock_timestamp() - interval '31 seconds'",
    "update dispatch_presence set recorded_at = clock_timestamp() + interval '1 second'",
    "delete from dispatch_presence",
    "update trip_stops set arrived_at = now() where kind = 'PICKUP'",
    "update trips set status = 'IN_PROGRESS'"])
def test_no_eta_without_a_fresh_approaching_car(ride, w, change):  # noqa: F811
    w.sql(change)
    assert ride.read()["driver_eta_seconds"] is None and not ride.asked


def test_leave_at_uses_the_walk_of_the_final_place(ride, w):  # noqa: F811
    walk, = w.sql("select (snapshot -> 'calls' -> 'C-1042' ->> 'walk_seconds')::int from dispatch_context join trips on proposal_id = final_proposal_id"
                  " where trip_id = %s", ride.trip)[0]
    assert ride.read()["leave_at"] is None
    w.sql("update calls set scheduled_at = requested_at + interval '1 hour' where call_id = 'C-1042'")
    out = ride.read()
    assert datetime.fromisoformat(out["pickup_at"]) - datetime.fromisoformat(out["leave_at"]) == timedelta(seconds=walk)
    w.sql("update dispatch_context set zone_id = (select min(zone_id) from zones where zone_id <> dispatch_context.zone_id)")
    assert ride.read()["leave_at"] is None
