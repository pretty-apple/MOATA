"""확보한 예약(#347)에 기사가 수락해 운행 한 건이 되는지, 변경·취소·마감에 밀리는지 (#349)."""
import os
from contextlib import asynccontextmanager
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from test_dispatch_reservation_inputs import CALL
from test_dispatch_reservation_quote import do, prepare, quoter
from test_dispatch_solo_inputs import Sources
from test_dispatch_store import dsn, race, run, w  # noqa: F401
from test_fare_estimates import RULE

from core.http import ApiError
from dispatch import cancel, expiry, service
from reservations import cancellation
from reservations.schemas import CancellationIn

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
ACCEPT = {"version": 1, "attempt_no": 1, "decision": "ACCEPTED", "decline_reason": None}
TRIP = ("trips", "trip_parties", "trip_passengers")


def offered(w, taxi="MEDIUM"):
    """확보하고 첫 기사에게 요청한 예약. (제안, 도착 공급)"""
    prepare(w, taxi)
    if taxi != "MEDIUM":
        w.sql("update vehicles set taxi_type = %s", taxi)
        w.sql("update registrations set taxi_type = %s", taxi)
    held = do(w)
    assert held["outcome"] == "APPLIED", held
    pid, supply = held["data"]["proposal_id"], w.supply({("V1", "A"): "13:08:00"})
    assert run(w, lambda c: service.open_attempt(c, pid, 1, 0, supply))["outcome"] == "APPLIED"
    return pid, supply


def accept(pid, supply, key=None):
    key = key or uuid4()

    async def step(conn):
        return await service.reply_driver(conn, "D-V1", pid, ACCEPT, key, "h", supply)
    return step


def call_status(w):
    return w.one("select status from calls where call_id = %s", CALL)


def assert_no_trip(w):
    assert [w.count(t) for t in TRIP] == [0, 0, 0]
    assert w.count("reservations", "status = 'RESERVED'") == 0 and w.events("dispatch.assigned") == []


def assert_one_trip(w):
    assert [w.count(t) for t in TRIP] == [1, 1, 1] and w.count("trip_stops") == 2
    assert w.count("reservations", "status = 'RESERVED'") == 1 and w.count("dispatch_member_holds") == 0
    assert len(w.events("dispatch.assigned")) == 2  # 호출과 근무에 한 번씩
    assert call_status(w) == "CONFIRMED"


@pytest.mark.parametrize("taxi", ["MEDIUM", "DELUXE"])
def test_accepting_records_one_trip(w, taxi):
    pid, supply = offered(w, taxi)
    done = run(w, accept(pid, supply))
    assert done["data"]["proposal_status"] == "CONFIRMED"
    assert_one_trip(w)


def test_the_same_reply_again_returns_the_same_trip(w):
    pid, supply = offered(w)
    key = uuid4()
    first, again = run(w, accept(pid, supply, key)), run(w, accept(pid, supply, key))
    assert again["data"]["trip_id"] == first["data"]["trip_id"]
    assert_one_trip(w)


def test_two_identical_replies_at_once_record_one_trip(w):
    pid, supply = offered(w)
    key = uuid4()
    first, second = race(w, accept(pid, supply, key), accept(pid, supply, key))
    assert first["data"]["trip_id"] == second["data"]["trip_id"]
    assert_one_trip(w)


@pytest.mark.parametrize("changes", [
    ["update calls set scheduled_at = scheduled_at + interval '1 minute' where call_id = 'C-R'",
     "update call_conditions set ready_at = ready_at + interval '1 minute' where call_id = 'C-R'"],
    ["update calls set dispatch_generation = dispatch_generation + 1 where call_id = 'C-R'"],
    ["update call_conditions set taxi_type = 'DELUXE' where call_id = 'C-R'", "update vehicles set taxi_type = 'DELUXE'",
     "update registrations set taxi_type = 'DELUXE'"],
    ["update calls set version = version + 1 where call_id = 'C-R'"],
], ids=["승차 시각", "배차 세대", "차종", "예약 버전"])
def test_a_reservation_changed_after_the_request_is_not_confirmed(w, changes):
    """다른 검사에 먼저 걸리지 않게 함께 맞춘 값까지 바꾼다. 닫힌 사유로 어느 검사가 막았는지 본다."""
    pid, supply = offered(w)
    for change in changes:
        w.sql(change)
    done = run(w, accept(pid, supply))
    assert done["error"] == "RECHECK_FAILED"
    assert w.sql("select status from proposals where proposal_id = %s", pid)[0][0] == "CLOSED"
    assert w.one("select reason from dispatch_events where proposal_id = %s and kind = 'CLOSED'", pid) == "CALL_CHANGED"
    assert w.count("reservations", "status = 'HELD'") == 0 and w.count("dispatch_member_holds") == 0
    assert_no_trip(w)


