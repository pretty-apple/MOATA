"""#291 끝난 제안의 대상 호출을 다음 세대에 한 번만 등록한다. 판정은 DB 없이, 저장과 등록은 실제 Postgres로 본다."""
import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import psycopg
import pytest
from test_dispatch_proposal import close, reply, to_agreed, to_proposed
from test_dispatch_rematch import left_alone, linked, rematch_now  # noqa: F401
from test_dispatch_research_eligibility import A, B, EXCLUDED, GROUPS, NOW as ENDED_AT, calls, closed
from test_dispatch_requests import to_requested
from test_dispatch_store import dsn, run, w  # noqa: F401

from dispatch import cancel, registration, rematch_handoff, reregistration
from dispatch import repository as repo
from dispatch.matching_port import DispatchPort
from dispatch.reregistration import Plan, Step, judge, pending, plan, record_release, register, reread
from dispatch.schemas import CancelIn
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


def owned(**changes):
    return call(dispatch_job_id="J-2", dispatch_generation=5, **changes)


def test_a_call_left_unowned_after_the_release_is_registered_once():
    found = judge("P-1", TARGET, call(), None, NOW)
    assert (found.action, found.generation) == ("REGISTER", 4)
    # 등록하면 세대가 올라가고 작업이 붙는다. 같은 인계를 다시 받으면 그 작업을 돌려준다
    again = judge("P-1", TARGET, owned(), job(), NOW)
    assert (again.action, again.job_id, again.generation) == ("REPLAY", "J-2", 5)


@pytest.mark.parametrize("changes, reason", [
    ({"status": "PROVISIONAL", "active_proposal_id": "P-2", "dispatch_generation": 6}, "HELD"),
    ({"status": "CONFIRMED", "dispatch_generation": 6}, "ASSIGNED"), ({"status": "BOARDED", "dispatch_generation": 7}, "ASSIGNED"),
], ids=["다른 제안 확보", "확정", "탑승"])
def test_a_call_that_already_moved_on_is_replayed(changes, reason):
    assert step(call(**changes)) == ("REPLAY", reason)


@pytest.mark.parametrize("c, j, reason", [
    (call(dispatch_generation=6), None, "GENERATION_PASSED"),
    (owned(), job(deadline=NOW), "JOB_EXPIRED"), (owned(), job(deadline=PAST), "JOB_EXPIRED"),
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
    assert step(owned(wait_limit_at=limit), job()) == ("EXPIRE", "WAIT_EXPIRED")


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
    (owned(), None, "JOB_MISMATCH"), (owned(), job(job_id="J-9"), "JOB_MISMATCH"), (owned(), job(calls=("C-9",)), "JOB_MISMATCH"),
    (owned(), {"job_id": "J-2", "request_body": {"job_id": "J-2", "calls": [{"call_id": "C-1"}]}}, "JOB_MISMATCH"),
    (owned(), job(body_id="J-9"), "JOB_MISMATCH"),
    (owned(), {"job_id": "J-2", "request_body": {"deadline": LATER.isoformat(), "calls": [{"call_id": "C-1"}]}}, "JOB_MISMATCH"),
], ids=["같은 세대 작업", "같은 세대 다른 제안", "같은 세대 확정", "제안 없는 임시배정", "세대 역행", "한도 없음",
        "작업 없음", "다른 작업", "다른 호출 작업", "마감 없음", "본문 ID 불일치", "본문 ID 없음"])
def test_contradicting_evidence_is_held_back(c, j, reason):
    assert step(c, j) == ("BLOCKED", reason)


def test_a_pool_job_that_includes_the_call_replays():
    assert step(owned(), job(calls=("C-1", "C-2")))[0] == "REPLAY"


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


# 해제 직후 세대 저장과 한 번 등록. A의 종료 거래가 record_release를 부른다. 아래 record_after_close는 다시 불러도 더 남지 않는다

BOTH_IDS = ["C-1042", "C-1043"]


def record_after_close(w, ids=BOTH_IDS):  # noqa: F811
    pid = w.pid()

    async def go(conn):
        async with conn.transaction():
            await record_release(conn, pid, ids)
    run(w, go)
    return pid


def recorded(w):  # noqa: F811
    return w.sql("select call_id, reason from dispatch_events where kind = 'CALL_RELEASED' order by call_id")


