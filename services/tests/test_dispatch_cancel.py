"""출발 전 취소. 취소한 일행만 빠지고, 아무도 남지 않으면 운행과 칸과 기사가 한 번만 풀린다. 실제 Postgres가 있어야 돈다 (DATABASE_URL)."""
import asyncio
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb
from test_boarding import events, key, make_call, make_shift
from test_dispatch_confirm import CONFIRMED
from test_dispatch_proposal import (  # noqa: F401
    handoffs,
    linked,
    reply,
    state,
    to_agreed,
    to_proposed,
)
from test_dispatch_requests import (
    answer,
    ask,
    attempts,
    book_benefits,
    consume,
    decline,
    returned,
    to_requested,
)
from test_dispatch_store import (  # noqa: F401
    dsn,
    hold_alone,
    race,
    record,
    register,
    run,
    w,
)
from test_fare_estimates import RULE
from test_trips import (  # noqa: F401
    absent,
    arrive,
    board,
    make_trip,
    own_numbers,
    snapshot,
    start,
    together,
    version,
)

from core.http import ApiError, utc_z
from dispatch import cancel, driver_trip, search
from dispatch import repository as repo
from dispatch.schemas import CancelIn
from matching import proposals
from payments import calls as payment_calls
from payments.schemas import CallBenefitsIn
from reservations import cancellation, service
from reservations.schemas import CancellationIn

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


@pytest.fixture(autouse=True)
def same_db(linked, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cancel, "db", proposals.db)


def leave(w, who="P2", call="C-1042", key=None, request_hash="hash", step=False, **body):  # noqa: F811
    asked = CancelIn(**{"reason": "CHANGE_OF_PLAN", "confirmed_fee_krw": 0, **body})

    async def go(_=None):
        return await cancel.cancel_call(w.member(who), call, asked, key or uuid.uuid4(), request_hash)
    return go if step else asyncio.run(go())


def refused(w, error, **kw):  # noqa: F811
    """거절은 아무것도 바꾸지 않는다."""
    before = everything(w)
    with pytest.raises(ApiError) as e:
        leave(w, **kw)
    assert e.value.error == error and everything(w) == before


def test_canceling_frees_the_rest_of_the_waiting_job(w):  # noqa: F811
    """매칭의 답을 기다리던 호출이 빠졌다. 함께 맡긴 호출은 작업 마감을 기다리지 않고 바로 다시 찾는다."""
    register(w)
    leave(w)
    assert run(w, search.waiting_calls) == ["C-1043"] and record(w)["error"] == "STALE_JOB"


def everything(w):  # noqa: F811
    tables = ("calls", "proposals", "reservations", "driver_requests", "trips", "trip_parties", "shifts", "call_events", "trip_events",
              "dispatch_events", "dispatch_member_holds", "outbox", "idempotency_keys")
    return [w.sql(f"select t::text from {table} t order by 1") for table in tables]


def to_confirmed(w):  # noqa: F811
    to_requested(w)
    assert answer(w, "V1")["outcome"] == "APPLIED"
    return w.one("select trip_id from trips")


def last_event(w, call="C-1042"):  # noqa: F811
    return w.sql("select before_status, after_status, reason, detail, actor from call_events where call_id = %s order by event_no desc limit 1", call)[0]


def assert_nothing_held(w):  # noqa: F811
    assert w.count("reservations", "status <> 'RELEASED'") == w.count("dispatch_member_holds") == w.count("driver_requests", "closed_at is null") == 0
    assert w.count("calls", "active_proposal_id is not null") == w.count("trips", "status = 'ASSIGNED'") == 0


# --- 확정 전

def test_waiting_call_is_canceled(w):  # noqa: F811
    done = leave(w, reason="ETC", detail="다른 약속")
    assert set(done) == {"call_id", "call_status", "fee_krw", "canceled_at", "restricted_until"}
    assert (done["call_id"], done["call_status"], done["fee_krw"], done["restricted_until"]) == ("C-1042", "CANCELED", 0, None)
    assert w.statuses() == {"C-1042": "CANCELED", "C-1043": "REQUESTED"}
    assert last_event(w) == ("REQUESTED", "CANCELED", "ETC", "다른 약속", "CUSTOMER") and "다른 약속" not in str(w.events())
    refused(w, "CALL_NOT_CANCELABLE")


@pytest.mark.parametrize("step", ["제안", "한쪽 동의", "인계 전"])
def test_before_the_hand_over_the_other_party_waits_again(w, step):  # noqa: F811
    (to_agreed if step == "인계 전" else to_proposed)(w)
    if step == "한쪽 동의":
        reply(w, "P3")
    leave(w, detail="비밀")
    assert state(w) == ("CLOSED", "CALL_CANCELED") and w.statuses() == {"C-1042": "CANCELED", "C-1043": "REQUESTED"}
    assert last_event(w)[2:] == ("CHANGE_OF_PLAN", "비밀", "CUSTOMER") and last_event(w, "C-1043")[2:] == ("CALL_CANCELED", None, "SYSTEM")
    assert w.count("driver_requests") == w.count("dispatch_exclusions") == 0 and not any(is_left for _, is_left in handoffs(w))
    assert consume(w) is None and "비밀" not in str(w.events())
    assert [e[4]["close_reason"] for e in w.events("proposal.updated") if e[4]["status"] == "CLOSED"] == ["CALL_CANCELED"] * 2
    assert_nothing_held(w)


def test_asked_driver_is_told_and_no_one_is_asked_next(w):  # noqa: F811
    to_requested(w)
    leave(w)
    assert state(w) == ("CLOSED", "CALL_CANCELED") and attempts(w) == [(1, "D-V1", None, "CALL_CANCELED")]
    assert [e[4]["reason"] for e in w.events("dispatch.request_closed")] == ["CALL_CANCELED"]
    assert [(e[2], e[4]["call_status"]) for e in w.events("group.closed")] == [("C-1042", "CANCELED"), ("C-1043", "REQUESTED")]
    assert w.events("dispatch.failed") == [] and w.count("dispatch_exclusions") == 0
    assert ask(w, 1)["error"] == "PROPOSAL_CLOSED" and answer(w, "V1")["error"] == "PROPOSAL_CLOSED"
    assert_nothing_held(w)


def test_between_two_drivers(w):  # noqa: F811
    to_requested(w)
    decline(w, "V1")
    leave(w)
    assert state(w) == ("CLOSED", "CALL_CANCELED") and w.statuses() == {"C-1042": "CANCELED", "C-1043": "REQUESTED"}
    assert_nothing_held(w)


def test_party_only_proposal(w):  # noqa: F811
    hold_alone(w)
    leave(w)
    assert w.sql("select status, close_reason from proposals") == [("CLOSED", "CALL_CANCELED")]
    assert w.statuses() == {"C-1042": "CANCELED", "C-1043": "REQUESTED"}
    assert_nothing_held(w)


def test_other_party_out_of_time_is_not_searched_again(w):  # noqa: F811
    to_requested(w)
    w.sql("update calls set wait_limit_at = %s where call_id = 'C-1043'", w.at("13:04:30"))
    w.set("13:04:30")
    leave(w)
    assert w.statuses() == {"C-1042": "CANCELED", "C-1043": "UNMATCHED"} and [e[2] for e in w.events("call.unmatched")] == ["C-1043"]


# --- 누가, 무엇을 보고

def test_only_the_representative_can_cancel(w):  # noqa: F811
    refused(w, "NOT_CALL_REPRESENTATIVE", who="P1")
    refused(w, "CALL_NOT_FOUND", who="P3")
    refused(w, "CALL_NOT_FOUND", call="C-none")


