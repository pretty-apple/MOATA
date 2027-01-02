"""최초 미배정 대기 만료 (TIM-04, #271·#337). 아무것에도 묶이지 않은 즉시 호출은 한도부터, 단독 예약은 예약 시각부터 무료로 끝난다.
실제 Postgres가 있어야 돈다 (DATABASE_URL).
"""
import asyncio
import os
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from test_call_create import customer, payments, post, solo  # noqa: F401
from test_dispatch_cancel import leave
from test_dispatch_proposal import linked, to_proposed  # noqa: F401
from test_dispatch_requests import answer, book_benefits, returned, to_requested
from test_dispatch_store import dsn, race, register, run, w  # noqa: F401
from test_fare_estimates import road  # noqa: F401
from test_reservations import FROM, TO, book, edit, fare, look
from test_reservations import cancel as cancel_reservation

from accounts.customer import KOREA

from dispatch import cancel, expiry, service
from dispatch import repository as repo
from dispatch.basis import JobBasis
from matching import proposals
from reservations import service as reservations
from reservations.schemas import Place

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
ENDED = {"C-1042": "UNMATCHED", "C-1043": "UNMATCHED"}
WAITING = {"C-1042": "REQUESTED", "C-1043": "REQUESTED"}
ALL_BACK = {"P1": 2, "P2": 2, "P3": 2}

CLOSE = "update proposals set status = 'CLOSED', close_reason = 'NO_DRIVER'"
UNHOLD = "delete from dispatch_member_holds"
FREE_BAY = "update reservations set status = 'RELEASED'"
CLOSE_REQUEST = "update driver_requests set closed_at = now(), close_reason = 'NO_DRIVER'"
LOOSE = "update calls set status = 'REQUESTED', mode = 'SOLO', active_proposal_id = null, dispatch_job_id = null"


@pytest.fixture
def same_db(linked, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cancel, "db", proposals.db)


def due(w, clock="13:10:00", mode="SOLO"):  # noqa: F811
    w.sql("update calls set wait_limit_at = %s", w.at(clock))
    if mode:
        w.sql("update calls set mode = %s", mode)


def expire(w, step=False):  # noqa: F811
    return cancel.close_expired_waiting if step else run(w, cancel.close_expired_waiting)


def recover(w):  # noqa: F811
    async def go(conn):
        return await expiry.settle(conn) + await cancel.close_expired_waiting(conn)
    return go


def notices(w):  # noqa: F811
    return sorted(key for _, _, key, _, _ in w.events("call.unmatched"))


def state(w):  # noqa: F811
    tables = ("calls", "call_events", "outbox", "benefit_entries", "trips", "driver_requests", "reservations")
    return [w.sql(f"select t::text from {table} t order by 1") for table in tables]


def marks(w):  # noqa: F811
    return w.sql("select call_id, dispatch_generation, state_version from calls order by call_id")


@pytest.mark.parametrize("clock", ["13:10:00", "13:10:01"], ids=["정각", "직후"])
@pytest.mark.parametrize("mode", ["SOLO", "PARTY_ONLY", "EXTERNAL_POOL"])
def test_never_assigned_call_ends_free_at_the_limit_once(w, mode, clock):  # noqa: F811
    book_benefits(w, "P1", "P2", "P3")
    due(w, mode=mode)
    before = marks(w)

    w.set("13:09:59")
    assert expire(w) == 0 and w.statuses() == WAITING and notices(w) == [] and marks(w) == before

    w.set(clock)
    assert expire(w) == 2 and w.statuses() == ENDED
    assert returned(w) == ALL_BACK and notices(w) == ["C-1042", "C-1043"] and w.count("payments") == 0
    assert marks(w) == [(call, generation + 1, version + 1) for call, generation, version in before]
    assert w.sql("select before_status, after_status, reason, actor from call_events where after_status = 'UNMATCHED'") == [
        ("REQUESTED", "UNMATCHED", "WAIT_EXPIRED", "SYSTEM")] * 2

    after = state(w)
    assert expire(w) == 0 and state(w) == after