def prepared(w, job_id="J-291"):  # noqa: F811
    source = w.j["request"]
    places = {c["call_id"]: c["pickup_candidates"] for c in source["calls"]}
    costs = {"route_cost_version": source["route_cost_version"], "route_costs": source["route_costs"],
             "dropoff_ids": {r["participant_id"]: r["dropoff_id"] for s in source["party_snapshots"] for r in s["participants"]}}
    return run(w, lambda c: registration.prepare(c, job_id, BOTH_IDS, places, costs, 30))


def register_with(w, pid, request, expected):  # noqa: F811
    return run(w, lambda c: register(c, pid, request, expected))


def owners(w):  # noqa: F811
    return w.sql("select call_id, dispatch_job_id, dispatch_generation from calls order by call_id")


@needs_db
def test_the_generation_right_after_the_release_is_saved_once(a_side):
    declined(a_side)
    record_after_close(a_side)
    record_after_close(a_side)
    current = a_side.sql("select call_id, dispatch_generation::text from calls order by call_id")
    assert recorded(a_side) == current


@needs_db
@pytest.mark.parametrize("end, reason", [
    (declined, "REP_REJECTED"), (lambda w: (to_proposed(w), w.set("13:04:47"), close(w)), "REP_TIMEOUT"),
], ids=["거절", "무응답"])
def test_closing_the_proposal_saves_the_released_generations(a_side, end, reason):
    end(a_side)
    assert a_side.sql("select status, close_reason from proposals") == [("CLOSED", reason)]
    assert recorded(a_side) == a_side.sql("select call_id, dispatch_generation::text from calls order by call_id")
    assert run(a_side, pending) == [a_side.pid()]


def leave(w, monkeypatch, who="P2", call="C-1042"):  # noqa: F811
    monkeypatch.setattr(cancel, "db", proposals.db)
    asked = CancelIn(reason="CHANGE_OF_PLAN", confirmed_fee_krw=0)
    asyncio.run(cancel.cancel_call(w.member(who), call, asked, uuid.uuid4(), "hash"))


@needs_db
@pytest.mark.parametrize("step", [to_proposed, to_agreed, to_requested], ids=["제안", "인계 전", "기사 요청 뒤"])
def test_a_cancellation_saves_only_the_partner(a_side, monkeypatch, step):
    step(a_side)
    leave(a_side, monkeypatch)
    assert recorded(a_side) == a_side.sql("select call_id, dispatch_generation::text from calls where call_id = 'C-1043'")
    assert run(a_side, pending) == [a_side.pid()]
    got = reread_plan(a_side, {c: int(g) for c, g in recorded(a_side)})
    assert (got.blocked, {i: s.action for i, s in got.steps.items()}, got.skipped) == (None, {"C-1043": "REGISTER"}, {})


@needs_db
def test_a_partner_that_cancels_later_is_not_looked_for(a_side, monkeypatch):
    to_requested(a_side)
    leave(a_side, monkeypatch)
    leave(a_side, monkeypatch, "P3", "C-1043")
    assert run(a_side, pending) == []
    assert reread_plan(a_side).blocked == "CANCELLER_UNKNOWN"


@needs_db
def test_a_cancellation_that_fails_to_save_the_generation_is_undone(a_side, monkeypatch):
    async def broken(*args):
        raise RuntimeError
    to_requested(a_side)
    before = owners(a_side)
    with monkeypatch.context() as patch:
        patch.setattr(reregistration, "record_release", broken)
        with pytest.raises(RuntimeError):
            leave(a_side, patch)
    assert a_side.sql("select status from proposals") == [("DRIVER_PENDING",)] and owners(a_side) == before


@needs_db
def test_a_close_that_fails_to_save_the_generations_is_undone(a_side, monkeypatch):
    async def broken(*args):
        raise RuntimeError
    to_proposed(a_side)
    before = owners(a_side)
    with monkeypatch.context() as patch:
        patch.setattr(reregistration, "record_release", broken)
        with pytest.raises(RuntimeError):
            reply(a_side, "P2", "DECLINED")
    assert a_side.sql("select status from proposals") == [("REP_PENDING",)] and owners(a_side) == before


@needs_db
def test_nothing_is_saved_while_the_proposal_is_open(a_side):
    to_proposed(a_side)
    record_after_close(a_side)
    assert recorded(a_side) == []