@pytest.mark.parametrize("who, call, error", [("P1", "C-1042", "NOT_CALL_REPRESENTATIVE"), ("P3", "C-1042", "CALL_NOT_FOUND"), ("P2", "C-none", "CALL_NOT_FOUND")],
                         ids=["일행원", "외부인", "없는 호출"])
def test_cancel_without_the_right_waits_for_no_one(w, who, call, error):  # noqa: F811
    """배차와 함께 맡긴 호출을 남이 쥐고 있어도 바로 거절한다."""
    register(w)
    refused_at_once(w, error, who, call)


def refused_at_once(w, error, who, call="C-1042"):  # noqa: F811
    before = everything(w)
    with ThreadPoolExecutor(1) as pool, psycopg.connect(w.dsn) as other:
        other.execute("select pg_advisory_xact_lock(2, 1)")
        other.execute("select 1 from calls where call_id = 'C-1043' for update")
        done = pool.submit(leave, w, who, call)
        with pytest.raises(ApiError) as e:
            done.result(timeout=10)
    assert e.value.error == error and everything(w) == before


TWO_REPS = "update party_members set role = 'REPRESENTATIVE', invite_channel = null, invite_expires_at = null where participant_id = 'P1'"


@pytest.mark.parametrize("who", ["P1", "P2"])
def test_no_one_cancels_a_trip_without_a_representative(w, who):  # noqa: F811
    """운행의 대표가 비었으면 처음 신청한 대표로 대신하지 않는다."""
    to_confirmed(w)
    w.sql("update trip_parties set current_rep_id = null where call_id = 'C-1042'")
    refused_at_once(w, "NOT_CALL_REPRESENTATIVE", who)


def test_only_the_current_representative_of_the_trip_cancels(w):  # noqa: F811
    trip_id = to_confirmed(w)
    w.sql("update trip_parties set current_rep_id = 'P1' where call_id = 'C-1042'")
    refused_at_once(w, "NOT_CALL_REPRESENTATIVE", "P2")
    assert leave(w, "P1", trip_id=trip_id)["call_status"] == "CANCELED"


@pytest.mark.parametrize("who", ["P1", "P2"])
def test_no_one_cancels_while_two_are_representatives(w, who):  # noqa: F811
    register(w)
    w.sql(TWO_REPS)
    refused_at_once(w, "NOT_CALL_REPRESENTATIVE", who)


def test_right_is_checked_again_after_waiting(w):  # noqa: F811
    register(w)
    waiting = "select count(*) from pg_stat_activity where datname = current_database() and wait_event_type = 'Lock'"
    with ThreadPoolExecutor(1) as pool, psycopg.connect(w.dsn) as other:
        other.execute("select pg_advisory_xact_lock(2, 1)")
        done = pool.submit(leave, w)
        until = time.monotonic() + 10
        while not w.one(waiting):
            assert time.monotonic() < until, "잠금을 기다리지 않음"
            time.sleep(0.005)
        w.sql(TWO_REPS)
        before = everything(w)
        other.commit()
        with pytest.raises(ApiError) as e:
            done.result(timeout=20)
    assert e.value.error == "NOT_CALL_REPRESENTATIVE" and everything(w) == before


def test_what_the_passenger_saw_must_still_be_true(w):  # noqa: F811
    seen = w.one("select state_version from calls where call_id = 'C-1042'")
    refused(w, "STATE_VERSION_CONFLICT", state_version=seen + 1)
    refused(w, "STATE_VERSION_CONFLICT", trip_id="T-old")
    refused(w, "CANCEL_FEE_CHANGED", confirmed_fee_krw=2000)
    assert leave(w, state_version=seen)["call_status"] == "CANCELED"


def test_confirmed_trip_must_be_named(w):  # noqa: F811
    trip = to_confirmed(w)
    refused(w, "CALL_ALREADY_CONFIRMED")
    refused(w, "CALL_ALREADY_CONFIRMED", trip_id="T-old")
    refused(w, "CANCEL_FEE_CHANGED", trip_id=trip, confirmed_fee_krw=1)
    assert leave(w, trip_id=trip)["call_status"] == "CANCELED"


def test_same_key_keeps_the_first_result(w):  # noqa: F811
    same = uuid.uuid4()
    first = leave(w, key=same)
    before = everything(w)
    assert leave(w, key=same) == first and everything(w) == before
    refused(w, "IDEMPOTENCY_KEY_REUSED", key=same, request_hash="other")


@pytest.mark.parametrize("step", ["대기", "기사 요청 전", "기사 요청 중", "확정"])
def test_scheduled_call_is_left_to_the_reservation(w, step):  # noqa: F811
    """시간 예약은 상태나 번호가 맞지 않아도 먼저 시간 예약 취소로 안내한다. 권한이 없으면 예약인지도 알리지 않는다."""
    register(w) if step == "대기" else hold_alone(w)
    book_benefits(w, "P1", "P2")
    if step == "기사 요청 중":  # 두 사람 일행으로 확보했으므로 단독으로 바꾸기 전에 요청을 연다. 저장된 단독 호출은 대표 한 명뿐이다
        assert ask(w, 0)["outcome"] == "APPLIED" and w.count("driver_requests", "closed_at is null") == 1
    w.sql("update calls set mode = 'SOLO', scheduled_at = %s where call_id = 'C-1042'", w.at("13:15:00"))
    trip = confirm_by_hand(w) if step == "확정" else None
    for asked in ({}, {"trip_id": "T-old", "state_version": 99}, {"trip_id": trip, "confirmed_fee_krw": 2000}):
        refused(w, "RESERVATION_CANCELLATION_REQUIRED", **asked)
    refused(w, "NOT_CALL_REPRESENTATIVE", who="P1")
    refused(w, "CALL_NOT_FOUND", who="P3")
    assert returned(w) == {"P1": 0, "P2": 0}


@pytest.mark.parametrize("taxi_type, fee", [("DELUXE", 2000), ("MEDIUM", 0)])
def test_fee_follows_the_policy_of_the_call(w, taxi_type, fee):  # noqa: F811
    hold_alone(w)
    w.sql("update calls set mode = 'SOLO' where call_id = 'C-1042'")
    w.sql("update call_conditions set taxi_type = %s where call_id = 'C-1042'", taxi_type)
    trip = confirm_by_hand(w)
    if fee:  # 요금 정책을 읽을 수 없다. 금액을 지어내지도 취소하지도 않는다
        refused(w, "CANCEL_FEE_UNAVAILABLE", trip_id=trip)
        w.sql("update fare_policies set fare_rule = %s where policy_id = 'FARE-12'", Jsonb(RULE))
        refused(w, "CANCEL_FEE_CHANGED", trip_id=trip)
    assert leave(w, trip_id=trip, confirmed_fee_krw=fee)["fee_krw"] == fee


def test_fee_is_not_guessed_without_the_taxi_type(w):  # noqa: F811
    """0원으로도 2,000원으로도 보지 않는다."""
    hold_alone(w)
    w.sql("update calls set mode = 'SOLO' where call_id = 'C-1042'")
    trip = confirm_by_hand(w)
    w.sql("delete from call_conditions where call_id = 'C-1042'")
    refused(w, "CANCEL_FEE_UNAVAILABLE", trip_id=trip)


@pytest.mark.parametrize("step", ["대기", "제안", "기사 요청", "확정"])
def test_only_the_canceled_party_gets_its_benefits_back(w, step):  # noqa: F811
    {"대기": register, "제안": to_proposed, "기사 요청": to_requested, "확정": to_confirmed}[step](w)
    trip = {"trip_id": w.one("select trip_id from trips")} if step == "확정" else {}
    book_benefits(w, "P1", "P2", "P3")
    same = uuid.uuid4()
    first = leave(w, key=same, **trip)
    assert first["call_status"] == "CANCELED" and returned(w) == {"P1": 2, "P2": 2, "P3": 0}
    assert leave(w, key=same, **trip) == first and returned(w) == {"P1": 2, "P2": 2, "P3": 0}


