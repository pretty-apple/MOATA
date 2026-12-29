import asyncio
import os

import psycopg
import pytest
from test_dispatch_presence import dsn, record, report, run, w  # noqa: F401

from dispatch import eta_supply, presence, rules, shifts
from dispatch import repository as repo

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def supply(w):  # noqa: F811
    asked = []

    async def estimate(zone, cars, depart_at, recheck_driver_id=None):
        asked.extend(cars)
        return [{**c, "status": "OK", "eta": w.z("13:08:00")} for c in cars]

    async def read(conn):
        now, drivers = await repo.clock(conn), await repo.load_drivers(conn)
        need = {"proposal_id": "p", "zone_id": "Z-NEW", "pickup_at": w.at("13:14:00"), "seat_count": 1, "is_pool": False}
        mine = [d for d in drivers if d["driver_id"] == "D-V1"]
        etas = await eta_supply.collect(estimate, {"zone_id": "Z-NEW"}, need, mine, now)
        return etas, [rules.check_driver(need, d, now) for d in mine]
    etas, reasons = run(w, read)
    assert [c["recorded_at"] for c in asked] == [e["recorded_at"] for e in etas.values()]
    return [(shift, e["seq"], e["recorded_at"]) for (shift, _), e in etas.items()], reasons


@pytest.mark.parametrize("seq, clock", [(5, "13:04:01"), (5, "13:04:03"), (4, "13:04:03"), (6, "13:04:00"), (6, "13:04:09")])
def test_eta_uses_only_the_accepted_measurement(w, seq, clock):  # noqa: F811
    assert run(w, record(5, "13:04:01"))
    w.set("13:04:05")
    assert not run(w, record(seq, clock))
    assert supply(w) == ([("S-V1", 5, w.at("13:04:01"))], [None])


def test_newer_measurement_replaces_it(w):  # noqa: F811
    run(w, record(5, "13:04:01"))
    w.set("13:04:05")
    run(w, record(6, "13:04:03"))
    assert supply(w)[0] == [("S-V1", 6, w.at("13:04:03"))]


@pytest.mark.parametrize("clock, is_used", [("13:04:31", True), ("13:04:32", False)])
def test_expired_measurement_is_not_used(w, clock, is_used):  # noqa: F811
    run(w, record(5, "13:04:01"))
    w.set(clock)
    assert supply(w) == (([("S-V1", 5, w.at("13:04:01"))], [None]) if is_used else ([], ["LOCATION_STALE"]))


def test_rolled_back_measurement_is_not_used(w):  # noqa: F811
    run(w, record(5, "13:04:01"))
    w.set("13:04:03")

    async def lost():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            sample = presence.parse_report(report(seq=6, recorded_at=w.z("13:04:03")))
            async with conn.transaction(force_rollback=True):
                assert await presence.record_location(conn, "S-V1", sample, driver_id="D-V1", session_id="SES-1")
    asyncio.run(lost())
    assert supply(w)[0] == [("S-V1", 5, w.at("13:04:01"))]


def test_cache_never_restores_a_driver(w):  # noqa: F811
    run(w, record(5, "13:04:01"))
    seq, measured = presence._ordered(9, w.at("13:04:59"))

    class Ahead:
        async def hgetall(self, key):
            return {"seq": seq, "at": measured, "heading_degrees": "90"}
    assert asyncio.run(presence.read_cached(Ahead(), "S-V1", 5, w.at("13:04:01"))) is None
    w.set("13:04:59")
    assert supply(w) == ([], ["LOCATION_STALE"])


def test_new_shift_does_not_inherit_the_old_location(w):  # noqa: F811
    run(w, record(5, "13:04:01"))
    run(w, lambda conn: shifts.end(conn, "D-V1", "S-V1"))
    assert supply(w) == ([], [])
    run(w, lambda conn: shifts.start(conn, "D-V1"))
    assert supply(w) == ([], ["LOCATION_STALE"])
    assert not run(w, record(6, "13:04:01"))
    assert supply(w) == ([], ["LOCATION_STALE"])