@needs_db
def test_the_saved_generation_registers_both_calls_once(a_side):
    declined(a_side)
    pid = record_after_close(a_side)
    assert run(a_side, pending) == [pid]
    request, expected = prepared(a_side)

    assert register_with(a_side, pid, request, expected)["outcome"] == "APPLIED"
    after = owners(a_side)

    assert [job for _, job, _ in after] == ["J-291", "J-291"]
    assert register_with(a_side, pid, request, expected)["outcome"] == "REPLAY"
    assert owners(a_side) == after and run(a_side, pending) == []


@needs_db
def test_a_second_job_after_registration_is_a_replay(a_side):
    declined(a_side)
    pid = record_after_close(a_side)
    assert register_with(a_side, pid, *prepared(a_side))["outcome"] == "APPLIED"
    after = owners(a_side)

    got = register_with(a_side, pid, *prepared(a_side, "J-291-again"))

    assert (got["outcome"], got["data"]) == ("REPLAY", {"job_ids": ["J-291"]})
    assert owners(a_side) == after


@needs_db
def test_a_call_that_moved_to_a_later_generation_is_not_registered(a_side):
    declined(a_side)
    pid = record_after_close(a_side)
    a_side.sql("update calls set dispatch_generation = dispatch_generation + 1 where call_id = 'C-1042'")
    before = owners(a_side)

    got = register_with(a_side, pid, *prepared(a_side))

    assert (got["outcome"], got["error"]) == ("REJECTED", "STALE_GENERATION")
    assert owners(a_side) == before


@needs_db
def test_without_a_record_nothing_is_registered(a_side):
    declined(a_side)
    a_side.sql("delete from dispatch_events where kind = 'CALL_RELEASED'")
    before = owners(a_side)

    got = register_with(a_side, a_side.pid(), *prepared(a_side))

    assert got["error"] == "BASIS_INSUFFICIENT" and owners(a_side) == before


@pytest.mark.parametrize("call_ids, outcome, error", [
    (["C-1"], "REPLAY", None), (["C-1", "C-3"], "REJECTED", "PARTLY_REGISTERED"),
], ids=["대상만", "다른 대기 호출이 섞임"])
def test_a_replay_never_hides_an_unregistered_call(monkeypatch, call_ids, outcome, error):
    class Conn:
        @asynccontextmanager
        async def transaction(self):
            yield

    async def nothing(*args):
        return None

    async def done(conn, proposal_id, released=None):
        return Plan(None, {"C-1": Step("REPLAY", generation=5, job_id="J-1")}, {})
    monkeypatch.setattr(repo, "lock", nothing)
    monkeypatch.setattr(repo, "row", nothing)
    monkeypatch.setattr(reregistration, "reread", done)
    request = {"job_id": "J-2", "calls": [{"call_id": i} for i in call_ids]}

    got = asyncio.run(register(Conn(), "P-1", request, {}))

    assert (got["outcome"], got["error"]) == (outcome, error)


# 커밋 뒤 회차와 #294 재탐색 등록

class Fake:
    """저장 조회와 등록을 대신한다. 시각과 저장 값은 테스트가 바꾼다."""

    def __init__(self, monkeypatch, **changes):
        self.now, self.registered, self.prepared, self.holds = ENDED_AT, [], [], []
        self.saved = {"status": "REQUESTED", "dispatch_generation": 7, "is_owned": False, "active_proposal_id": None,
                      "wait_limit_at": ENDED_AT + timedelta(minutes=10), "cancel_reason": "PARTY_REMATCH",
                      "canceled_at": ENDED_AT - timedelta(minutes=1)} | changes
        self.during = lambda: None
        self.first_limit = ENDED_AT + timedelta(minutes=10)

        async def nothing(conn, *args):
            return None

        async def row(conn, query, *values):
            if query == reregistration.FIRST_LIMIT:
                return {"until": self.first_limit}
            assert query == reregistration.REMATCH
            return dict(self.saved)

        async def rematch_until(conn, call_ids):
            return min(self.saved["canceled_at"] + timedelta(minutes=5), self.saved["wait_limit_at"])

        async def rows(conn, query, *values):
            return self.holds

        async def load_calls(conn, ids):
            return {i: {"people": []} for i in ids}

        async def no_holders(conn, calls):
            return set()

        async def clock(conn):
            return self.now

        async def prepare(conn, job_id, call_ids, places, costs, seconds):
            self.prepared.append((job_id, seconds))
            request = registration.search.MatchRequest(job_id=job_id, deadline=(self.now + timedelta(seconds=seconds)).isoformat())
            request.basis = None
            return request, {i: (1, 1, self.saved["dispatch_generation"]) for i in call_ids}

        async def register_open(conn, request, expected, groups, *, basis=None):
            self.registered.append(request["job_id"])
            self.saved["is_owned"] = True
            return {"outcome": "APPLIED"}
        for owner, name, fake in ((repo, "lock", nothing), (repo, "row", row), (repo, "rows", rows), (repo, "load_calls", load_calls),
                                  (repo, "find_member_holders", no_holders), (repo, "clock", clock), (registration, "prepare", prepare),
                                  (registration, "register_open", register_open), (reregistration.search, "rematch_until", rematch_until)):
            monkeypatch.setattr(owner, name, fake)

    @asynccontextmanager
    async def connect(self):
        class Conn:
            @asynccontextmanager
            async def transaction(self):
                yield
        yield Conn()

    async def supply(self, ids):
        self.during()
        return ids, {}, {}, 30

    def rematch(self, generation=7, supply=None):
        return asyncio.run(reregistration.register_rematch(self.connect, supply or self.supply, "C-1", generation))