@pytest.mark.usefixtures("same_db")
def test_pool_matching_answer_moves_from_wait_expired_to_ended(w):  # noqa: F811
    """한도가 지나면 정리 전에도 끝난 대기로 보이고, 정리한 뒤에는 끝난 호출로 보인다. 둘 다 기존 값이다."""
    due(w, mode=None)

    def seen():
        found = asyncio.run(proposals.read_matching(w.member("P2"), "C-1042"))
        return found["call_status"], found["matching_status"], found["remaining_seconds"]
    w.set("13:09:59")
    assert seen() == ("REQUESTED", "SEARCHING", 1)
    w.set("13:10:00")
    assert seen() == ("REQUESTED", "WAIT_EXPIRED", 0)
    assert expire(w) == 2 and seen() == ("UNMATCHED", "ENDED", 0) and notices(w) == ["C-1042", "C-1043"]


@pytest.mark.parametrize("change", [
    "update calls set scheduled_at = wait_limit_at + interval '30 seconds' where call_id = 'C-1042'",
    "update calls set wait_limit_at = null where call_id = 'C-1042'",
    "update calls set status = 'CANCELED' where call_id = 'C-1042'",
], ids=["예약 시각 전", "마감 없음", "이미 끝남"])
def test_calls_outside_the_first_wait_are_left_alone(w, change):  # noqa: F811
    due(w)
    w.sql(change)
    was = w.statuses()["C-1042"]
    w.set("13:10:00")
    assert expire(w) == 1 and w.statuses() == {"C-1042": was, "C-1043": "UNMATCHED"}


def test_call_waiting_on_a_job_does_not_use_up_the_limit(w):  # noqa: F811
    """답을 기다리는 작업에 묶인 호출은 그 소유 경로에 두고, 뒤의 만료 호출은 limit 안에서 처리한다."""
    register(w)
    answer_by(w, "13:10:01")
    due(w)
    w.sql("update calls set dispatch_job_id = null where call_id = 'C-1043'")
    w.set("13:10:00")
    assert run(w, lambda c: cancel.close_expired_waiting(c, limit=1)) == 1
    assert w.statuses() == {"C-1042": "REQUESTED", "C-1043": "UNMATCHED"}
    assert expire(w) == 0


def answer_by(w, clock):  # noqa: F811
    w.sql("update dispatch_jobs set request_body = jsonb_set(request_body, '{deadline}', to_jsonb(%s::text))", w.z(clock))


@pytest.mark.parametrize("clock", ["13:09:59", "13:10:00"], ids=["지난 작업", "작업 마감 정각"])
def test_a_job_past_its_deadline_does_not_keep_the_call_waiting(w, clock):  # noqa: F811
    register(w)
    answer_by(w, clock)
    due(w)
    w.set("13:09:59")
    assert expire(w) == 0  # 대기 한도 전에는 작업이 지났어도 끝내지 않는다
    w.set("13:10:00")
    assert (expire(w), expire(w)) == (2, 0)
    assert set(w.statuses().values()) == {"UNMATCHED"} and w.count("calls", "dispatch_job_id is not null") == 0


@pytest.mark.usefixtures("same_db")
@pytest.mark.parametrize("released, expired", [
    ((UNHOLD, FREE_BAY, CLOSE_REQUEST), 0),
    ((CLOSE, FREE_BAY, CLOSE_REQUEST), 0),
    ((CLOSE, UNHOLD, CLOSE_REQUEST), 0),
    ((CLOSE, UNHOLD, FREE_BAY), 0),
    ((CLOSE, UNHOLD, FREE_BAY, CLOSE_REQUEST), 2),
], ids=["제안이 살아 있음", "참여자 점유가 남음", "칸 점유가 남음", "기사 요청이 열림", "모두 풀림"])
def test_nothing_still_held_is_ended_around_its_owner(w, released, expired):  # noqa: F811
    """호출이 REQUESTED로 보여도 제안·참여자·칸·기사 요청 중 하나라도 잡혀 있으면 그 소유 경로가 먼저 푼다."""
    to_requested(w)
    w.sql(LOOSE)
    for query in released:
        w.sql(query)
    due(w)
    w.set("13:10:00")
    assert expire(w) == expired and w.statuses() == (ENDED if expired else WAITING)


