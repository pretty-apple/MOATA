"""워커가 예약을 등록해 견적·확보하고 기존 복구 주기의 기사 요청까지 잇는다. 도보·도로·차 도착은 공급 대역이다."""
import asyncio
import contextlib
import os

import psycopg
import pytest
from psycopg.types.json import Jsonb
from test_dispatch_reservation_registration import CALL, reserve
from test_dispatch_solo_inputs import Sources, area
from test_dispatch_store import dsn, w  # noqa: F401
from test_fare_estimates import rule

import worker_dispatch
from dispatch import pipeline, recovery
from dispatch.reservation_registration import advance

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
JOB = f"rsv-{CALL}-v1"


def prepare(w, monkeypatch):
    reserve(w, headcount=1)
    w.sql("update fare_policies set fare_rule = %s", Jsonb(rule().model_dump(mode="json")))
    given = w.supply({("V1", "A"): "13:08:00"})

    async def load(conn, *args, **kw):
        return given
    monkeypatch.setattr(pipeline.supply, "source", (None, "MAP-2"))
    monkeypatch.setattr(pipeline.supply, "load", load)
    fake = Sources(w)

    async def where(call_id):
        return area(w)
    async def is_current(version, until):
        return True
    return pipeline.SoloSources(where, fake.walks, fake.legs, fake.cost_version, 60, is_current)


def connector(w):
    @contextlib.asynccontextmanager
    async def connect():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            yield conn
    return connect


def cycle(w, sources):
    async def go():
        connect = connector(w)
        await advance(connect)
        held, _ = await pipeline.hold_reservations(connect, sources)
        await recovery.follow_up(pipeline.recovery_ports(connect))
        return held
    return asyncio.run(go())


def test_reservation_goes_from_registration_to_one_driver_request(w, monkeypatch):
    sources = prepare(w, monkeypatch)
    held = cycle(w, sources)
    assert held[JOB]["outcome"] == "APPLIED"
    assert [w.count(t) for t in ("proposals", "reservations", "driver_requests")] == [1, 1, 1]
    assert cycle(w, sources) == {}
    assert [w.count(t) for t in ("proposals", "reservations", "driver_requests")] == [1, 1, 1]


def test_without_suppliers_the_reservation_is_registered_but_not_held(w, monkeypatch):
    prepare(w, monkeypatch)
    assert cycle(w, None) == {}
    assert w.count("dispatch_jobs") == 1 and w.count("proposals") == 0
    assert worker_dispatch.reservation_sources() is None


def test_cost_that_changed_just_before_saving_holds_nothing(w, monkeypatch):
    sources = prepare(w, monkeypatch)

    async def stale(version, until):
        return False
    assert cycle(w, sources._replace(is_current=stale))[JOB]["error"] == "STALE_COST"
    assert [w.count(t) for t in ("proposals", "reservations", "driver_requests")] == [0, 0, 0]


@pytest.mark.parametrize("failure", ["차 없음", "견적 없음"])
def test_failing_reservation_does_not_pile_up_quote_requests(w, monkeypatch, failure):
    sources = prepare(w, monkeypatch)
    if failure == "차 없음":
        none = w.supply({("V1", "A"): "NO_ROUTE"})

        async def load(conn, *args, **kw):
            return none
        monkeypatch.setattr(pipeline.supply, "load", load)
    else:
        async def no_quote(conn, basis):
            return None
        monkeypatch.setattr(pipeline.quotes, "make_quote", no_quote)
    for _ in range(3):
        cycle(w, sources)
    assert w.count("dispatch_quotes") == 1 and w.count("proposals") == 0


@pytest.mark.parametrize("later, asked", [("13:05:00", 1), ("13:06:55", 2)])
def test_quote_that_would_shorten_the_hold_is_asked_again(w, monkeypatch, later, asked):
    sources = prepare(w, monkeypatch)
    none = w.supply({("V1", "A"): "NO_ROUTE"})

    async def load(conn, *args, **kw):
        return none
    monkeypatch.setattr(pipeline.supply, "load", load)
    cycle(w, sources)
    w.set(later)
    cycle(w, sources)
    assert w.count("dispatch_quotes") == asked
