"""#291 끝난 제안의 대상 호출을 다음 세대에 한 번만 등록할지 판정. DB를 쓰지 않는다."""
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import psycopg
import pytest
from test_dispatch_proposal import reply, to_proposed
from test_dispatch_research_eligibility import A, B, EXCLUDED, GROUPS, NOW as ENDED_AT, calls, closed
from test_dispatch_store import dsn, run, w  # noqa: F401

from dispatch import repository as repo
from dispatch.matching_port import DispatchPort
from dispatch.reregistration import judge, plan, reread
from matching import proposals

NOW = datetime(2026, 12, 29, 7, 0, tzinfo=timezone.utc)
needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
LATER, PAST = NOW + timedelta(minutes=5), NOW - timedelta(seconds=1)
TARGET = SimpleNamespace(call_id="C-1", dispatch_generation=4)  # #289 Target. 세대는 해제 직후 값이다


def call(**changes):
    return {"call_id": "C-1", "status": "REQUESTED", "dispatch_generation": 4, "wait_limit_at": LATER, "active_proposal_id": None,
            "dispatch_job_id": None, "has_member_hold": False, "has_bay_hold": False, "has_assignment": False} | changes


def job(deadline=LATER, calls=("C-1",), job_id="J-2", body_id=None):
    return {"job_id": job_id, "request_body": {"job_id": body_id or job_id, "deadline": deadline.isoformat(),
                                               "calls": [{"call_id": c} for c in calls]}}


def step(c=None, j=None, target=TARGET, proposal_id="P-1"):
    found = judge(proposal_id, target, call() if c is None else c, j, NOW)
    return found.action, found.reason


def linked(**changes):
    return call(dispatch_job_id="J-2", dispatch_generation=5, **changes)


def test_a_call_left_unowned_after_the_release_is_registered_once():
    found = judge("P-1", TARGET, call(), None, NOW)
    assert (found.action, found.generation) == ("REGISTER", 4)
    # 등록하면 세대가 올라가고 작업이 붙는다. 같은 인계를 다시 받으면 그 작업을 돌려준다
    again = judge("P-1", TARGET, linked(), job(), NOW)
    assert (again.action, again.job_id, again.generation) == ("REPLAY", "J-2", 5)


@pytest.mark.parametrize("changes, reason", [
    ({"status": "PROVISIONAL", "active_proposal_id": "P-2", "dispatch_generation": 6}, "HELD"),
    ({"status": "CONFIRMED", "dispatch_generation": 6}, "ASSIGNED"), ({"status": "BOARDED", "dispatch_generation": 7}, "ASSIGNED"),
], ids=["다른 제안 확보", "확정", "탑승"])
def test_a_call_that_already_moved_on_is_replayed(changes, reason):
    assert step(call(**changes)) == ("REPLAY", reason)


@pytest.mark.parametrize("c, j, reason", [
    (call(dispatch_generation=6), None, "GENERATION_PASSED"),
    (linked(), job(deadline=NOW), "JOB_EXPIRED"), (linked(), job(deadline=PAST), "JOB_EXPIRED"),
], ids=["연결 없이 세대만 지남", "새 작업 마감 정각", "새 작업 마감 뒤"])
def test_a_late_handoff_never_touches_a_newer_generation(c, j, reason):
    assert step(c, j) == ("STALE", reason)


@pytest.mark.parametrize("status", ["CANCELED", "UNMATCHED", "COMPLETED", "NO_SHOW"])
def test_an_ended_call_is_not_registered(status):
    assert step(call(status=status, wait_limit_at=PAST)) == ("DONE", status)


@pytest.mark.parametrize("limit", [NOW, PAST], ids=["정각", "지남"])
def test_the_wait_limit_goes_to_expiry_even_with_leftovers(limit):
    assert step(call(wait_limit_at=limit)) == ("EXPIRE", "WAIT_EXPIRED")
    assert step(call(wait_limit_at=limit, has_bay_hold=True)) == ("EXPIRE", "WAIT_EXPIRED")
    assert step(linked(wait_limit_at=limit), job()) == ("EXPIRE", "WAIT_EXPIRED")


@pytest.mark.parametrize("status", ["PROVISIONAL", "REQUESTED"])
def test_a_call_still_owned_by_the_ended_proposal_waits_for_the_release(status):
    assert step(call(status=status, active_proposal_id="P-1", dispatch_generation=3)) == ("BLOCKED", "NOT_DETACHED")


@pytest.mark.parametrize("name", ["has_member_hold", "has_bay_hold", "has_assignment"])
def test_leftover_holds_block_registration(name):
    assert step(call(**{name: True})) == ("BLOCKED", "HELD")


@pytest.mark.parametrize("c, j, reason", [
    (call(dispatch_job_id="J-X"), job(job_id="J-X"), "OWNER_MISMATCH"),
    (call(active_proposal_id="P-2", status="PROVISIONAL"), None, "OWNER_MISMATCH"),
    (call(status="CONFIRMED"), None, "OWNER_MISMATCH"),
    (call(status="PROVISIONAL", dispatch_generation=6), None, "OWNER_MISMATCH"),
    (call(dispatch_generation=3), None, "BASIS_INSUFFICIENT"),
    (call(wait_limit_at=None), None, "MISSING_LIMIT"),
    (linked(), None, "JOB_MISMATCH"), (linked(), job(job_id="J-9"), "JOB_MISMATCH"), (linked(), job(calls=("C-9",)), "JOB_MISMATCH"),
    (linked(), {"job_id": "J-2", "request_body": {"job_id": "J-2", "calls": [{"call_id": "C-1"}]}}, "JOB_MISMATCH"),
    (linked(), job(body_id="J-9"), "JOB_MISMATCH"),
    (linked(), {"job_id": "J-2", "request_body": {"deadline": LATER.isoformat(), "calls": [{"call_id": "C-1"}]}}, "JOB_MISMATCH"),
], ids=["같은 세대 작업", "같은 세대 다른 제안", "같은 세대 확정", "제안 없는 임시배정", "세대 역행", "한도 없음",
        "작업 없음", "다른 작업", "다른 호출 작업", "마감 없음", "본문 ID 불일치", "본문 ID 없음"])