@pytest.mark.usefixtures("same_db")
@pytest.mark.parametrize("trip, reason, has_left, booked, expired", [
    ("ASSIGNED", None, False, False, 0),
    ("CANCELED", None, True, False, 0),
    ("CANCELED", "ALL_NO_SHOW", True, False, 0),
    ("CANCELED", "DRIVER_CANCELED", False, False, 0),
    ("CANCELED", "DRIVER_CANCELED", True, True, 2),
    ("CANCELED", "DRIVER_CANCELED", True, False, 2),
], ids=["활성 운행", "사유 없음", "다른 사유", "아직 참여 중", "재대기한 시간 예약", "기사 취소 재대기"])
def test_only_a_driver_cancel_waits_again(w, trip, reason, has_left, booked, expired):  # noqa: F811
    to_requested(w)
    assert answer(w, "V1")["outcome"] == "APPLIED"
    for query in (LOOSE, FREE_BAY, UNHOLD):
        w.sql(query)
    w.sql("update trips set status = %s, cancel_reason = %s", trip, reason)
    if has_left:
        w.sql("update trip_parties set left_at = now()")
    due(w)
    if booked:
        w.sql("update calls set scheduled_at = wait_limit_at")
    w.set("13:10:00")
    assert expire(w) == expired and w.statuses() == (ENDED if expired else WAITING)


def test_two_workers_end_each_call_once(w):  # noqa: F811
    book_benefits(w, "P1", "P2", "P3")
    due(w)
    w.set("13:10:00")
    assert sorted(race(w, expire(w, step=True), expire(w, step=True))) == [0, 2]
    assert returned(w) == ALL_BACK and notices(w) == ["C-1042", "C-1043"]


def test_limit_passing_while_waiting_for_the_lock_counts(w):  # noqa: F811
    due(w)
    w.set("13:09:59")
    assert race(w, expire(w, step=True), meanwhile=lambda: w.set("13:10:00")) == [2]
    assert w.statuses() == ENDED


@pytest.mark.usefixtures("same_db")
@pytest.mark.parametrize("is_cancel_first", [True, False], ids=["취소 먼저", "만료 먼저"])
def test_customer_cancel_and_expiry_end_the_call_once(w, is_cancel_first):  # noqa: F811
    book_benefits(w, "P1", "P2", "P3")
    due(w)
    w.set("13:10:00")
    steps = [leave(w, step=True), expire(w, step=True)]
    results = race(w, *(steps if is_cancel_first else steps[::-1]))
    canceled, count = results if is_cancel_first else results[::-1]
    assert w.statuses() == {"C-1042": "CANCELED" if is_cancel_first else "UNMATCHED", "C-1043": "UNMATCHED"}
    assert returned(w) == ALL_BACK
    if is_cancel_first:
        assert canceled["call_status"] == "CANCELED" and count == 1 and notices(w) == ["C-1043"]
    else:
        assert canceled.error == "CALL_NOT_CANCELABLE" and count == 2 and notices(w) == ["C-1042", "C-1043"]


@pytest.mark.parametrize("is_expiry_first", [True, False], ids=["만료 먼저", "등록 먼저"])
def test_expired_call_is_not_registered_again(w, is_expiry_first):  # noqa: F811
    due(w)
    w.set("13:09:59")
    request = w.j["request"]

    async def read(c):
        async with c.transaction():
            return await repo.load_calls(c, [x["call_id"] for x in request["calls"]])
    calls = run(w, read)
    expected = {i: (x["version"], x["route_version"], x["dispatch_generation"]) for i, x in calls.items()}

    def enroll(c):
        return service.register_job(c, request, expected, basis=JobBasis.of(request, calls))
    steps = [expire(w, step=True), enroll]
    results = race(w, *(steps if is_expiry_first else steps[::-1]), meanwhile=lambda: w.set("13:10:00"))
    count, enrolled = results if is_expiry_first else results[::-1]
    assert count == 2 and enrolled["outcome"] != "APPLIED" and w.statuses() == ENDED and w.count("dispatch_jobs") == 0