def test_failed_return_undoes_the_cancellation(w, monkeypatch):  # noqa: F811
    register(w)
    book_benefits(w, "P1", "P2")

    def seen():
        return everything(w), w.sql("select t::text from benefit_entries t order by 1")
    before, release_benefits = seen(), repo.release_benefits

    async def fail_second(conn, participant_id):
        if participant_id == "P2":
            raise RuntimeError("반환 실패")
        await release_benefits(conn, participant_id)
    with monkeypatch.context() as m:
        m.setattr(repo, "release_benefits", fail_second)
        with pytest.raises(RuntimeError, match="반환 실패"):
            leave(w)
    assert seen() == before
    assert leave(w)["call_status"] == "CANCELED" and returned(w) == {"P1": 2, "P2": 2}


def confirm_by_hand(w):  # noqa: F811
    """단독 호출이 확정된 모습. 확정 과정이 아니라 취소 수수료만 본다."""
    pid = w.one("select proposal_id from proposals")
    trip = w.add("trips", shift_id="S-V1", final_proposal_id=pid, plate_shown="서울 1")
    w.add("trip_parties", trip_id=trip, accepted_proposal_id=pid, call_id="C-1042", pin_ref="r", current_rep_id="P2")
    w.sql("update proposals set status = 'CONFIRMED'")
    w.sql("update reservations set status = 'RESERVED'")
    w.sql("delete from dispatch_member_holds")
    w.sql("update shifts set duty_status = 'ASSIGNED'")
    w.sql("update calls set status = 'CONFIRMED', active_proposal_id = null where call_id = 'C-1042'")
    return trip


# --- 취소 전에 보는 당일 횟수와 이용 제한. 시험 시각 13:04 UTC는 한국 시각 22:04다

def limit(w, who="P2", call="C-1042"):  # noqa: F811
    """(당일 자진 취소 횟수, 취소하면 제한되는지, 언제까지). 두 번 물어도 같고 아무것도 바꾸지 않는다."""
    before = everything(w), w.count("sanctions")
    found, again = (asyncio.run(cancel.estimate(w.member(who), call)) for _ in range(2))
    assert found == again and (everything(w), w.count("sanctions")) == before
    return found["today_cancel_count"], found["will_be_restricted"], found["restricted_until"]


def canceled_earlier(w, at, before="CONFIRMED", actor="CUSTOMER", other=None):  # noqa: F811
    """P2 회원이 취소한 지난 호출. other는 같은 운행의 상대 호출이 그보다 먼저 끝난 상태다."""
    n = w.count("calls")
    pid = w.add("proposals", shift_id="S-V1", pickup_at=at, expires_at=at, status="CONFIRMED", route_plan="{}", entrance="동문")
    trip = w.add("trips", shift_id="S-V1", final_proposal_id=pid, plate_shown="서울 1", status="CANCELED", ended_at=at)
    for person, status in ("P3", other), ("P2", "CANCELED"):
        if status:
            call, rep = f"C-{person}-{n}", f"{person}-{n}"
            w.call(call, f"PA-{person}-{n}", at, None, [(rep, 0)], members={rep: w.member(person)})
            w.sql("update calls set status = %s where call_id = %s", status, call)
            w.add("offer_parties", proposal_id=pid, call_id=call, rep_id=rep, solo_est=0, pooled_est=0, detour=0, wait=0)
            w.add("trip_parties", trip_id=trip, accepted_proposal_id=pid, call_id=call, pin_ref="r", current_rep_id=rep, left_at=at)
            w.add("call_events", call_id=call, before_status=before, after_status=status, actor=actor, occurred_at=at)
    return call, trip


@pytest.mark.parametrize("past, is_restricted", [(0, False), (1, False), (2, True), (3, True)])
def test_third_cancellation_of_the_day_is_told_before_it_happens(w, past, is_restricted):  # noqa: F811
    to_confirmed(w)
    for _ in range(past):
        canceled_earlier(w, w.at("03:00:00"))
    assert limit(w) == (past, is_restricted, w.z("14:00:00") if is_restricted else None)
    assert limit(w, "P3", "C-1043") == (0, False, None)  # 상대 일행의 횟수는 섞이지 않는다


def test_limit_does_not_pass_eleven_or_midnight(w):  # noqa: F811
    to_confirmed(w)
    midnight = w.at("00:00:00") - timedelta(hours=9)
    canceled_earlier(w, midnight - timedelta(seconds=1))
    assert limit(w) == (0, False, None)
    canceled_earlier(w, midnight)
    canceled_earlier(w, w.at("03:00:00"))
    for clock, expected in (("13:59:59", (2, True, w.z("14:00:00"))), ("14:00:00", (2, False, None)), ("15:00:00", (0, False, None))):
        w.set(clock)
        assert limit(w) == expected


def test_waiting_call_does_not_add_to_the_count(w):  # noqa: F811
    """배차 전 신청 취소는 세지 않는다. 새로 막지 않으므로, 이미 막혀 있는지만 알려 준다."""
    register(w)
    for past in (1, 2, 3):
        canceled_earlier(w, w.at("03:00:00"))
        assert limit(w) == (past, False, None)
    limited(w, "REVOKED")
    assert limit(w) == (3, False, None)
    limited(w, "ACTIVE")
    assert limit(w) == (3, True, w.z("14:00:00"))


@pytest.mark.parametrize("how", [{"before": "REQUESTED"}, {"before": "PROVISIONAL"}, {"actor": "DRIVER"}, {"other": "CANCELED"}, {"other": "NO_SHOW"}])
def test_cancellations_that_are_not_the_passengers_own_are_left_out(w, how):  # noqa: F811
    to_confirmed(w)
    call, trip = canceled_earlier(w, w.at("03:00:00"), **how)
    assert limit(w) == (0, False, None)
    if "other" in how:  # 남은 인원으로 가겠다고 고른 뒤에 취소했으면 상대 때문이 아니다
        w.add("trip_events", trip_id=trip, event_type="DEPART_WITH_REMAINING", reason=call, actor="CUSTOMER")
        assert limit(w) == (1, False, None)


def limited(w, status):  # noqa: F811
    w.add("sanctions", member_id=w.member("P2"), source_type="AUTO", action="CALL_LIMIT", status=status, reason="당일 자진 취소 3회",
          starts_at=w.at("03:00:00"), ends_at=w.at("14:00:00"))


def restrictions(w):  # noqa: F811
    return w.sql("select member_id, source_type, action, status, starts_at, ends_at from sanctions order by starts_at, sanction_id")


@pytest.mark.parametrize("past", [1, 2, 3])
def test_third_cancellation_of_the_day_blocks_new_calls(w, past):  # noqa: F811
    trip = to_confirmed(w)
    for _ in range(past):
        canceled_earlier(w, w.at("03:00:00"))
    told = limit(w)[2]
    done = leave(w, trip_id=trip)
    assert done["restricted_until"] == told == (w.z("14:00:00") if past > 1 else None)
    found = [(*r[:4], utc_z(r[4]), r[5]) for r in restrictions(w)]
    assert found == ([(w.member("P2"), "AUTO", "CALL_LIMIT", "ACTIVE", done["canceled_at"], w.at("14:00:00"))] if past > 1 else [])


def test_cancellation_after_eleven_does_not_block(w):  # noqa: F811
    trip = to_confirmed(w)
    for _ in range(2):
        canceled_earlier(w, w.at("03:00:00"))
    w.set("14:00:00")
    assert leave(w, trip_id=trip)["restricted_until"] is None and restrictions(w) == []