def test_contradicting_evidence_is_held_back(c, j, reason):
    assert step(c, j) == ("BLOCKED", reason)


def test_a_pool_job_that_includes_the_call_replays():
    assert step(linked(), job(calls=("C-1", "C-2")))[0] == "REPLAY"


@pytest.mark.parametrize("kw", [
    {"proposal_id": ""}, {"target": SimpleNamespace(call_id="C-2", dispatch_generation=4)},
    {"target": SimpleNamespace(call_id="C-1", dispatch_generation=True)}, {"target": None},
    {"c": {"call_id": "C-1"}}, {"c": call(wait_limit_at=datetime(2026, 12, 29, 7, 5))},
], ids=["제안 ID 없음", "다른 호출", "세대 형식", "대상 없음", "호출 칸 누락", "시간대 없음"])
def test_incomplete_input_is_held_back(kw):
    assert step(**kw) == ("BLOCKED", "BASIS_INSUFFICIENT")


# #289 실제 판정과 잇기


def handoff(state=None, jobs=None, proposal=None, groups=GROUPS):
    return plan(proposal or closed(), state or calls(), jobs or {}, EXCLUDED, groups, ENDED_AT)


def registered(call_id, generation):
    """call_id를 다음 세대로 등록한 뒤의 값."""
    return ({"dispatch_generation": generation, "dispatch_job_id": "J-2"},
            {call_id: {"job_id": "J-2", "request_body": {"job_id": "J-2", "deadline": "2026-12-29T14:10:00+00:00",
                                                         "calls": [{"call_id": call_id}]}}})


def test_both_targets_of_a_refusal_are_registered():
    got = handoff()
    assert got.blocked is None and got.skipped == {}
    assert {i: (s.action, s.generation) for i, s in got.steps.items()} == {A: ("REGISTER", 4), B: ("REGISTER", 7)}


def test_a_second_delivery_replays_the_registered_one_and_registers_the_other():
    changes, jobs = registered(A, 5)
    got = handoff(calls(a=changes), jobs)
    assert (got.steps[A].action, got.steps[A].job_id) == ("REPLAY", "J-2")
    assert got.steps[B].action == "REGISTER" and got.skipped == {}


def test_what_289_leaves_out_stays_out():
    got = handoff(groups={"open": [A], "kept": []})
    assert list(got.steps) == [A] and got.skipped == {B: "NOT_OPEN"}


def test_a_blocked_judgement_registers_nothing():
    got = handoff(proposal=closed(status="OPEN"))
    assert (got.blocked, got.steps, got.skipped) == ("CLOSE_NOT_SAVED", {}, {})


# 저장된 종료를 잠금 안에서 다시 읽는다. A의 실제 거절 경로를 거친다


@pytest.fixture
def a_side(w, monkeypatch):  # noqa: F811
    @asynccontextmanager
    async def connection():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            yield conn
    monkeypatch.setattr(proposals, "db", SimpleNamespace(connection=connection))
    proposals.connect_dispatch(DispatchPort())
    yield w
    proposals.connect_dispatch(None)


def reread_plan(w, released=None):  # noqa: F811
    pid = w.pid()
    if released is None:  # 해제 직후 값을 넘겨받은 것으로 둔다
        released = dict(w.sql("select call_id, dispatch_generation from calls"))

    async def go(conn):
        async with conn.transaction():
            await repo.lock(conn)
            return await reread(conn, pid, released)
    return run(w, go)


def declined(w):  # noqa: F811
    to_proposed(w)
    reply(w, "P2")
    reply(w, "P3", "DECLINED")


@needs_db
def test_a_saved_rejection_registers_each_released_call(a_side):
    declined(a_side)
    got = reread_plan(a_side)
    assert got.blocked is None and {i: s.action for i, s in got.steps.items()} == {"C-1042": "REGISTER", "C-1043": "REGISTER"}


@needs_db
@pytest.mark.parametrize("broken", [
    None, "delete from dispatch_events where kind = 'HOLD_RELEASE_REQUESTED'",
    "update dispatch_events set version = version + 1 where kind = 'HOLD_RELEASE_REQUESTED'",
    "update dispatch_events set notified_at = null where kind = 'HOLD_RELEASE_REQUESTED'",
], ids=["아직 열림", "해제 기록 없음", "버전 다름", "미완료"])
def test_nothing_is_planned_before_both_records_are_saved(a_side, broken):
    if broken:
        declined(a_side)
        a_side.sql(broken)
    else:
        to_proposed(a_side)
    got = reread_plan(a_side)
    assert (got.blocked, got.steps) == ("CLOSE_NOT_SAVED", {})


@needs_db
def test_without_the_released_generation_nothing_is_planned(a_side):
    declined(a_side)
    assert reread_plan(a_side, {}).blocked == "BASIS_INSUFFICIENT"


@needs_db
def test_a_passed_generation_is_not_registered_twice(a_side):
    declined(a_side)
    released = dict(a_side.sql("select call_id, dispatch_generation from calls"))
    a_side.sql("update calls set dispatch_generation = dispatch_generation + 1 where call_id = 'C-1042'")
    got = reread_plan(a_side, released)
    assert got.steps.get("C-1042") is None and got.skipped["C-1042"] == "STALE_GENERATION"
    assert got.steps["C-1043"].action == "REGISTER"