@pytest.mark.usefixtures("same_db")
def test_accepting_before_the_limit_stays_assigned(w):  # noqa: F811
    to_requested(w)
    due(w, "13:04:30", mode=None)
    w.set("13:04:29")
    assert answer(w, "V1")["outcome"] == "APPLIED"
    w.set("13:04:30")
    assert run(w, recover(w)) == 0 and w.count("trips", "status = 'ASSIGNED'") == w.count("reservations", "status = 'RESERVED'") == 1
    assert notices(w) == []


@pytest.mark.usefixtures("same_db")
@pytest.mark.parametrize("order", ["수락 먼저", "만료 먼저", "잠금 대기 중 마감"])
def test_accept_at_the_limit_never_leaves_a_trip_beside_a_free_end(w, order):  # noqa: F811
    to_requested(w)
    due(w, "13:04:30", mode=None)
    w.set("13:04:29" if order == "잠금 대기 중 마감" else "13:04:30")
    steps = [answer(w, "V1", step=True), recover(w)]
    if order == "만료 먼저":
        steps.reverse()
    results = race(w, *steps, meanwhile=lambda: w.set("13:04:30"))
    assert not any(isinstance(r, psycopg.Error) for r in results), results
    run(w, recover(w))
    assert w.statuses() == ENDED and w.count("trips") == 0 and notices(w) == ["C-1042", "C-1043"]
    assert w.count("driver_requests", "closed_at is null and decision is null") == w.count("reservations", "status <> 'RELEASED'") == 0

    after = state(w)
    assert answer(w, "V1")["outcome"] != "APPLIED" and state(w) == after


def test_failed_notice_changes_nothing_and_is_retried(w, monkeypatch):  # noqa: F811
    book_benefits(w, "P1", "P2", "P3")
    due(w)
    w.set("13:10:00")
    before = state(w)

    async def broken(*_):
        raise RuntimeError
    with monkeypatch.context() as m:
        m.setattr(repo, "tell_unmatched", broken)
        with pytest.raises(RuntimeError):
            expire(w)
    assert state(w) == before
    assert expire(w) == 2 and returned(w) == ALL_BACK and notices(w) == ["C-1042", "C-1043"]


def test_member_can_call_again_and_log_out_after_the_wait_ends(api):
    """접수·로그아웃을 막는 것은 끝나지 않은 호출이다. 만료가 저장되면 둘 다 풀린다."""
    def sweep():
        async def go():
            async with await psycopg.AsyncConnection.connect(api.conn.info.dsn, password=api.conn.info.password) as conn:
                return await cancel.close_expired_waiting(conn)
        return asyncio.run(go())

    def expire_call(who):
        call = post(api, who, solo(api, who))["call_id"]
        api("DELETE", "/customer/auth/sessions/current", who.token, 409, "ACTIVE_CALL_EXISTS")
        post(api, who, solo(api, who), 409, "ACTIVE_CALL_EXISTS")
        api.sql("update calls set wait_limit_at = %s where call_id = %s", datetime.now(timezone.utc) - timedelta(seconds=1), call)
        post(api, who, solo(api, who), 409, "ACTIVE_CALL_EXISTS")  # 한도가 지나도 저장하기 전에는 진행 중이다
        sweep()
        assert api.sql("select status from calls where call_id = %s", call) == [("UNMATCHED",)]

    again, leaving = customer(api), customer(api)
    expire_call(again)
    post(api, again, solo(api, again))
    expire_call(leaving)
    api("DELETE", "/customer/auth/sessions/current", leaving.token)