@pytest.mark.parametrize("status", [None, "REVOKED", "ACTIVE"])
def test_cancellation_before_assignment_does_not_block(w, status):  # noqa: F811
    """새로 막지 않고, 이미 막혀 있으면 안내와 같은 시각을 준다."""
    register(w)
    for _ in range(3):
        canceled_earlier(w, w.at("03:00:00"))
    if status:
        limited(w, status)
    told = limit(w)[2]
    assert leave(w)["restricted_until"] == told == (w.z("14:00:00") if status == "ACTIVE" else None)
    assert [r[3] for r in restrictions(w)] == [status] * bool(status)


def test_cancellation_caused_by_the_partner_does_not_block(w):  # noqa: F811
    """운영자가 푼 제한도 면제되는 취소로는 되살아나지 않는다."""
    trip = to_confirmed(w)
    for _ in range(3):
        canceled_earlier(w, w.at("03:00:00"))
    limited(w, "REVOKED")
    leave(w, "P3", "C-1043", trip_id=trip)
    assert limit(w) == (3, False, None)
    assert leave(w, trip_id=trip)["restricted_until"] is None and [r[3] for r in restrictions(w)] == ["REVOKED"]


@pytest.mark.parametrize("status, left", [("ACTIVE", ["ACTIVE"]), ("REVOKED", ["REVOKED", "ACTIVE"])])
def test_another_cancellation_keeps_one_restriction(w, status, left):  # noqa: F811
    trip = to_confirmed(w)
    for _ in range(3):
        canceled_earlier(w, w.at("03:00:00"))
    limited(w, status)
    assert limit(w)[2] == leave(w, trip_id=trip)["restricted_until"] == w.z("14:00:00") and [r[3] for r in restrictions(w)] == left


def test_failed_cancellation_leaves_no_restriction(w, monkeypatch):  # noqa: F811
    trip = to_confirmed(w)
    for _ in range(2):
        canceled_earlier(w, w.at("03:00:00"))

    async def fail(*_):
        raise RuntimeError("저장 실패")
    monkeypatch.setattr(cancel, "_leave_trip", fail)
    with pytest.raises(RuntimeError, match="저장 실패"):
        leave(w, trip_id=trip)
    assert restrictions(w) == [] and w.statuses()["C-1042"] == "CONFIRMED"


def test_unknown_canceler_does_not_block(w):  # noqa: F811
    trip = to_confirmed(w)
    for _ in range(3):
        call, _ = canceled_earlier(w, w.at("03:00:00"))
    w.sql("update trip_parties set current_rep_id = null where call_id = %s", call)
    assert leave(w, trip_id=trip)["restricted_until"] is None and restrictions(w) == []


def test_unknown_canceler_does_not_hide_a_restriction(w):  # noqa: F811
    """횟수를 셀 수 없어도 이미 막혀 있으면 안내와 취소 응답이 풀리는 시각을 준다."""
    trip = to_confirmed(w)
    call, _ = canceled_earlier(w, w.at("03:00:00"))
    w.sql("update trip_parties set current_rep_id = null where call_id = %s", call)
    limited(w, "ACTIVE")
    assert limit(w) == (None, True, w.z("14:00:00"))
    assert leave(w, trip_id=trip)["restricted_until"] == w.z("14:00:00") and len(restrictions(w)) == 1


def test_only_the_one_who_canceled_is_counted(w):  # noqa: F811
    """대표를 이어받은 사람이 취소했으면 처음 대표의 횟수가 아니다. 누구인지 모르면 0회라고 하지 않는다."""
    to_confirmed(w)
    call, _ = canceled_earlier(w, w.at("03:00:00"))
    w.person("P1-new", call.replace("C-", "PA-"), 1, w.member("P1"))
    w.sql("update trip_parties set current_rep_id = 'P1-new' where call_id = %s", call)
    assert limit(w) == (0, False, None)
    w.sql("update trip_parties set current_rep_id = null where call_id = %s", call)
    assert limit(w) == (None, None, None)


def test_only_the_representative_sees_the_limit(w):  # noqa: F811
    to_confirmed(w)
    for who, error in ("P1", "NOT_CALL_REPRESENTATIVE"), ("P3", "CALL_NOT_FOUND"):
        with pytest.raises(ApiError) as e:
            limit(w, who)
        assert e.value.error == error


def test_estimate_and_real_cancellations_use_the_same_exemption(w):  # noqa: F811
    """먼저 취소한 일행은 1회로 세고, 그 때문에 취소한 상대는 세지 않는다. 실제 취소가 남긴 기록으로 확인한다."""
    trip = to_confirmed(w)
    for _ in range(2):
        canceled_earlier(w, w.at("03:00:00"))
    w.sql("update party_members set member_id = 'M-P3' where participant_id like 'P2-%%'")  # 두 번 취소한 사람은 상대 대표다
    assert limit(w, "P3", "C-1043") == (2, True, w.z("14:00:00"))
    leave(w, trip_id=trip)
    assert limit(w, "P3", "C-1043") == (2, False, None)
    leave(w, who="P3", call="C-1043", trip_id=trip)
    for who, count in ("P2", 1), ("P3", 2):
        w.call(f"C-new-{who}", f"PA-new-{who}", w.at("13:05:00"), None, [(f"{who}-new", 0)], members={f"{who}-new": w.member(who)})
        assert limit(w, who, f"C-new-{who}") == (count, False, None)


def test_estimate_leaves_out_a_partly_absent_partner(w):  # noqa: F811
    """상대 일행이 한 명이라도 오지 않았으면 지금 하려는 취소도 세지 않는다. 우리 일행의 미탑승은 상관없다."""
    trip = to_confirmed(w)
    for _ in range(2):
        canceled_earlier(w, w.at("03:00:00"))
    rides = {}
    for who, call in ("P2", "C-1042"), ("P3", "C-1043"):
        party = w.one("select trip_party_id from trip_parties where trip_id = %s and call_id = %s", trip, call)
        w.sql("insert into trip_passengers (trip_party_id, participant_id) values (%s, %s) on conflict do nothing", party, who)
        rides[who] = w.one("select ride_id from trip_passengers where trip_party_id = %s and participant_id = %s", party, who)
    for who, expected in ("P2", (2, True, w.z("14:00:00"))), ("P3", (2, False, None)):
        w.add("trip_events", trip_id=trip, ride_id=rides[who], event_type="NO_SHOW", actor="DRIVER")
        assert limit(w) == expected


def booked_alone(w, monkeypatch):  # noqa: F811
    """기사를 기다리는 P2 회원의 단독 예약."""
    for module in cancellation, service:
        monkeypatch.setattr(module, "db", proposals.db)
    hold_alone(w)
    w.sql("update calls set mode = 'SOLO', scheduled_at = %s where call_id = 'C-1042'", w.at("13:15:00"))
    w.sql("update fare_policies set fare_rule = %s where policy_id = 'FARE-12'", Jsonb(RULE))
    return w.one("select reservation_id from calls where call_id = 'C-1042'")


def booking_limit(w, booked):  # noqa: F811
    """예약 상세가 알려 주는 (당일 자진 취소 횟수, 취소하면 제한되는지, 언제까지)."""
    found = asyncio.run(service.get_reservation(w.member("P2"), booked))
    return found["today_cancel_count"], found["will_be_restricted"], found["restricted_until"]


def cancel_booking(w, booked, fee):  # noqa: F811
    return asyncio.run(cancellation.cancel_reservation(
        w.member("P2"), booked, CancellationIn(reason="CHANGE_OF_PLAN", confirmed_fee_krw=fee), uuid.uuid4(), "hash"))


