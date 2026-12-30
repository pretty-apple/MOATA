"""워커가 예약을 등록해 견적·확보하고 기존 복구 주기의 기사 요청까지 잇는다. 도보·도로·차 도착은 공급 대역이다."""
import asyncio
import contextlib
import os
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from test_dispatch_reservation_registration import CALL, reserve
from test_dispatch_solo_inputs import Sources, area
from test_dispatch_store import dsn, run, w  # noqa: F401
from test_fare_estimates import rule

import worker_dispatch
from dispatch import cancel, expiry, pipeline, recovery, service
from dispatch.reservation_registration import advance

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
JOB = f"rsv-{CALL}-v1"


def prepare(w, monkeypatch, taxi="MEDIUM"):
    reserve(w, taxi=taxi, headcount=1)
    for table in ("vehicles", "registrations"):
        w.sql(f"update {table} set taxi_type = %s", taxi)
    w.sql("update fare_policies set fare_rule = %s", Jsonb(rule().model_dump(mode="json")))

    async def load(conn, *args, **kw):
        return w.supply({("V1", "A"): "13:08:00"})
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


@pytest.mark.parametrize("taxi", ["MEDIUM", "DELUXE"])
def test_reservation_goes_from_registration_to_one_driver_request(w, monkeypatch, taxi):
    sources = prepare(w, monkeypatch, taxi)
    held = cycle(w, sources)
    assert held[JOB]["outcome"] == "APPLIED"
    assert [w.count(t) for t in ("proposals", "reservations", "driver_requests")] == [1, 1, 1]
    assert cycle(w, sources) == {}
    assert [w.count(t) for t in ("proposals", "reservations", "driver_requests")] == [1, 1, 1]


@pytest.mark.parametrize("taxi, other", [("DELUXE", "MEDIUM"), ("MEDIUM", "DELUXE")])
def test_reservation_goes_only_to_the_car_of_its_type(w, monkeypatch, taxi, other):
    w.driver("V2")
    sources = prepare(w, monkeypatch, taxi)
    for table in ("vehicles", "registrations"):
        w.sql(f"update {table} set taxi_type = %s where vehicle_id = 'V1'", other)
    both = w.supply({("V1", "A"): "13:07:00", ("V2", "A"): "13:08:00"})  # 다른 차종이 먼저 온다

    async def load(conn, *args, **kw):
        return both
    monkeypatch.setattr(pipeline.supply, "load", load)
    assert cycle(w, sources)[JOB]["outcome"] == "APPLIED"
    assert w.sql("select vehicle_id from driver_requests") == [("V2",)]
    pid = w.one("select proposal_id from driver_requests")
    reply = {"version": 1, "attempt_no": 1, "decision": "ACCEPTED", "decline_reason": None}
    answered = run(w, lambda c: service.reply_driver(c, "D-V2", pid, reply, uuid4(), "h", both))
    assert answered["data"]["proposal_status"] == "CONFIRMED"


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


def answer(w, supply, **reply):
    pid, number = w.sql("select proposal_id, attempt_no from driver_requests where closed_at is null")[0]
    body = {"version": 1, "attempt_no": number, "decision": "ACCEPTED", "decline_reason": None} | reply
    return run(w, lambda c: service.reply_driver(c, "D-V1", pid, body, uuid4(), "h", supply))


def fail_to_confirm(w, sources):
    assert answer(w, w.supply({("V1", "A"): "13:30:00"}))["error"] == "RECHECK_FAILED"  # 수락한 뒤 도착이 늦어졌다


def run_out_of_drivers(w, sources):
    assert answer(w, w.supply({("V1", "A"): "13:08:00"}), decision="REJECTED", decline_reason="OTHER")["outcome"] == "APPLIED"

    async def go():
        await recovery.follow_up(pipeline.recovery_ports(connector(w)))
    asyncio.run(go())


def run_out_of_time(w, sources):
    w.set("13:05:40")
    w.seen("V1", "13:05:40")
    assert run(w, expiry.settle) == 1


@pytest.mark.parametrize("fail", [fail_to_confirm, run_out_of_drivers, run_out_of_time], ids=["확정 실패", "기사 소진", "확보 만료"])
def test_reservation_whose_offer_closed_is_offered_again_before_the_scheduled_time(w, monkeypatch, fail):
    sources = prepare(w, monkeypatch)
    cycle(w, sources)
    fail(w, sources)
    assert w.sql("select status, dispatch_job_id from calls where call_id = %s", CALL) == [("REQUESTED", None)]
    assert w.count("proposals", "status = 'CLOSED'") == 1
    held = cycle(w, sources)
    assert held[f"{JOB}-r2"]["outcome"] == "APPLIED"
    assert w.count("driver_requests", "closed_at is null") == 1 and w.count("reservations", "status = 'HELD'") == 1
    assert cycle(w, sources) == {} and w.count("dispatch_jobs") == 2  # 진행 중에는 새 회차를 만들지 않는다
    done = answer(w, w.supply({("V1", "A"): "13:08:00"}))
    assert done["data"]["proposal_status"] == "CONFIRMED" and w.count("trips") == 1


def test_reservation_keeps_searching_only_until_the_scheduled_time_and_ends_free(w, monkeypatch):
    sources = prepare(w, monkeypatch)
    cycle(w, sources)
    fail_to_confirm(w, sources)
    cycle(w, sources)
    fail_to_confirm(w, sources)
    assert JOB + "-r3" in cycle(w, sources)
    fail_to_confirm(w, sources)
    w.set("13:12:00")
    assert cycle(w, sources) == {} and w.count("dispatch_jobs") == 3
    assert run(w, cancel.close_expired_waiting) == 1
    assert w.one("select status from calls where call_id = %s", CALL) == "UNMATCHED"
    assert w.count("order_shares", "cancel_fee > 0") == 0 and w.count("reservations", "status <> 'RELEASED'") == 0