def booked(w, wait="13:09:00", scheduled="13:09:40", taxi="MEDIUM", mode="SOLO"):  # noqa: F811
    """예약 저장값. wait_limit_at은 접수 시각에 남은 분(내림)을 더한 값이라 예약 시각보다 최대 1분 이르다."""
    due(w, wait, mode)
    w.sql("update calls set requested_at = %s, scheduled_at = %s", w.at("13:00:00"), w.at(scheduled))
    w.sql("update call_conditions set taxi_type = %s", taxi)


@pytest.mark.parametrize("clock", ["13:09:40", "13:09:41", "13:30:00"], ids=["정각", "직후", "지난 잔여분"])
@pytest.mark.parametrize("taxi", ["MEDIUM", "DELUXE"])
def test_unassigned_reservation_ends_free_at_the_scheduled_time_once(w, taxi, clock):  # noqa: F811
    book_benefits(w, "P1", "P2", "P3")
    booked(w, taxi=taxi)

    w.set("13:09:39")  # 분을 내린 마감은 지났지만 예약 시각 전이다
    assert expire(w) == 0 and w.statuses() == WAITING and notices(w) == []

    w.set(clock)
    assert expire(w) == 2 and w.statuses() == ENDED
    assert returned(w) == ALL_BACK and notices(w) == ["C-1042", "C-1043"] and w.count("payments") == 0
    after = state(w)
    assert expire(w) == 0 and state(w) == after


@pytest.mark.parametrize("over", [
    {"wait": "13:08:40"},
    {"wait": "13:09:41"},
    {"wait": "13:09:30"},
    {"mode": "EXTERNAL_POOL"},
], ids=["마감이 1분 넘게 이름", "마감이 예약 시각 뒤", "접수 시각과 안 맞는 마감", "단독 아님"])
def test_reservation_with_contradicting_basis_is_left_alone(w, over):  # noqa: F811
    booked(w, **over)
    w.set("13:30:00")
    assert expire(w) == 0 and w.statuses() == WAITING


def test_reservation_moved_while_waiting_for_the_lock_is_kept(w):  # noqa: F811
    booked(w)
    w.set("13:09:40")

    def move():
        w.sql("update calls set scheduled_at = %s, wait_limit_at = %s", w.at("13:20:30"), w.at("13:20:00"))
    assert race(w, expire(w, step=True), meanwhile=move) == [0]
    assert w.statuses() == WAITING


def sweep(api):
    async def go():
        async with await psycopg.AsyncConnection.connect(api.conn.info.dsn, password=api.conn.info.password) as conn:
            return await cancel.close_expired_waiting(conn)
    return asyncio.run(go())


def booked_at(monkeypatch, requested):
    """예약 접수·변경이 보는 시각만 고정한다. 만료 처리는 실제 DB 시각을 쓴다."""
    async def clock(conn):
        return requested
    monkeypatch.setattr(reservations, "clock", clock)


def test_member_can_call_again_after_an_unassigned_reservation_ends(api, road, monkeypatch):  # noqa: F811
    """실제 예약 신청과 변경이 저장한 값으로 만료한다. 활성 호출 검사는 그대로다."""
    requested = datetime(2026, 12, 1, 12, 0, 20, tzinfo=KOREA)
    booked_at(monkeypatch, requested)
    who = customer(api)
    reserved = book(api, who, scheduled_at=(requested + timedelta(minutes=30, seconds=20)).isoformat())
    moved = requested + timedelta(minutes=10, seconds=20)  # 12:10:40, 마감은 12:10:20
    edit(api, who, reserved, scheduled_at=moved.isoformat(), confirmed_fare_estimate_krw=fare(moved))
    assert api.sql("select scheduled_at - wait_limit_at from calls where call_id = %s", reserved["call_id"]) == [(timedelta(seconds=20),)]
    post(api, who, solo(api, who), 409, "ACTIVE_CALL_EXISTS")

    assert sweep(api) >= 1
    assert look(api, who, reserved)["status"] == "UNMATCHED"
    assert api.sql("select count(*) from call_events where call_id = %s and after_status = 'UNMATCHED'", reserved["call_id"]) == [(1,)]
    cancel_reservation(api, who, reserved, 0, 409, "RESERVATION_ALREADY_ENDED")
    post(api, who, solo(api, who))