@pytest.mark.parametrize("past", [0, 2])
def test_canceled_reservation_is_counted(w, monkeypatch, past):  # noqa: F811
    """취소 시각은 접수가 잠그는 회원 행을 잠근 뒤에 읽는다. 그 전에 읽으면 제한이 시작된 뒤의 시각으로 새 예약이 접수된다.

    신고의 외래 키 확인(for key share)은 막지 않는다. 막으면 운행을 기다리는 신고와 서로 기다린다.
    """
    clock, is_locked = repo.clock, []

    async def read_clock(conn):
        is_locked.append([not w.sql(f"select 1 from members where member_id = %s for {how} skip locked", w.member("P2")) for how in ("update", "key share")])
        return await clock(conn)
    booked = booked_alone(w, monkeypatch)
    trip = confirm_by_hand(w)
    w.add("trip_passengers", trip_party_id=w.one("select trip_party_id from trip_parties where trip_id = %s", trip), participant_id="P2")
    for _ in range(past):
        canceled_earlier(w, w.at("03:00:00"))
    until = w.z("14:00:00") if past else None
    assert booking_limit(w, booked) == (past, past > 0, until)
    with monkeypatch.context() as m:
        m.setattr(repo, "clock", read_clock)
        done = cancel_booking(w, booked, 2000)
    assert (done["call_status"], done["restricted_until"]) == ("CANCELED", until) and is_locked == [[True, False]]
    assert cancel_booking(w, booked, 2000) == done  # 새 키로 다시 눌러도 같은 시각을 준다
    assert booking_limit(w, booked) == (None, None, None)
    assert [(r[0], r[5]) for r in restrictions(w)] == ([(w.member("P2"), w.at("14:00:00"))] if past else [])
    w.call("C-new", "PA-new", w.at("13:05:00"), None, [("P2-new", 0)], members={"P2-new": w.member("P2")})
    assert limit(w, call="C-new") == (past + 1, past > 0, until)


@pytest.mark.parametrize("status", [None, "REVOKED", "ACTIVE"])
def test_reservation_without_a_driver_is_not_counted(w, monkeypatch, status):  # noqa: F811
    """배차 전 예약 취소는 새로 막지 않고, 이미 막혀 있으면 안내와 같은 시각을 준다."""
    booked = booked_alone(w, monkeypatch)
    for _ in range(2):
        canceled_earlier(w, w.at("03:00:00"))
    if status:
        limited(w, status)
    until = w.z("14:00:00") if status == "ACTIVE" else None
    assert booking_limit(w, booked) == (2, status == "ACTIVE", until)
    assert cancel_booking(w, booked, 0)["restricted_until"] == until and [r[3] for r in restrictions(w)] == [status] * bool(status)


# --- 확정 뒤 출발 전

def test_one_party_leaves_and_the_other_keeps_the_car(w):  # noqa: F811
    trip = to_confirmed(w)
    leave(w, trip_id=trip, detail="비밀")
    assert w.statuses() == {"C-1042": "CANCELED", "C-1043": "CONFIRMED"}
    assert w.sql("select status, ended_at, cancel_reason from trips") == [("ASSIGNED", None, None)]
    assert w.sql("select call_id, left_at is not null from trip_parties order by call_id") == [("C-1042", True), ("C-1043", False)]
    assert w.sql("select status from reservations") == [("RESERVED",)] and w.sql("select duty_status from shifts") == [("ASSIGNED",)]
    told = w.events("group.party_canceled")
    assert [(e[1], e[2]) for e in told] == [("CALL", "C-1043"), ("SHIFT", "S-V1")]
    assert all(e[4] == {"trip_id": trip, "trip_status": "ASSIGNED", "remaining_passenger_count": 1} for e in told)
    assert w.events("dispatch.canceled") == w.events("trip.canceled") == [] and "비밀" not in str(w.events())


def test_last_party_ends_the_trip_once(w):  # noqa: F811
    trip = to_confirmed(w)
    leave(w, trip_id=trip)
    leave(w, "P3", "C-1043", trip_id=trip)
    assert w.sql("select status, cancel_reason, ended_at is not null from trips") == [("CANCELED", "ALL_PARTIES_CANCELED", True)]
    assert w.sql("select status from reservations") == [("RELEASED",)] and w.sql("select duty_status from shifts") == [("ONLINE",)]
    assert w.sql("select event_type from trip_events order by event_no") == [("ASSIGNED",), ("PARTY_CANCELED",), ("PARTY_CANCELED",), ("CANCELED",)]
    assert [(e[1], e[2], e[4]["reason"]) for e in w.events("dispatch.canceled")] == [
        ("CALL", "C-1043", "ALL_PARTIES_CANCELED"), ("SHIFT", "S-V1", "ALL_PARTIES_CANCELED")]
    (_, scope, scope_id, version, data), = w.events("trip.canceled")
    ended_at = w.one("select ended_at from trips")
    assert (scope, scope_id, version) == ("TRIP", trip, None)
    assert data == {"trip_id": trip, "status": "CANCELED", "ended_at": utc_z(ended_at), "reason": "ALL_PARTIES_CANCELED"} and w.events("trip.ended") == []
    assert w.statuses() == dict.fromkeys(CONFIRMED, "CANCELED")
    found = asyncio.run(_groups(w))
    assert found == {"open": [], "kept": []}


async def _groups(w):  # noqa: F811
    async with proposals.db.connection() as conn:
        return await search.waiting_groups(conn)


@pytest.mark.parametrize("change", ["update drivers set status = 'SUSPENDED' where driver_id = 'D-V1'",
                                    "update vehicles set status = 'SUSPENDED' where vehicle_id = 'V1'"], ids=["기사", "차량"])
def test_suspended_driver_does_not_go_back_online(w, change):  # noqa: F811
    trip = to_confirmed(w)
    w.sql(change)
    leave(w, trip_id=trip)
    leave(w, "P3", "C-1043", trip_id=trip)
    assert w.sql("select duty_status, offline_at is not null from shifts") == [("OFFLINE", True)] and w.count("trips", "status = 'CANCELED'") == 1


@pytest.mark.parametrize("change", ["update drivers set status = 'SUSPENDED' where driver_id = 'D-V1'",
                                    "update vehicles set status = 'SUSPENDED' where vehicle_id = 'V1'"], ids=["기사", "차량"])
def test_suspension_in_progress_is_waited_for(w, change):  # noqa: F811
    """마지막 취소와 정지가 겹쳤다. 정지가 저장되기를 기다렸다가 그 결과로 정한다."""
    trip = to_confirmed(w)
    leave(w, trip_id=trip)
    waiting = "select count(*) from pg_stat_activity where datname = current_database() and wait_event_type = 'Lock'"
    with ThreadPoolExecutor(1) as pool:
        with psycopg.connect(w.dsn) as other:  # 빠져나오면서 커밋한다
            other.execute(change)
            last = pool.submit(leave, w, "P3", "C-1043", trip_id=trip)
            until = time.monotonic() + 10
            while not w.one(waiting):
                assert time.monotonic() < until and not last.done(), "정지를 기다리지 않음"
                time.sleep(0.005)
        assert last.result(20)["call_status"] == "CANCELED"
    assert w.sql("select duty_status, offline_at is not null from shifts") == [("OFFLINE", True)] and len(w.events("trip.canceled")) == 1


def test_both_parties_cancel_at_once(w):  # noqa: F811
    trip = to_confirmed(w)
    done = race(w, leave(w, trip_id=trip, step=True), leave(w, "P3", "C-1043", trip_id=trip, step=True))
    assert [d["call_status"] for d in done] == ["CANCELED"] * 2
    assert w.sql("select status, version from trips") == [("CANCELED", 2)] and len(w.events("dispatch.canceled")) == 2