def test_a_released_rematch_call_is_registered_once_across_restarts(monkeypatch):
    f = Fake(monkeypatch)
    assert f.rematch() == {"outcome": "APPLIED"} and f.rematch() is None
    assert f.registered == ["JOB-RM-C-1-7"]


def test_the_reply_deadline_never_passes_the_rematch_window(monkeypatch):
    f = Fake(monkeypatch, canceled_at=ENDED_AT - timedelta(minutes=4, seconds=50))
    assert f.rematch() and f.prepared == [("JOB-RM-C-1-7", 10)]


@pytest.mark.parametrize("changes", [
    {"cancel_reason": "DRIVER_CANCELED"}, {"canceled_at": None}, {"canceled_at": ENDED_AT - timedelta(minutes=5)},
    {"wait_limit_at": ENDED_AT}, {"wait_limit_at": None}, {"status": "CANCELED"}, {"dispatch_generation": 8},
    {"is_owned": True}, {"active_proposal_id": "P-9"},
], ids=["다른 사유", "취소 시각 없음", "5분 정각", "대기 마감 정각", "마감 없음", "취소됨", "세대 변화", "작업 있음", "제안 있음"])
def test_an_ineligible_rematch_call_is_left_alone(monkeypatch, changes):
    f = Fake(monkeypatch, **changes)
    assert f.rematch() is None and f.registered == [] and f.prepared == []


def test_a_call_that_is_still_held_is_left_alone(monkeypatch):
    f = Fake(monkeypatch)
    f.holds = [{"one": 1}]
    assert f.rematch() is None and f.registered == []


@pytest.mark.parametrize("changes", [{"dispatch_generation": 8}, {"status": "CANCELED"}, {"is_owned": True}],
                         ids=["세대", "취소", "다른 작업"])
def test_a_change_while_costs_are_collected_registers_nothing(monkeypatch, changes):
    f = Fake(monkeypatch)
    f.during = lambda: f.saved.update(changes)
    assert f.rematch() is None and f.registered == []


def test_a_failed_supply_is_picked_up_next_round(monkeypatch):
    f = Fake(monkeypatch)

    async def missing(ids):
        return None
    assert f.rematch(supply=missing) is None and f.registered == []
    assert f.rematch() == {"outcome": "APPLIED"}


@needs_db
def test_a_restarted_round_registers_the_released_calls_once(a_side):
    declined(a_side)
    pid = record_after_close(a_side)
    source = a_side.j["request"]
    places = {c["call_id"]: c["pickup_candidates"] for c in source["calls"]}
    costs = {"route_cost_version": source["route_cost_version"], "route_costs": source["route_costs"],
             "dropoff_ids": {r["participant_id"]: r["dropoff_id"] for s in source["party_snapshots"] for r in s["participants"]}}

    async def supply(ids):
        return ids, places, costs, 30

    def round_once():
        return run(a_side, lambda _conn: reregistration.run_released(proposals.db.connection, supply))[0]

    assert round_once()[pid]["outcome"] == "APPLIED"
    after = owners(a_side)
    assert round_once() == {} and owners(a_side) == after