def test_reservation_before_its_time_stays_and_a_cancel_first_is_kept(api, road, monkeypatch):  # noqa: F811
    requested = datetime(2099, 1, 1, 12, 0, 20, tzinfo=KOREA)
    booked_at(monkeypatch, requested)
    who = customer(api)
    reserved = book(api, who, scheduled_at=(requested + timedelta(minutes=10, seconds=20)).isoformat())
    sweep(api)
    assert look(api, who, reserved)["status"] == "REQUESTED"
    post(api, who, solo(api, who), 409, "ACTIVE_CALL_EXISTS")
    cancel_reservation(api, who, reserved, 0)
    sweep(api)
    assert look(api, who, reserved)["status"] == "CANCELED"


def test_two_workers_end_each_reservation_once(w):  # noqa: F811
    book_benefits(w, "P1", "P2", "P3")
    booked(w)
    w.set("13:09:40")
    assert sorted(race(w, expire(w, step=True), expire(w, step=True))) == [0, 2]
    assert returned(w) == ALL_BACK and notices(w) == ["C-1042", "C-1043"]


@pytest.mark.parametrize("writer, status", [("변경", "REQUESTED"), ("취소", "CANCELED"), ("수락", "CONFIRMED")])
def test_reservation_written_while_expiry_waits_on_the_row_is_kept(w, monkeypatch, writer, status):  # noqa: F811
    """공통 잠금 없이 행만 쥔 쓰기다. 변경·취소는 실제 저장 함수를 쓰고, 예약 수락 경로는 아직 없어 상태 쓰기로 대신한다."""
    booked(w)
    w.set("13:09:40")

    async def change(conn):
        booked_at(monkeypatch, w.at("13:09:40"))
        version, = w.sql("select version from calls where call_id = 'C-1042'")[0]
        await reservations._change(conn, "C-1042", version, w.at("13:20:30"), Place(**FROM), Place(**TO), 10000)

    async def cancel_it(conn):
        call = await repo.row(conn, "select c.*, m.participant_id from calls c join party_members m using (party_id)"
                                    " where c.call_id = 'C-1042' and m.role = 'REPRESENTATIVE' for update of c")
        at = w.at("13:09:40")
        await repo.end_call(conn, call, at, canceled=repo.Canceled("C-1042", "CHANGE_OF_PLAN", None, at))

    async def accept(conn):
        await conn.execute("update calls set status = 'CONFIRMED' where call_id = 'C-1042'")

    async def while_held(conn):
        async def other():
            async with await psycopg.AsyncConnection.connect(w.dsn) as mine:
                return await cancel.close_expired_waiting(mine)
        async with conn.transaction():
            await {"변경": change, "취소": cancel_it, "수락": accept}[writer](conn)
            task = asyncio.create_task(other())
            waiting = "select count(*) from pg_stat_activity where datname = current_database() and wait_event_type = 'Lock'"
            for _ in range(1000):
                if w.one(waiting):
                    break
                await asyncio.sleep(0.01)
            assert w.one(waiting) and not task.done(), "행 잠금을 기다리지 않음"
        return await task

    assert run(w, while_held) == 1
    assert w.statuses() == {"C-1042": status, "C-1043": "UNMATCHED"} and notices(w) == ["C-1043"]
    if writer == "변경":
        for clock in ("13:20:00", "13:20:29"):  # 새로 저장한 마감은 지났지만 새 예약 시각 전이다
            w.set(clock)
            assert expire(w) == 0 and w.statuses()["C-1042"] == "REQUESTED"
        w.set("13:20:30")
        assert expire(w) == 1 and w.statuses() == ENDED