def offered_just_before(w):
    """승차 시각 13:12:00의 10초 전에 확보하고 요청한 예약. 확보와 응답 마감이 모두 승차 시각이다."""
    prepare(w)
    w.set("13:11:50")
    w.seen("V1", "13:11:50")
    supply = w.supply({("V1", "A"): "13:11:50"})
    held = do(w, quoter(w, valid_until="13:13:00"), supply, Sources(w, until="13:20:00"))
    assert held["outcome"] == "APPLIED", held
    pid = held["data"]["proposal_id"]
    assert run(w, lambda c: service.open_attempt(c, pid, 1, 0, supply))["outcome"] == "APPLIED"
    assert w.one("select expires_at from driver_requests") == w.at("13:12:00")
    w.set("13:11:59")
    return pid, supply


def assert_ended_once_without_a_fee(w):
    run(w, expiry.settle)
    run(w, cancel.close_expired_waiting)
    assert call_status(w) == "UNMATCHED"
    assert w.count("call_events", "call_id = %s and after_status = 'UNMATCHED'", CALL) == 1
    assert w.count("order_shares", "cancel_fee > 0") == 0
    assert w.count("reservations", "status = 'HELD'") == 0 and w.count("dispatch_member_holds") == 0
    assert_no_trip(w)


def test_a_reply_just_before_the_time_is_confirmed_after_the_worker_ran(w):
    pid, supply = offered_just_before(w)
    assert run(w, expiry.settle) == 0 and run(w, cancel.close_expired_waiting) == 0
    assert run(w, accept(pid, supply))["data"]["proposal_status"] == "CONFIRMED"
    w.set("13:12:00")
    assert run(w, expiry.settle) == 0 and run(w, cancel.close_expired_waiting) == 0
    assert_one_trip(w)


def test_a_reply_still_waiting_when_the_time_arrives_makes_no_trip(w):
    pid, supply = offered_just_before(w)
    [answered] = race(w, accept(pid, supply), meanwhile=lambda: w.set("13:12:00"))
    assert answered["error"] is not None
    assert_ended_once_without_a_fee(w)


@pytest.mark.parametrize("is_worker_first", [True, False], ids=["마감 먼저", "수락 먼저"])
def test_the_expiry_worker_and_a_reply_at_the_time_end_it_once(w, is_worker_first):
    pid, supply = offered_just_before(w)
    w.set("13:12:00")
    steps = [expiry.settle, accept(pid, supply)]
    done = race(w, *(steps if is_worker_first else steps[::-1]))
    settled, answered = done if is_worker_first else done[::-1]
    assert settled == int(is_worker_first) and answered["error"] is not None
    assert_ended_once_without_a_fee(w)


def test_a_restarted_worker_does_not_ask_again_or_record_a_second_trip(w):
    pid, supply = offered(w)
    again = run(w, lambda c: service.open_attempt(c, pid, 1, 0, supply))
    assert again["outcome"] == "REPLAY" and w.count("driver_requests") == len(w.events("dispatch.requested")) == 1
    run(w, accept(pid, supply))
    assert run(w, lambda c: service.open_attempt(c, pid, 1, 1, supply))["outcome"] == "REJECTED"
    assert w.count("driver_requests") == 1
    assert_one_trip(w)


def cancelling(w, monkeypatch):
    """승객의 예약 취소를 시험 DB에 연결해 돌리는 단계."""
    @asynccontextmanager
    async def connection():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            yield conn
    monkeypatch.setattr(cancellation.db, "connection", connection)
    member, reservation_id = w.member("P1R"), w.one("select reservation_id from calls where call_id = %s", CALL)

    async def step(_):
        return await cancellation.cancel_reservation(member, reservation_id, CancellationIn(reason="CHANGE_OF_PLAN", confirmed_fee_krw=0),
                                                     uuid4(), "h")
    return step


def test_a_cancel_that_came_first_wins(w, monkeypatch):
    pid, supply = offered(w)
    canceled, answered = race(w, cancelling(w, monkeypatch), accept(pid, supply))
    assert canceled["call_status"] == "CANCELED" and answered["error"] == "PROPOSAL_CLOSED"
    assert call_status(w) == "CANCELED"
    assert_no_trip(w)


def test_a_free_cancel_that_came_second_does_not_remove_the_trip(w, monkeypatch):
    """수락이 먼저면 예약 취소에 수수료가 붙는다. 0원으로 확인하고 보낸 취소는 거절하고 운행을 남긴다."""
    pid, supply = offered(w)
    w.sql("update fare_policies set fare_rule = %s", Jsonb({**RULE, "cancel_fee_krw": 3000}))
    answered, canceled = race(w, accept(pid, supply), cancelling(w, monkeypatch))
    assert answered["data"]["proposal_status"] == "CONFIRMED"
    assert isinstance(canceled, ApiError) and canceled.error == "CANCEL_FEE_CHANGED"
    assert_one_trip(w)