@pytest.mark.parametrize("is_cancel_first", [True, False], ids=["취소 먼저", "수락 먼저"])
def test_cancel_and_accept_at_once(w, is_cancel_first):  # noqa: F811
    """확정을 모르고 보낸 취소는 새 운행을 취소하지 않는다."""
    to_requested(w)
    steps = [leave(w, step=True), answer(w, "V1", step=True)]
    first, second = race(w, *(steps if is_cancel_first else steps[::-1]))
    if is_cancel_first:
        assert first["call_status"] == "CANCELED" and second["error"] == "PROPOSAL_CLOSED" and w.count("trips") == 0
        assert_nothing_held(w)
    else:
        assert first["outcome"] == "APPLIED" and second.error == "CALL_ALREADY_CONFIRMED" and w.statuses() == CONFIRMED


@pytest.mark.parametrize("is_cancel_first", [True, False], ids=["취소 먼저", "혜택 변경 먼저"])
def test_cancel_and_benefit_change_at_once_return_everything(w, monkeypatch, is_cancel_first):  # noqa: F811
    """둘 다 호출 줄을 기다린다. 어느 쪽이 먼저여도 취소한 사람에게 잡힌 혜택이 남지 않는다."""
    book_benefits(w, "P2")
    monkeypatch.setattr(payment_calls, "db", proposals.db)

    def change():
        body = CallBenefitsIn(coupon_id=None, point_amount=100)
        return asyncio.run(payment_calls.change_benefits(w.member("P2"), "C-1042", body, uuid.uuid4(), "benefit"))
    steps = [lambda: leave(w), change]
    waiting = "select count(*) from pg_stat_activity where datname = current_database() and wait_event_type = 'Lock'"
    with ThreadPoolExecutor(2) as pool:
        with psycopg.connect(w.dsn) as gate:
            gate.execute("select 1 from calls where call_id = 'C-1042' for update")
            jobs = []
            for step in steps if is_cancel_first else steps[::-1]:
                jobs.append(pool.submit(step))
                until = time.monotonic() + 10
                while w.one(waiting) < len(jobs):
                    assert time.monotonic() < until, "잠금을 기다리지 않음"
                    time.sleep(0.005)
        canceled, changed = jobs if is_cancel_first else jobs[::-1]
        assert canceled.result(timeout=20)["call_status"] == "CANCELED"
        if is_cancel_first:
            with pytest.raises(ApiError) as e:
                changed.result(timeout=20)
            assert e.value.error == "BENEFIT_NOT_APPLICABLE"
        else:
            assert changed.result(timeout=20)["point_amount"] == 100
    assert w.one("select sum(amount) from benefit_entries where participant_id = 'P2'") == 0
    assert w.count("benefit_entries", "action = 'RESERVE'") == w.count("benefit_entries", "action = 'RELEASE'") == (2 if is_cancel_first else 3)


def test_driver_screen_follows_the_trip_from_confirmation_to_the_last_cancellation(w):  # noqa: F811
    trip = to_confirmed(w)

    def seen():
        return run(w, lambda c: driver_trip._read(c, "D-V1", trip))
    told, = [e[4] for e in w.events("dispatch.assigned") if e[1] == "SHIFT"]
    first = seen()
    assert (first["status"], first["passenger_count"], first["party_count"], first["boarding_deadline_at"]) == ("ASSIGNED", 3, 2, None)
    same = ("stop_id", "sequence", "kind", "name", "lat", "lng")
    assert [(*(s[k] for k in same), s["arrive_at"]) for s in first["stops"]] == [(*(s[k] for k in same), s["eta"]) for s in told["stops"]]

    leave(w, trip_id=trip)
    left = seen()
    assert (left["status"], left["passenger_count"], left["party_count"]) == ("ASSIGNED", 1, 1)
    assert [s["stop_id"] for s in left["stops"]] == [first["stops"][0]["stop_id"], first["stops"][-1]["stop_id"]]
    assert left["state_version"] == first["state_version"] + 1 and "C-1042" not in str(left)

    leave(w, "P3", "C-1043", trip_id=trip)
    last = seen()
    assert (last["status"], last["cancel_reason"], last["passenger_count"], last["stops"], last["pickup"]) == ("CANCELED", "ALL_PARTIES_CANCELED", 0, [], None)
    assert last["canceled_at"] == utc_z(w.one("select ended_at from trips")) and last["entrance_name"] is last["pickup_at"] is last["estimated_income_krw"] is None


def test_crash_while_leaving_changes_nothing(w, monkeypatch):  # noqa: F811
    trip = to_confirmed(w)
    before = everything(w)

    async def crash(*args):
        raise RuntimeError
    with monkeypatch.context() as patch:
        patch.setattr(cancel.repo, "emit", crash)
        with pytest.raises(RuntimeError):
            leave(w, trip_id=trip)
    assert everything(w) == before and leave(w, trip_id=trip)["call_status"] == "CANCELED"


# --- API와 탑승·미탑승

@pytest.fixture
def server(api, monkeypatch):
    from core.db import db
    monkeypatch.setattr(cancel, "db", db)
    return api


def post(api, x, call, status=200, error=None, token=None, headers=None, **body):
    return api("POST", f"/customer/calls/{call.id}/cancellations", token or call.people[0].token, status, error, headers=headers or key(),
               json={"reason": "CHANGE_OF_PLAN", "confirmed_fee_krw": 0, "trip_id": x.id, **body})


def approved(api, x):
    """심사를 통과한 기사로 바꾼다. 승인된 기사만 운행이 끝난 뒤 다시 영업 중이 된다."""
    api.sql("update drivers set approval_status = 'APPROVED' where driver_id = (select driver_id from shifts where shift_id = %s)", x.driver.shift)
    return x


def ended(api, x):
    return api.sql("select t.status, t.cancel_reason, r.status, s.duty_status from trips t join reservations r on r.proposal_id = t.final_proposal_id"
                   " join shifts s using (shift_id) where trip_id = %s", x.id)[0]


def canceled_today(api, who):
    """새로 부른 호출에서 보는 당일 자진 취소 횟수."""
    call = make_call(api, 1)
    api.sql("update party_members set member_id = %s where participant_id = %s", who.id, call.people[0].participant)
    api.sql("update calls set status = 'REQUESTED' where call_id = %s", call.id)
    return api("GET", f"/customer/calls/{call.id}/cancellation-estimate", who.token)["today_cancel_count"]


def book_points(api, x):
    """운행에 탄 모두가 호출할 때 300포인트씩 잡아 둔 모습."""
    for call in x.calls:
        for p in call.people:
            api.sql("insert into benefit_entries (member_id, participant_id, kind, action, amount, request_key)"
                    " select member_id, participant_id, 'POINT', 'RESERVE', -300, participant_id || ':POINT:RESERVE'"
                    " from party_members where participant_id = %s", p.participant)


def points_returned(api, x):
    """호출마다 {돌려준 사람 수}."""
    return [api.sql("select count(*) from benefit_entries where action = 'RELEASE' and participant_id = any(%s)", [p.participant for p in c.people])[0][0]
            for c in x.calls]


def test_route_checks_the_request(server):
    x = make_trip(server, [2], [3])
    call = x.calls[0]
    server("POST", f"/customer/calls/{call.id}/cancellations", None, 401, "UNAUTHORIZED", json={})
    for wrong in ({"reason": "NO"}, {"confirmed_fee_krw": None}, {"confirmed_fee_krw": -1}, {"confirmed_fee_krw": "0"}, {"detail": 1}):
        post(server, x, call, 400, "INVALID_REQUEST", **wrong)
    post(server, x, call, 404, "CALL_NOT_FOUND", token=x.calls[1].people[0].token)
    same = key()
    first = post(server, x, call, headers=same)
    assert (first["call_status"], first["fee_krw"], first["restricted_until"]) == ("CANCELED", 0, None)
    assert post(server, x, call, headers=same) == first
    post(server, x, call, 409, "IDEMPOTENCY_KEY_REUSED", headers=same, reason="ETC")
    assert ended(server, x) == ("ASSIGNED", None, "RESERVED", "ASSIGNED")