# 만료 조건 문자열만 가상 행에 대고 판정한다. 스키마·데이터·쓰기가 없고, 잠금·종료·통지·새 접수는 확인하지 않는다
VIRTUAL = """
    with trip_parties(call_id, trip_id, left_at) as (select null::text, null::text, null::timestamptz where false),
         trips(trip_id, cancel_reason, assigned_at, trip_no) as (select null::text, null::text, null::timestamptz, null::int where false),
         dispatch_jobs(job_id, request_body) as (select null::text, null::jsonb where false),
         dispatch_member_holds(call_id) as (select null::text where false),
         offer_parties(proposal_id, call_id) as (select null::text, null::text where false),
         proposals(proposal_id, status) as (select null::text, null::text where false),
         reservations(proposal_id, status) as (select null::text, null::text where false),
         driver_requests(proposal_id, closed_at, decision) as (select null::text, null::timestamptz, null::text where false),
         calls(call_id, status, mode, requested_at, scheduled_at, wait_limit_at, dispatch_job_id, active_proposal_id) as
           (select 'C', 'REQUESTED', %(mode)s::text, %(requested)s::timestamptz, %(scheduled)s::timestamptz, %(wait)s::timestamptz, null::text, null::text)
    select count(*) from calls c where """


def at(clock):
    return clock and datetime.fromisoformat(f"2026-12-29T{clock}+00:00")


@pytest.mark.parametrize("mode, scheduled, wait, now, is_due", [
    ("SOLO", "13:09:40", "13:09:00", "13:09:00", False),
    ("SOLO", "13:09:40", "13:09:00", "13:09:39.999999", False),
    ("SOLO", "13:09:40", "13:09:00", "13:09:40", True),
    ("SOLO", "13:09:40", "13:09:00", "13:09:40.000001", True),
    ("SOLO", "13:09:40", "13:09:00", "18:00:00", True),
    ("SOLO", "13:09:00", "13:09:00", "13:09:00", True),
    ("SOLO", "13:09:40", "13:08:40", "18:00:00", False),
    ("SOLO", "13:09:40", "13:09:41", "18:00:00", False),
    ("SOLO", "13:09:40", None, "18:00:00", False),
    ("EXTERNAL_POOL", "13:09:40", "13:09:00", "18:00:00", False),
    ("PARTY_ONLY", "13:09:40", "13:09:00", "18:00:00", False),
    ("SOLO", None, "13:10:00", "13:09:59", False),
    ("EXTERNAL_POOL", None, "13:10:00", "13:10:00", True),
], ids=["분 내림 마감 정각", "예약 직전", "예약 정각", "예약 직후", "지난 잔여분", "초 없는 예약 정각", "마감이 1분 이름", "마감이 예약 뒤",
        "마감 없음", "외부 동승 예약", "일행 예약", "즉시 직전", "즉시 정각"])
def test_due_condition_on_virtual_rows(mode, scheduled, wait, now, is_due, requested="13:00:00"):
    assert "clock_timestamp()" in cancel.EXPIRED_WAITING
    query = VIRTUAL + cancel.EXPIRED_WAITING.replace("clock_timestamp()", "%(now)s::timestamptz")
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        values = {"mode": mode, "requested": at(requested), "scheduled": at(scheduled), "wait": at(wait), "now": at(now)}
        assert conn.execute(query, values).fetchone()[0] == int(is_due)


@pytest.mark.parametrize("requested, wait, is_due", [
    ("13:00:20", "13:10:20", True),
    ("13:00:20", "13:10:00", False),
    ("13:00:20", None, False),
    ("13:20:00", "13:10:00", False),
], ids=["접수+분 내림", "초를 버린 잘못된 마감", "마감 없음", "접수가 예약 뒤"])
def test_due_condition_needs_the_saved_wait_to_match_the_request_time(requested, wait, is_due):
    test_due_condition_on_virtual_rows("SOLO", "13:10:40", wait, "18:00:00", is_due, requested)