def test_a_companions_wait_limit_bounds_the_deadline(monkeypatch):
    f = Fake(monkeypatch)
    f.first_limit = ENDED_AT + timedelta(seconds=7)
    assert f.rematch() and f.prepared == [("JOB-RM-C-1-7", 7)]


def test_a_window_that_closes_while_costs_are_collected_registers_nothing(monkeypatch):
    f = Fake(monkeypatch)
    f.during = lambda: setattr(f, "now", ENDED_AT + timedelta(minutes=5))
    assert f.rematch() is None and f.registered == []


@needs_db
def test_the_rematch_query_reads_the_stored_trip_and_ignores_an_expired_job(w):  # noqa: F811
    trip = w.add("trips", shift_id="S-V1", final_proposal_id=w.add(
        "proposals", pickup_at=w.at("13:00:00"), expires_at=w.at("13:00:00"), status="CLOSED", close_reason="NO_DRIVER",
        route_plan="{}", entrance="동문"), status="CANCELED", cancel_reason="PARTY_REMATCH", ended_at=w.at("13:01:00"), plate_shown="V1")
    proposal = w.one("select final_proposal_id from trips where trip_id = %s", trip)
    for call_id, rep in (("C-1042", "P2"), ("C-1043", "P3")):
        w.add("offer_parties", proposal_id=proposal, call_id=call_id, rep_id=rep, solo_est=2, pooled_est=1, cap=20000, detour=0, wait=0)
        w.add("trip_parties", trip_id=trip, accepted_proposal_id=proposal, call_id=call_id, pin_ref="pin", current_rep_id=rep,
              left_at=w.at("13:01:00"))
    w.sql("update calls set status = 'CANCELED' where call_id = 'C-1043'")
    w.sql("insert into dispatch_jobs (job_id, request_body) values ('J-old', '{\"deadline\": \"2000-01-01T00:00:00+00:00\"}')")
    w.sql("update calls set dispatch_job_id = 'J-old' where call_id = 'C-1042'")

    async def read(conn):
        async with conn.transaction():
            return await repo.row(conn, reregistration.REMATCH, "C-1042")
    got = run(w, read)
    assert got["cancel_reason"] == "PARTY_REMATCH" and got["canceled_at"] is not None and got["is_owned"] is False


@needs_db
def test_a_side_that_ended_at_release_does_not_block_the_partner(a_side):
    declined(a_side)
    a_side.sql("update calls set status = 'UNMATCHED' where call_id = 'C-1043'")
    pid = record_after_close(a_side)
    assert [c for c, _ in recorded(a_side)] == BOTH_IDS
    got = reread_plan(a_side, {c: int(g) for c, g in recorded(a_side)})
    assert got.steps["C-1042"].action == "REGISTER" and got.skipped["C-1043"] == "NOT_WAITING"
    assert run(a_side, pending) == [pid]


@needs_db
def test_an_expired_job_does_not_keep_a_call_past_its_wait_limit(a_side):
    declined(a_side)
    pid = record_after_close(a_side)
    assert register_with(a_side, pid, *prepared(a_side))["outcome"] == "APPLIED"
    a_side.sql("update dispatch_jobs set request_body = jsonb_set(request_body, '{deadline}', '\"2000-01-01T00:00:00+00:00\"')")
    a_side.sql("update calls set wait_limit_at = clock_timestamp() - interval '1 second'")
    assert run(a_side, cancel.close_expired_waiting) == 2
    assert a_side.sql("select distinct status from calls where call_id = any(array['C-1042', 'C-1043'])") == [("UNMATCHED",)]


class Tracked:
    """열려 있는 연결 수를 센다."""

    def __init__(self, w):  # noqa: F811
        self.w, self.open = w, 0

    @asynccontextmanager
    async def __call__(self):
        async with await psycopg.AsyncConnection.connect(self.w.dsn) as conn:
            self.open += 1
            try:
                yield conn
            finally:
                self.open -= 1


