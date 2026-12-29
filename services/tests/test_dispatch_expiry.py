"""최초 미배정 대기 만료 (TIM-04, #271). 아무것에도 묶이지 않은 즉시 호출은 한도부터 무료로 끝난다. 실제 Postgres가 있어야 돈다 (DATABASE_URL).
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

from dispatch import cancel, expiry, service
from dispatch import repository as repo
from dispatch.basis import JobBasis
from matching import proposals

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
    "update calls set scheduled_at = wait_limit_at where call_id = 'C-1042'",
    "update calls set wait_limit_at = null where call_id = 'C-1042'",
    "update calls set status = 'CANCELED' where call_id = 'C-1042'",
], ids=["시간 예약", "마감 없음", "이미 끝남"])
def test_calls_outside_the_first_wait_are_left_alone(w, change):  # noqa: F811
    due(w)
    w.sql(change)
    was = w.statuses()["C-1042"]
    w.set("13:10:00")
    assert expire(w) == 1 and w.statuses() == {"C-1042": was, "C-1043": "UNMATCHED"}


def test_call_waiting_on_a_job_does_not_use_up_the_limit(w):  # noqa: F811
    """작업에 묶인 호출은 그 소유 경로에 두고, 뒤의 만료 호출은 limit 안에서 처리한다."""
    register(w)
    due(w)
    w.sql("update calls set dispatch_job_id = null where call_id = 'C-1043'")
    w.set("13:10:00")
    assert run(w, lambda c: cancel.close_expired_waiting(c, limit=1)) == 1
    assert w.statuses() == {"C-1042": "REQUESTED", "C-1043": "UNMATCHED"}
    assert expire(w) == 0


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