def test_departed_trip_cannot_be_canceled(server):
    x = make_trip(server, [2], [3])
    arrive(server, x)
    for call in x.calls:
        board(server, x, call)
    post(server, x, x.calls[0], 409, "CALL_NOT_CANCELABLE")  # 이미 탔다
    start(server, x)
    post(server, x, x.calls[0], 409, "TRIP_ALREADY_STARTED")


@pytest.mark.parametrize("is_boarded", [True, False], ids=["이미 탐", "아직 안 탐"])
def test_cancel_and_departure_at_once(server, is_boarded):
    """출발한 운행에서는 아무도 빠지지 않는다. 타지 않은 일행이 있으면 취소가 끝난 뒤에만 출발한다."""
    x = make_trip(server, [2], [3])
    arrive(server, x)
    a, b = x.calls
    for call in x.calls if is_boarded else [b]:
        board(server, x, call)
    (left, why), (went, answer_) = together(
        server, (f"/customer/calls/{a.id}/cancellations", a.people[0].token, {"reason": "CHANGE_OF_PLAN", "confirmed_fee_krw": 0, "trip_id": x.id}),
        (f"/driver/trips/{x.id}/start", x.driver.token, {"state_version": version(server, x)}))
    if is_boarded:
        assert (left, went) == (409, 200) and why["error"] in ("CALL_NOT_CANCELABLE", "TRIP_ALREADY_STARTED")
    else:
        assert (left, went) == (200, 409) and answer_["error"] in ("BOARDING_NOT_COMPLETED", "STATE_VERSION_CONFLICT")
        start(server, x)
    assert server.sql("select t.status, y.left_at is null, coalesce(y.left_at < t.started_at, true) from trips t join trip_parties y using (trip_id)"
                      " where y.call_id = %s", a.id) == [("IN_PROGRESS", is_boarded, True)]
    kinds = [kind for kind, in server.sql("select event_type from trip_events where trip_id = %s", x.id)]
    assert (kinds.count("STARTED"), kinds.count("PARTY_CANCELED")) == (1, int(not is_boarded))


def test_everyone_absent_ends_the_trip_once(server):
    x = approved(server, make_trip(server, [2, 2], [3]))
    book_points(server, x)
    arrive(server, x)
    a, b = x.calls
    absent(server, x, a, a.people)
    assert points_returned(server, x) == [0, 0]  # 아직 끝나지 않은 운행이다
    absent(server, x, b, b.people)
    assert points_returned(server, x) == [2, 1]
    assert ended(server, x) == ("CANCELED", "ALL_NO_SHOW", "RELEASED", "ONLINE")
    assert server.sql("select ended_at is not null from trips where trip_id = %s", x.id) == [(True,)]
    assert server.sql("select left_at from trip_parties where trip_id = %s", x.id) == [(None,)] * 2
    assert [e[0] for e in events(server, a.id, b.id, x.driver.shift)].count("dispatch.canceled") == 3
    assert [e[0] for e in events(server, x.id)] == ["trip.canceled"]  # trip.ended는 정산할 운행에만 남긴다
    server("POST", f"/driver/calls/{b.id}/no-show", x.driver.token, 409, "PASSENGER_ALREADY_PROCESSED",
           json={"trip_id": x.id, "participant_ids": [p.participant for p in b.people], "is_contact_attempted": True})
    server("POST", f"/driver/calls/{b.id}/no-show", make_shift(server).token, 403, "NOT_ASSIGNED_DRIVER",
           json={"trip_id": x.id, "participant_ids": [p.participant for p in b.people], "is_contact_attempted": True})


def test_driver_who_lost_the_last_answer_can_read_how_the_trip_ended(server):
    """마지막 미탑승의 응답을 못 받고 다시 보내면 409다. 탑승 조회는 막히지만 운행 조회로 끝난 이유를 안다."""
    x = make_trip(server, [2])
    call = x.calls[0]
    arrive(server, x)
    absent(server, x, call, call.people)
    server("POST", f"/driver/calls/{call.id}/no-show", x.driver.token, 409, "PASSENGER_ALREADY_PROCESSED",
           json={"trip_id": x.id, "participant_ids": [p.participant for p in call.people], "is_contact_attempted": True})
    server("GET", f"/driver/calls/{call.id}/boarding", x.driver.token, 403, "NOT_ASSIGNED_DRIVER")
    seen = server("GET", f"/driver/trips/{x.id}", x.driver.token)
    assert (seen["trip_id"], seen["status"], seen["cancel_reason"], seen["stops"], seen["passenger_count"]) == (x.id, "CANCELED", "ALL_NO_SHOW", [], 0)
    server("GET", f"/driver/trips/{x.id}", make_shift(server).token, 403, "NOT_ASSIGNED_DRIVER")


# --- 이전 서버가 끝내지 않고 남긴 전원 미탑승 운행

def left_open(api, monkeypatch, *parties):
    """마지막 미탑승을 저장하고도 운행을 끝내지 않던 이전 서버가 남긴 모습."""
    async def nothing(*_):
        return False
    x = approved(api, make_trip(api, *parties))
    book_points(api, x)
    arrive(api, x)
    with monkeypatch.context() as m:
        m.setattr(cancel, "end_absent_trip", nothing)
        for call in x.calls:
            absent(api, x, call, call.people)
    assert ended(api, x) == ("ASSIGNED", None, "OCCUPIED", "ASSIGNED") and points_returned(api, x) == [0] * len(x.calls)
    return x


def on_db(*steps):
    """단계마다 새 연결로 동시에 실행한다."""
    from core.db import db

    async def one(step):
        async with await psycopg.AsyncConnection.connect(db.conninfo) as conn:
            return await step(conn)

    async def main():
        return await asyncio.gather(*[one(s) for s in steps])
    return asyncio.run(main())


def found(x):
    trips, = on_db(cancel.find_absent_trips)
    return next((t for t in trips if t["trip_id"] == x.id), None)


def test_trip_left_open_by_the_old_server_is_ended_once(server, monkeypatch):
    x = left_open(server, monkeypatch, [2, 2], [3])
    trip = found(x)
    assert sorted(on_db(*[lambda c: cancel.settle_absent_trip(c, trip)] * 2)) == [False, True]
    assert ended(server, x) == ("CANCELED", "ALL_NO_SHOW", "RELEASED", "ONLINE") and points_returned(server, x) == [2, 1]
    assert [e[0] for e in events(server, x.id)] == ["trip.canceled"]
    assert server.sql("select count(*) from trip_events where trip_id = %s and event_type = 'CANCELED'", x.id) == [(1,)]
    after = snapshot(server, x)
    assert found(x) is None and on_db(lambda c: cancel.settle_absent_trip(c, trip)) == [False] and snapshot(server, x) == after


def test_recovery_tool_only_shows_until_it_is_told_to_apply(server, monkeypatch, capsys):
    from core.db import db
    from tools import end_absent_trips
    monkeypatch.setenv("DATABASE_URL", db.conninfo)
    x = left_open(server, monkeypatch, [2])
    before = snapshot(server, x)
    assert asyncio.run(end_absent_trips.main(False)) == 0 and x.id in capsys.readouterr().out and snapshot(server, x) == before
    assert asyncio.run(end_absent_trips.main(True)) == 0 and ended(server, x)[0] == "CANCELED"
    capsys.readouterr()
    assert asyncio.run(end_absent_trips.main(True)) == 0 and x.id not in capsys.readouterr().out