def supplier(w, connect, call_ids=None, seconds=30, meanwhile=None):  # noqa: F811
    source = w.j["request"]
    places = {c["call_id"]: c["pickup_candidates"] for c in source["calls"]}
    costs = {"route_cost_version": source["route_cost_version"], "route_costs": source["route_costs"],
             "dropoff_ids": {r["participant_id"]: r["dropoff_id"] for s in source["party_snapshots"] for r in s["participants"]}}

    async def supply(ids):
        assert connect.open == 0, "공급을 기다리는 동안 DB 연결을 쥐고 있음"
        if meanwhile:
            meanwhile()
        return call_ids or ids, places, costs, seconds
    return supply


def run_round(w, **kw):  # noqa: F811
    connect = Tracked(w)
    return run(w, lambda _conn: reregistration.run_released(connect, supplier(w, connect, **kw)))[0]


def job_bodies(w):  # noqa: F811
    return dict(w.sql("select job_id, request_body from dispatch_jobs where job_id like 'JOB-R%%'"))


@needs_db
@pytest.mark.parametrize("moved", [
    "update calls set status = 'UNMATCHED' where call_id = 'C-1043'",
    "insert into dispatch_jobs (job_id, request_body) select 'J-live', jsonb_build_object('job_id', 'J-live', 'deadline',"
    " clock_timestamp() + interval '1 minute', 'calls', '[{\"call_id\": \"C-1043\"}]'::jsonb);"
    " update calls set dispatch_job_id = 'J-live', dispatch_generation = dispatch_generation + 1 where call_id = 'C-1043'",
], ids=["끝난 상대", "이미 다른 작업이 맡은 상대"])
def test_a_partner_put_back_by_the_supply_does_not_block_the_target(a_side, moved):
    declined(a_side)
    pid = record_after_close(a_side)
    a_side.sql(moved)
    assert run_round(a_side, call_ids=BOTH_IDS)[pid]["outcome"] == "APPLIED"
    (body,) = job_bodies(a_side).values()
    assert [c["call_id"] for c in body["calls"]] == ["C-1042"]


@needs_db
def test_the_job_deadline_stays_within_the_first_wait_limit(a_side):
    declined(a_side)
    pid = record_after_close(a_side)
    a_side.sql("update calls set wait_limit_at = clock_timestamp() + interval '7 seconds' where call_id = 'C-1043'")
    limit = a_side.one("select wait_limit_at from calls where call_id = 'C-1043'")
    assert run_round(a_side)[pid]["outcome"] == "APPLIED"
    (body,) = job_bodies(a_side).values()
    assert datetime.fromisoformat(body["deadline"]) <= limit < datetime.fromisoformat(body["deadline"]) + timedelta(seconds=2)


@needs_db
def test_a_request_past_the_wait_limit_is_not_registered(a_side):
    """제한 초를 정한 뒤 요청을 만들기까지 오래 기다린 경우다."""
    declined(a_side)
    pid = record_after_close(a_side)
    request, expected = prepared(a_side)
    a_side.sql("update calls set wait_limit_at = clock_timestamp() + interval '29 seconds' where call_id = 'C-1043'")
    before = owners(a_side)
    assert register_with(a_side, pid, request, expected)["error"] == "BASIS_CHANGED" and owners(a_side) == before


@needs_db
def test_pending_pages_do_not_skip_or_repeat_a_proposal(a_side):
    declined(a_side)
    pid = record_after_close(a_side)
    assert run(a_side, lambda c: pending(c, limit=1)) == [pid]  # 두 호출의 기록이 한 제안으로 묶인다
    assert run(a_side, lambda c: pending(c, pid, 1)) == []


@needs_db
def test_an_expired_rematch_job_is_registered_again_inside_the_window(left_alone):  # noqa: F811
    w = left_alone  # noqa: F811
    rematch_now(w)
    connect = Tracked(w)

    async def register_one(call_id, generation):
        return await reregistration.register_rematch(connect, supplier(w, connect, seconds=5), call_id, generation)

    def hand():
        return run(w, lambda _conn: rematch_handoff.hand_off(connect, register_one))[0]
    assert hand()["C-1042"]["outcome"] == "APPLIED" and hand() == {}
    left_at = w.one("select left_at from trip_parties where call_id = 'C-1043'")
    w.sql("update fake.clock set at = at + interval '6 seconds'")  # 작업 마감만 지났다
    assert hand()["C-1042"]["outcome"] == "APPLIED" and len(job_bodies(w)) == 2
    w.sql("update fake.clock set at = %s", left_at + timedelta(minutes=5))
    assert hand() == {} and len(job_bodies(w)) == 2