def test_failed_recovery_changes_nothing_and_can_be_run_again(server, monkeypatch):
    x = left_open(server, monkeypatch, [2])
    trip, before = found(x), snapshot(server, x)

    async def broken(*_):
        raise RuntimeError
    with monkeypatch.context() as m:
        m.setattr(repo, "return_benefits", broken)
        with pytest.raises(RuntimeError):
            on_db(lambda c: cancel.settle_absent_trip(c, trip))
    assert snapshot(server, x) == before and points_returned(server, x) == [0] and events(server, x.id) == []
    assert on_db(lambda c: cancel.settle_absent_trip(c, trip)) == [True] and points_returned(server, x) == [1]


PARTY = "(select trip_party_id from trip_parties where call_id = %s)"


@pytest.mark.parametrize("change", [
    None,
    f"update trip_passengers set status = 'BOARDED' where trip_party_id = {PARTY}",
    "update calls set status = 'CONFIRMED' where call_id = %s",
    "update trip_parties set left_at = now() where trip_id = (select trip_id from trip_parties where call_id = %s)",
    f"update trip_passengers set trip_party_id = (select o.trip_party_id from trip_parties o join trip_parties y using (trip_id)"  # noqa: ISC004
    f" where y.trip_party_id = trip_passengers.trip_party_id and o.call_id <> y.call_id) where trip_party_id = {PARTY}",
], ids=["한 일행만 미탑승", "탄 승객", "남은 호출", "일행 없음", "승객 없음"])
def test_other_trips_are_not_recovered(server, monkeypatch, change):
    if change:
        x = left_open(server, monkeypatch, [2], [3])
        trip = found(x)
        server.sql(change, x.calls[1].id)
    else:
        x = make_trip(server, [2], [3])
        arrive(server, x)
        absent(server, x, x.calls[0], x.calls[0].people)
        trip = {"trip_id": x.id, "call_id": x.calls[0].id}
    before = snapshot(server, x)
    assert found(x) is None and on_db(lambda c: cancel.settle_absent_trip(c, trip)) == [False] and snapshot(server, x) == before


@pytest.mark.parametrize("is_absent", [True, False], ids=["전원 미탑승", "전원 취소"])
def test_starting_an_ended_trip_changes_nothing(server, is_absent):
    """모두 타지 않아 끝난 운행만 예전처럼 탑승한 승객이 없다고 답한다."""
    x = make_trip(server, [2])
    call = x.calls[0]
    arrive(server, x)
    if is_absent:
        absent(server, x, call, call.people)
    else:
        post(server, x, call)
    before = snapshot(server, x)
    for _ in range(2):
        start(server, x, 409, "NO_PASSENGER_BOARDED" if is_absent else "STATE_VERSION_CONFLICT")
    start(server, x, 409, "STATE_VERSION_CONFLICT", state_version=version(server, x) - 1)
    start(server, x, 403, "NOT_ASSIGNED_DRIVER", token=make_shift(server).token)
    assert snapshot(server, x) == before


def test_no_show_locks_every_call_and_the_driver_before_it_writes(server, monkeypatch):
    """근무를 바꾼 뒤에 상대 호출이나 기사를 잠그면 다른 처리와 순서가 뒤집힌다."""
    from boarding import passengers
    x = make_trip(server, [2], [3])
    arrive(server, x)
    process, taken = passengers._process, []

    async def check(*args):
        taken.extend(server.sql("select call_id from calls where call_id = any(%s) for update skip locked", [c.id for c in x.calls]))
        taken.extend(server.sql("select driver_id from drivers where driver_id = (select driver_id from shifts where shift_id = %s)"
                                " for update skip locked", x.driver.shift))
        return await process(*args)
    monkeypatch.setattr(passengers, "_process", check)
    absent(server, x, x.calls[1], x.calls[1].people)
    assert taken == []


def test_no_show_answer_has_the_latest_state(server):
    x = make_trip(server, [2])
    arrive(server, x)
    call = x.calls[0]
    server.sql("update trips set boarding_deadline_at = now() - interval '1 second' where trip_id = %s", x.id)
    data = server("POST", f"/driver/calls/{call.id}/no-show", x.driver.token,
                  json={"trip_id": x.id, "participant_ids": [call.people[0].participant], "is_contact_attempted": True})
    assert [(data["call_status"], data["state_version"])] == server.sql("select status, state_version from calls where call_id = %s", call.id)


@pytest.mark.parametrize("is_absent_first", [True, False], ids=["미탑승 먼저", "취소 먼저"])
def test_one_absent_and_one_canceled_ends_the_trip(server, is_absent_first):
    x = approved(server, make_trip(server, [2], [3]))
    book_points(server, x)
    arrive(server, x)
    gone, left = x.calls
    if is_absent_first:
        absent(server, x, gone, gone.people)
        assert ended(server, x)[0] == "ASSIGNED"  # 아직 확인하지 않은 일행이 있다
        post(server, x, left)
    else:
        post(server, x, left)
        absent(server, x, gone, gone.people)
    assert ended(server, x) == ("CANCELED", "ALL_NO_SHOW", "RELEASED", "ONLINE") and points_returned(server, x) == [1, 1]
    assert dict(server.sql("select call_id, status from calls where call_id = any(%s)", [gone.id, left.id])) == {gone.id: "NO_SHOW", left.id: "CANCELED"}
    # 상대가 오지 않아 한 취소는 세지 않는다. 먼저 취소했으면 상대가 나중에 오지 않았어도 1회다
    assert canceled_today(server, left.people[0]) == int(not is_absent_first)
    assert server.sql("select count(*) from trip_events where trip_id = %s and event_type = 'CANCELED'", x.id) == [(1,)]


@pytest.mark.parametrize("is_absent_first", [True, False], ids=["미탑승 먼저", "취소 먼저"])
def test_canceling_after_some_of_the_partner_party_did_not_come_is_not_counted(server, is_absent_first):
    """마감 뒤 상대 일행 일부가 오지 않아 한 취소는 세지 않는다(기능 85). 먼저 취소했으면 1회다."""
    x = approved(server, make_trip(server, [2, 2], [3]))
    arrive(server, x)
    gone, left = x.calls
    steps = [lambda: absent(server, x, gone, gone.people[:1]), lambda: post(server, x, left)]
    for step in steps if is_absent_first else reversed(steps):
        step()
    assert server.sql("select status from calls where call_id = %s", gone.id) == [("CONFIRMED",)]  # 나머지는 아직 탈 수 있다
    assert canceled_today(server, left.people[0]) == int(not is_absent_first)


def test_boarded_party_keeps_the_trip(server):
    x = make_trip(server, [2], [3], [4])
    book_points(server, x)
    arrive(server, x)
    a, b, c = x.calls
    board(server, x, a)
    absent(server, x, b, b.people)
    post(server, x, c)
    assert ended(server, x) == ("ASSIGNED", None, "OCCUPIED", "ASSIGNED")
    assert points_returned(server, x) == [0, 0, 1]  # 운행이 이어지면 미탑승한 사람의 혜택은 정산이 돌려준다
    start(server, x)


def test_canceled_party_loses_the_pin_and_contact(server):
    x = make_trip(server, [2], [3])
    call = x.calls[0]
    post(server, x, call)
    server("GET", f"/driver/calls/{call.id}/messages", x.driver.token, 403, "NOT_ASSIGNED_DRIVER")
    server("GET", f"/driver/calls/{x.calls[1].id}/messages", x.driver.token)
