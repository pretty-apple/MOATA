"""매칭과 배차를 실제로 이어서 확인한다: 선택 → 제안과 확보 → 대표 응답 → 인계 작업 저장. 실제 Postgres가 있어야 돈다 (DATABASE_URL).

기사 요청은 아직 없다(#106). 여기서는 인계 작업이 한 건 남고 기사 요청이 없는 것까지 본다.
"""
import asyncio
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from types import SimpleNamespace

import psycopg
import pytest
from test_dispatch_store import (  # noqa: F401
    BOTH,
    ask_quote,
    assert_untouched,
    counts,
    dsn,
    race,
    record,
    register,
    run,
    select_j17,
    settle,
    w,
)

from core.http import ApiError
from dispatch import matching_port, search
from dispatch.matching_port import DispatchPort, Selected
from matching import proposals, repository

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


@pytest.fixture(autouse=True)
def linked(w, monkeypatch):  # noqa: F811
    @asynccontextmanager
    async def connection():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            yield conn
    monkeypatch.setattr(proposals, "db", SimpleNamespace(connection=connection))
    proposals.connect_dispatch(DispatchPort())
    yield
    proposals.connect_dispatch(None)


def prepare(w, **quote):  # noqa: F811
    """고르고 견적까지 받아, 제안만 남은 선택."""
    select_j17(w)
    assert ask_quote(w, w.quote(**quote))["outcome"] == "APPLIED"
    return selected(w)


def selected(w, supply=None):  # noqa: F811
    job_id = w.j["request"]["job_id"]
    candidate_id, request_id, quote_id = w.sql("select candidate_id, quote_request_id, quote_id from dispatch_quotes where job_id = %s", job_id)[0]
    return Selected(job_id, candidate_id, request_id, quote_id, supply or w.supply())


def propose(w, chosen, step=False):  # noqa: F811
    def go(c):
        return matching_port.propose(c, chosen)
    return go if step else run(w, go)


def reply(w, who, decision="ACCEPTED", version=1, key=None):  # noqa: F811
    return asyncio.run(proposals.respond(w.member(who + w.suffix), w.pid(), decision, version, key or uuid.uuid4(), "hash"))


def close(w):  # noqa: F811
    pid = w.pid()
    return run(w, lambda c: proposals.close_expired(c, proposal_id=pid))


def hand_over(w):  # noqa: F811
    pid = w.pid()
    return run(w, lambda c: proposals.consume_next(c, pid))


def to_proposed(w, **quote):  # noqa: F811
    done = propose(w, prepare(w, **quote))
    assert done["outcome"] == "APPLIED", done
    return done["data"]


def to_agreed(w):  # noqa: F811
    to_proposed(w)
    w.set("13:04:20")
    reply(w, "P2")
    w.set("13:04:25")
    assert reply(w, "P3")["is_all_accepted"] is True


def replies(w, *asked):  # noqa: F811
    """[(대표, 결정)]을 동시에 보낸다. 오류는 이름으로 준다."""
    async def main():
        return await asyncio.gather(*[proposals.respond(w.member(who + w.suffix), w.pid(), decision, 1, uuid.uuid4(), "hash") for who, decision in asked],
                                    return_exceptions=True)
    return [r.error if isinstance(r, ApiError) else r for r in asyncio.run(main())]


def state(w):  # noqa: F811
    return w.sql("select status, close_reason from proposals where proposal_id = %s", w.pid())[0]


def detail(w):  # noqa: F811
    return [r for r, in w.sql("select reason from dispatch_events where proposal_id = %s and kind = 'HOLD_RELEASE_REQUESTED'", w.pid())]


def handoffs(w):  # noqa: F811
    """이 제안의 인계 작업마다 (version, 아직 남아 있는지)."""
    return w.sql("select version, notified_at is null from dispatch_events where proposal_id = %s and kind = 'DRIVER_SEARCH_REQUESTED'", w.pid())


def assert_released(w):  # noqa: F811
    assert w.count("reservations", "status = 'HELD'") == w.count("dispatch_member_holds") == w.count("calls", "active_proposal_id is not null") == 0
    assert w.count("driver_requests") == w.count("trips") == 0


def test_j17_from_the_choice_to_one_hand_over(w):  # noqa: F811
    held = to_proposed(w)
    assert (held["bay_id"], held["seat_count"], held["respond_by"], held["hold_expires_at"]) == ("B-3", 3, w.z("13:04:47"), w.z("13:05:32"))
    assert counts(w) == (1, 2, 1, 3, 1, 0)
    assert w.sql("select status, active_proposal_id from calls") == [("PROVISIONAL", w.pid())] * 2
    assert w.sql("select route_plan->>'pickup_point_id' from proposals") == [("POINT-01",)]  # 구역이 아니라 실제 지점
    rep, member = w.member("P2"), w.member("P1")
    assert asyncio.run(proposals.read_matching(member, "C-1042"))["matching_status"] == "PROPOSED"

    first = reply(w, "P2")
    assert (first["is_all_accepted"], first["status"]) == (False, "REP_PENDING") and handoffs(w) == []
    assert reply(w, "P3")["is_all_accepted"] is True
    assert reply(w, "P2")["is_all_accepted"] is reply(w, "P3")["is_all_accepted"] is True  # 다시 보내도 늘지 않는다
    assert handoffs(w) == [(1, True)] and w.count("driver_requests") == 0
    assert w.sql("select expires_at from proposals") == [(w.at("13:05:32"),)]
    assert w.sql("select version, state_version from calls") == [(1, 3)] * 2  # 알림은 조건 version을 바꾸지 않는다
    assert asyncio.run(proposals.read_matching(rep, "C-1042"))["matching_status"] == "DISPATCHING"
    assert [(e[0], e[3]) for e in w.events() if e[2] == "C-1042"] == [("proposal.created", 1), ("proposal.updated", 2), ("proposal.updated", 3)]


def test_real_matching_answer_becomes_a_proposal(w):  # noqa: F811
    register(w)

    async def load_state():
        return w.j["state"]
    done = run(w, lambda c: matching_port.find_matches(c, w.j["request"], load_state))
    assert done["outcome"] == "APPLIED", done
    chosen, = done["data"]["selected"]
    assert (chosen["vehicle_id"], chosen["bay_id"]) == ("V1", "B-3")
    candidate = next(c for c in w.one("select result_body->'candidates' from dispatch_jobs") if c["candidate_id"] == chosen["candidate_id"])
    ask_quote(w, w.quote(**{k: candidate[k] for k in ("candidate_id", "route_plan_id", "route_plan_version")}))
    assert propose(w, selected(w))["outcome"] == "APPLIED"


def test_proposing_again_gives_the_same_proposal(w):  # noqa: F811
    chosen = prepare(w)
    done = race(w, propose(w, chosen, step=True), propose(w, chosen, step=True))
    assert [d["outcome"] for d in done] == ["APPLIED", "REPLAY"] and done[0]["data"]["proposal_id"] == done[1]["data"]["proposal_id"]
    assert counts(w) == (1, 2, 1, 3, 1, 0) and len(w.events("proposal.created")) == 2


def test_wait_uses_the_exact_request_time(w):  # noqa: F811
    """접수 시각에 소수점이 있으면 초까지만 적힌 요청으로 센 대기 시간과 1초 어긋난다."""
    w.sql("update calls set requested_at = requested_at + interval '0.7 seconds', wait_limit_at = wait_limit_at + interval '0.7 seconds'")
    to_proposed(w)


@pytest.mark.parametrize("case, outcome, error", [("다른 견적", "REJECTED", "REQUOTE"), ("비용 모름", "DEFERRED", "ROUTE_COST_UNKNOWN"),
                                                  ("닫힌 구역", "REJECTED", "STALE_CANDIDATE"), ("태울 차 없음", "REJECTED", "RESELECT_RESOURCE")])
def test_failed_proposal_leaves_nothing(w, case, outcome, error):  # noqa: F811
    chosen = prepare(w)
    if case == "다른 견적":
        chosen = Selected(chosen.job_id, chosen.candidate_id, chosen.quote_request_id, "Q-other", chosen.supply)
    elif case == "비용 모름":
        chosen = selected(w, w.supply(cost=None))
    elif case == "닫힌 구역":
        w.sql("update zones set status = 'CLOSED' where zone_id = 'B'")
    else:
        w.sql("update registrations set capacity = 2 where vehicle_id = 'V1'")
    done = propose(w, chosen)
    assert (done["outcome"], done["error"]) == (outcome, error)
    assert_untouched(w)


@pytest.mark.parametrize("name", ["set_plan", "record", "bump_state"])
def test_crash_after_the_hold_leaves_nothing(w, monkeypatch, name):  # noqa: F811
    chosen = prepare(w)

    async def crash(*args, **kwargs):
        raise RuntimeError
    with monkeypatch.context() as patch:
        patch.setattr(repository, name, crash)
        with pytest.raises(RuntimeError):
            propose(w, chosen)
    assert_untouched(w)
    assert w.events() == [] and w.sql("select version, state_version from calls") == [(1, 0)] * 2
    assert propose(w, chosen)["outcome"] == "APPLIED"


def test_only_the_job_that_owns_the_calls_may_propose(w):  # noqa: F811
    select_j17(w)
    mine = w.j["request"]["job_id"]

    def open_to(job_id):
        return run(w, lambda c: search.waiting_groups(c, job_id))
    assert open_to(None) == open_to("other") == {"open": [], "kept": []}
    assert open_to(mine) == {"open": ["C-1042", "C-1043"], "kept": []}
    w.sql("update calls set wait_limit_at = %s where call_id = 'C-1042'", w.at("13:04:02"))
    assert open_to(mine)["open"] == ["C-1043"]


def cancel_by_driver(w):  # noqa: F811
    """두 호출이 함께 탔던 운행을 기사가 취소했다."""
    old = w.add("proposals", pickup_at=w.at("13:00:00"), expires_at=w.at("13:00:00"), status="CLOSED", close_reason="NO_DRIVER", route_plan="{}", entrance="동문")
    trip = w.add("trips", shift_id="S-V1", final_proposal_id=old, status="CANCELED", cancel_reason="DRIVER_CANCELED", plate_shown="서울 배차 V1")
    for call_id, rep in (("C-1042", "P2"), ("C-1043", "P3")):
        w.add("offer_parties", proposal_id=old, call_id=call_id, rep_id=rep, solo_est=2, pooled_est=1, detour=0, wait=0)
        w.add("trip_parties", trip_id=trip, accepted_proposal_id=old, call_id=call_id, pin_ref="pin", left_at=w.at("13:01:00"))


def test_pair_kept_after_the_choice_is_not_proposed(w):  # noqa: F811
    """고른 뒤 기사가 취소한 조로 확인됐으면 일반 후보로 제안하지 않는다."""
    chosen = prepare(w)
    cancel_by_driver(w)
    assert run(w, lambda c: search.waiting_groups(c, chosen.job_id)) == {"open": [], "kept": [["C-1042", "C-1043"]]}
    done = propose(w, chosen)
    assert (done["outcome"], done["error"]) == ("REJECTED", "STALE_CANDIDATE")
    assert counts(w) == (1, 2, 0, 0, 0, 0) and w.statuses() == BOTH and w.events() == []


@pytest.mark.parametrize("change, open_calls", [
    ("update calls set dispatch_job_id = null where call_id = 'C-1043'", []),
    ("update calls set dispatch_job_id = null; update call_conditions set ready_at = ready_at + interval '1 day' where call_id = 'C-1042'", []),
    ("update calls set dispatch_job_id = null, wait_limit_at = case call_id when 'C-1043' then wait_limit_at end", []),
    ("update calls set dispatch_job_id = null, status = case call_id when 'C-1042' then 'CANCELED' else status end", ["C-1043"]),
    ("update calls set dispatch_job_id = null, wait_limit_at = case call_id when 'C-1042' then requested_at else wait_limit_at end", ["C-1043"])],
    ids=["한쪽만 다른 작업", "한쪽만 준비 전", "한쪽만 한도 없음", "한쪽 취소", "한쪽 대기 끝"])
def test_kept_pair_is_never_split_while_both_wait(w, change, open_calls):  # noqa: F811
    register(w)
    cancel_by_driver(w)
    w.sql(change)
    assert run(w, lambda c: search.waiting_groups(c)) == {"open": open_calls, "kept": []}
    assert run(w, lambda c: search.waiting_calls(c)) == open_calls


def test_excluded_pair_is_not_kept_together(w):  # noqa: F811
    register(w)
    cancel_by_driver(w)
    w.sql("update calls set dispatch_job_id = null")
    assert run(w, lambda c: search.waiting_groups(c)) == {"open": [], "kept": [["C-1042", "C-1043"]]}
    other = w.another("-two", bay="B-4")
    w.sql("update calls set wait_limit_at = null where call_id not in ('C-1042', 'C-1043')")
    w.sql("insert into dispatch_exclusions (call_lo, call_hi, proposal_id) select least(c.call_id, o.call_id collate \"C\"), greatest(c.call_id, o.call_id collate \"C\"),"
          " (select proposal_id from proposals) from calls c, calls o where c.call_id = 'C-1042' and o.call_id not in ('C-1042', 'C-1043')")
    assert other.suffix and w.count("dispatch_exclusions") == 2  # 다른 호출과의 기록은 이 조에 영향을 주지 않는다
    assert run(w, lambda c: search.waiting_groups(c)) == {"open": [], "kept": [["C-1042", "C-1043"]]}
    w.sql("insert into dispatch_exclusions (call_lo, call_hi, proposal_id) select 'C-1042', 'C-1043', proposal_id from proposals")
    assert run(w, lambda c: search.waiting_groups(c)) == {"open": ["C-1042", "C-1043"], "kept": []}


def test_hold_that_ends_at_the_reply_deadline_is_undone(w, monkeypatch):  # noqa: F811
    """확보를 마친 때가 이미 대표 마감이면 제안을 내지 않는다. 답할 수 없던 대표의 탓이 되지도 않는다."""
    chosen, hold = prepare(w), DispatchPort.hold

    async def slow(self, conn, *args, **kwargs):
        held = await hold(self, conn, *args, **kwargs)
        w.set("13:04:47")
        return held
    with monkeypatch.context() as patch:
        patch.setattr(DispatchPort, "hold", slow)
        done = propose(w, chosen)
    assert (done["outcome"], done["error"]) == ("REJECTED", "STALE_CANDIDATE")
    assert_untouched(w)
    assert w.events() == [] and w.count("dispatch_exclusions") == 0


@pytest.mark.parametrize("quote, clock, reason, why, excluded", [
    ({}, "13:04:47", "REP_TIMEOUT", "REP_TIMEOUT", 1),
    ({"valid_until": "13:04:22"}, "13:04:22", "RECHECK_FAILED", "DEADLINE_PASSED", 0),
    ({"valid_until": "13:04:47"}, "13:04:47", "RECHECK_FAILED", "DEADLINE_PASSED", 0)], ids=["대표", "견적", "같은 시각"])
def test_who_is_late_decides_the_exclusion(w, quote, clock, reason, why, excluded):  # noqa: F811
    held = to_proposed(w, **{k: w.z(v) for k, v in quote.items()})
    assert held["respond_by"] == w.z(clock)
    w.set(clock)
    with pytest.raises(ApiError) as e:
        reply(w, "P2")
    assert e.value.error == "PROPOSAL_EXPIRED"
    assert state(w) == ("CLOSED", reason) and detail(w) == [why] and w.count("dispatch_exclusions") == excluded
    assert w.statuses() == BOTH
    assert_released(w)
    assert len(w.events("proposal.updated")) == 2 and close(w) == 0


def test_rejected_pair_is_released_once(w):  # noqa: F811
    to_proposed(w)
    reply(w, "P2")
    first = reply(w, "P3", "DECLINED")
    assert first["close_reason"] == "REP_REJECTED" and reply(w, "P3", "DECLINED") == first
    assert w.statuses() == BOTH and w.count("dispatch_exclusions") == 1 and detail(w) == ["REP_REJECTED"] and handoffs(w) == []
    assert_released(w)


def test_both_accept_at_once_and_hand_over_once(w):  # noqa: F811
    to_proposed(w)
    done = replies(w, ("P2", "ACCEPTED"), ("P3", "ACCEPTED"), ("P2", "ACCEPTED"), ("P3", "ACCEPTED"))
    assert {r["decision"] for r in done} == {"ACCEPTED"}
    assert state(w) == ("DRIVER_PENDING", None) and handoffs(w) == [(1, True)] and w.count("driver_requests") == 0
    assert w.sql("select version, state_version from calls") == [(1, 3)] * 2


def test_same_key_keeps_the_first_result_and_a_new_key_reads_the_present(w):  # noqa: F811
    to_proposed(w)
    key = uuid.uuid4()
    first = reply(w, "P2", key=key)
    reply(w, "P3")

    def saved():
        return w.events(), handoffs(w), w.count("dispatch_events"), w.sql("select version, state_version from calls order by call_id")
    before = saved()
    again, now = reply(w, "P2", key=key), reply(w, "P2")
    assert again == first
    assert (again["status"], again["is_all_accepted"], again["expires_at"]) == ("REP_PENDING", False, w.z("13:04:47"))
    assert (now["status"], now["is_all_accepted"], now["expires_at"]) == ("DRIVER_PENDING", True, w.z("13:05:32"))
    assert saved() == before and before[1] == [(1, True)]


def test_accept_and_decline_at_once_release_once(w):  # noqa: F811
    to_proposed(w)
    accepted, declined = replies(w, ("P2", "ACCEPTED"), ("P3", "DECLINED"))
    assert accepted == "PROPOSAL_CLOSED" or accepted["decision"] == "ACCEPTED"
    assert declined["close_reason"] == "REP_REJECTED"
    assert state(w) == ("CLOSED", "REP_REJECTED") and detail(w) == ["REP_REJECTED"] and handoffs(w) == []
    assert_released(w)


def test_late_replies_and_cleanup_release_only_their_own(w):  # noqa: F811
    """만료 정리와 늦은 응답이 겹쳐도 한 번만 풀고, 다른 제안의 점유는 그대로 둔다."""
    w.driver("V2", zone="B", phase="WAITING", arrived="13:01:00")
    other = w.another("-two", bay="B-4")
    to_proposed(w)
    w.set("13:04:30")
    to_proposed(other)
    w.set("13:04:47")
    pid = w.pid()

    async def answer(decision):
        return await proposals.respond(w.member("P2"), pid, decision, 1, uuid.uuid4(), "hash")
    done = run(w, *[lambda c: proposals.close_expired(c, proposal_id=pid)] * 4, lambda c: answer("DECLINED"), lambda c: answer("ACCEPTED"))
    assert [r.error for r in done if isinstance(r, Exception)] == ["PROPOSAL_EXPIRED"] * 2 and sum(r for r in done if isinstance(r, int)) <= 1
    assert state(w) == ("CLOSED", "REP_TIMEOUT") and detail(w) == ["REP_TIMEOUT"] and w.count("dispatch_exclusions") == 1
    assert w.count("reservations", "status = 'HELD'") == 1 and state(other) == ("REP_PENDING", None)
    assert w.count("dispatch_member_holds", "proposal_id = %s", other.pid()) == w.count("dispatch_member_holds") == 3


def leave_by(w, clock):  # noqa: F811
    """C-1042 일행이 늦어도 이 시각에는 걷기 시작해야 승차 시각(13:15)에 닿게 한다."""
    w.sql("update call_conditions set walk_limit = 20 where call_id = 'C-1042'")
    w.sql("update dispatch_context set snapshot = jsonb_set(snapshot, '{calls,C-1042,walk_seconds}', to_jsonb(%s::int)) where proposal_id = %s",
          int((w.at("13:15:00") - w.at(clock)).total_seconds()), w.pid())


@pytest.mark.parametrize("is_agreed", [False, True], ids=["대표 대기", "인계 전"])
def test_reading_closes_when_it_is_too_late_to_walk(w, is_agreed):  # noqa: F811
    """늦어도 출발해야 하는 시각까지는 되고, 1초라도 지나면 조회만 해도 닫는다. 대표의 탓은 아니다."""
    (to_agreed if is_agreed else to_proposed)(w)
    leave_by(w, "13:04:30")
    w.set("13:04:30")
    assert close(w) == 0 and state(w)[1] is None
    if not is_agreed:
        assert reply(w, "P2")["decision"] == "ACCEPTED"
    w.set("13:04:31")
    assert asyncio.run(proposals.read_matching(w.member("P1"), "C-1042"))["matching_status"] == "SEARCHING"
    assert close(w) == 0 and state(w) == ("CLOSED", "RECHECK_FAILED") and detail(w) == ["HOLD_LOST"]
    assert w.statuses() == BOTH and w.count("dispatch_exclusions") == 0 and handoffs(w) == ([(1, False)] if is_agreed else [])
    assert_released(w)


def test_too_late_to_walk_after_the_hand_over_is_left_to_dispatch(w):  # noqa: F811
    to_agreed(w)
    leave_by(w, "13:04:30")
    w.sql("update dispatch_events set notified_at = clock_timestamp() where kind = 'DRIVER_SEARCH_REQUESTED'")
    w.set("13:04:31")
    assert close(w) == 0 and state(w) == ("DRIVER_PENDING", None) and w.count("reservations", "status = 'HELD'") == 1


def test_too_late_to_walk_before_the_reply_deadline_is_not_the_representatives_fault(w):  # noqa: F811
    """두 시각이 모두 지난 뒤에 처음 정리해도 먼저 끝난 까닭을 적는다."""
    to_proposed(w)
    leave_by(w, "13:04:30")
    w.set("13:04:47")
    with pytest.raises(ApiError) as e:
        reply(w, "P2")
    assert e.value.error == "PROPOSAL_CLOSED"
    assert state(w) == ("CLOSED", "RECHECK_FAILED") and detail(w) == ["HOLD_LOST"] and w.count("dispatch_exclusions") == 0
    assert_released(w)


@pytest.mark.parametrize("decision", ["ACCEPTED", "DECLINED"])
def test_reply_that_ends_too_late_to_walk_is_undone(w, monkeypatch, decision):  # noqa: F811
    to_proposed(w)
    leave_by(w, "13:04:30")
    w.set("13:04:20")
    reply(w, "P2")
    save = repository.save_decision

    async def slow(*args):
        saved = await save(*args)
        w.set("13:04:31")
        return saved
    with monkeypatch.context() as patch:
        patch.setattr(repository, "save_decision", slow)
        with pytest.raises(ApiError) as e:
            reply(w, "P3", decision)
    assert e.value.error == "PROPOSAL_CLOSED"
    assert state(w) == ("REP_PENDING", None) and handoffs(w) == [] and w.count("dispatch_exclusions") == 0
    assert w.sql("select decision, reply_receipt from offer_parties where call_id = 'C-1043'") == [(None, None)]
    assert close(w) == 1 and close(w) == 0 and detail(w) == ["HOLD_LOST"] and w.count("dispatch_exclusions") == 0
    assert_released(w)


def test_hand_over_that_is_too_late_to_walk_closes_instead(w, monkeypatch):  # noqa: F811
    to_agreed(w)
    leave_by(w, "13:04:30")
    lock_handoff = repository.lock_handoff

    async def slow(*args):
        locked = await lock_handoff(*args)
        w.set("13:04:31")
        return locked
    with monkeypatch.context() as patch:
        patch.setattr(repository, "lock_handoff", slow)
        assert hand_over(w) is None
    assert state(w) == ("CLOSED", "RECHECK_FAILED") and detail(w) == ["HOLD_LOST"] and handoffs(w) == [(1, False)]
    assert_released(w)


def test_cleanups_at_once_release_the_unreachable_one_only(w):  # noqa: F811
    w.driver("V2", zone="B", phase="WAITING", arrived="13:01:00")
    other = w.another("-two", bay="B-4")
    to_proposed(w)
    leave_by(w, "13:04:30")
    w.set("13:04:30")
    to_proposed(other)
    w.set("13:04:31")
    pid = w.pid()
    assert sum(run(w, *[lambda c: proposals.close_expired(c, proposal_id=pid)] * 4)) == 1
    assert detail(w) == ["HOLD_LOST"] and w.count("dispatch_exclusions") == 0 and state(other) == ("REP_PENDING", None)
    assert w.count("dispatch_member_holds", "proposal_id = %s", other.pid()) == w.count("dispatch_member_holds") == 3


REMAINING = """select count(*) from dispatch_context x join proposals p using (proposal_id)
where x.rep_by is not null and (p.status in ('REP_PENDING', 'DRIVER_PENDING')
  or exists (select 1 from reservations r where r.proposal_id = p.proposal_id and r.status = 'HELD')
  or exists (select 1 from dispatch_member_holds h where h.proposal_id = p.proposal_id)
  or exists (select 1 from calls c where c.active_proposal_id = p.proposal_id and c.status = 'PROVISIONAL'))"""  # matching/README.md의 연결을 끊기 전에 보는 조회와 같다


@pytest.mark.parametrize("is_agreed", [False, True], ids=["대표 대기", "인계 전"])
def test_connection_is_kept_until_nothing_remains(w, is_agreed):  # noqa: F811
    """유효한 제안은 정리를 불러도 남고, 마감이 지난 것만 닫힌다. 모두 끝나야 0이 된다."""
    w.driver("V2", zone="B", phase="WAITING", arrived="13:01:00")
    other = w.another("-two", bay="B-4")
    (to_agreed if is_agreed else to_proposed)(w)
    w.set("13:04:30")
    to_proposed(other)

    def drain():
        return run(w, lambda c: proposals.close_expired(c)), w.one(REMAINING)
    assert drain() == (0, 2)
    w.set("13:05:32" if is_agreed else "13:04:47")
    assert drain() == ((2, 0) if is_agreed else (1, 1))
    w.set("13:05:32")
    assert drain() == ((0, 0) if is_agreed else (1, 0)) and drain() == (0, 0)
    assert_released(w)


def test_earlier_limit_moves_both_deadlines(w):  # noqa: F811
    to_proposed(w)

    def deadlines():
        return w.sql("select p.expires_at, x.rep_by, r.expires_at, (route_plan->>'total_expires_at')::timestamptz from proposals p"
                     " join dispatch_context x using (proposal_id) join reservations r using (proposal_id)")[0]
    w.sql("update calls set wait_limit_at = %s where call_id = 'C-1042'", w.at("13:05:00"))
    assert close(w) == 0 and deadlines() == (w.at("13:04:47"), w.at("13:04:47"), w.at("13:05:00"), w.at("13:05:00"))
    w.sql("update calls set wait_limit_at = %s where call_id = 'C-1042'", w.at("13:04:30"))
    assert close(w) == 0 and deadlines() == (w.at("13:04:30"),) * 4
    reply(w, "P2")
    reply(w, "P3")
    assert w.one("select expires_at from proposals") == w.at("13:04:30")  # 두 번째 동의가 옛 마감을 되살리지 않는다


@pytest.mark.parametrize("change, why", [
    ("update calls set status = 'REQUESTED', active_proposal_id = null where call_id = 'C-1042'", "OFFER_INVALID"),
    ("delete from dispatch_member_holds where member_id = 'M-P1'", "HOLD_LOST"),
    ("update zones set status = 'CLOSED' where zone_id = 'B'", "HOLD_LOST"),
    ("update offer_parties set pooled_est = pooled_est + 1 where call_id = 'C-1042'", "HOLD_LOST"),
    ("update calls set wait_limit_at = null where call_id = 'C-1042'", "HOLD_LOST")], ids=["주인", "회원", "구역", "금액", "한도"])
@pytest.mark.parametrize("is_agreed", [False, True])
def test_broken_hold_is_closed(w, change, why, is_agreed):  # noqa: F811
    (to_agreed if is_agreed else to_proposed)(w)
    w.sql(change)
    if is_agreed:
        assert hand_over(w) is None
    else:
        with pytest.raises(ApiError) as e:
            reply(w, "P3")
        assert e.value.error == "PROPOSAL_CLOSED"
    assert state(w) == ("CLOSED", "RECHECK_FAILED") and detail(w) == [why] and handoffs(w) == ([(1, False)] if is_agreed else [])
    assert_released(w)


@pytest.mark.parametrize("is_agreed", [False, True])
def test_canceled_call_closes_before_the_hand_over(w, is_agreed):  # noqa: F811
    (to_agreed if is_agreed else to_proposed)(w)
    w.sql("update calls set status = 'CANCELED', active_proposal_id = null where call_id = 'C-1042'")
    assert close(w) == 1 and close(w) == 0
    assert state(w) == ("CLOSED", "CALL_CANCELED") and w.statuses() == {"C-1042": "CANCELED", "C-1043": "REQUESTED"}
    assert handoffs(w) == ([(1, False)] if is_agreed else []) and w.count("dispatch_exclusions") == 0
    assert_released(w)


def test_hand_over_waits_until_driver_requests_exist(w):  # noqa: F811
    """기사 요청을 구현하기 전에는 작업을 끝낸 것으로 표시하지 않는다."""
    to_agreed(w)
    before = w.events()
    with pytest.raises(NotImplementedError):
        hand_over(w)
    assert handoffs(w) == [(1, True)] and state(w) == ("DRIVER_PENDING", None) and w.count("driver_requests") == 0 and w.events() == before
    assert w.count("reservations", "status = 'HELD'") == 1


def test_only_matching_settles_before_the_hand_over(w):  # noqa: F811
    to_agreed(w)
    w.set("13:05:32")
    assert settle(w) == 0 and close(w) == 1 and detail(w) == ["DEADLINE_PASSED"] and handoffs(w) == [(1, False)]
    assert_released(w)


def test_changed_conditions_make_the_choice_stale(w):  # noqa: F811
    chosen = prepare(w)
    asyncio.run(proposals.edit_preferences(w.member("P2"), "C-1042", 0, {"walk_limit_minutes": 7}, uuid.uuid4(), "hash"))
    assert w.sql("select version, state_version, dispatch_job_id from calls where call_id = 'C-1042'") == [(2, 1, None)]
    assert run(w, lambda c: search.waiting_groups(c))["open"] == ["C-1042"]  # 바꾼 조건으로 바로 다시 찾는다
    assert propose(w, chosen)["outcome"] == "REJECTED"
    assert_untouched(w)


def test_answer_to_the_old_conditions_is_not_saved(w):  # noqa: F811
    register(w)
    before = w.one("select dispatch_generation from calls where call_id = 'C-1042'")
    asyncio.run(proposals.edit_preferences(w.member("P2"), "C-1042", 0, {"walk_limit_minutes": 7}, uuid.uuid4(), "hash"))
    assert w.sql("select version, state_version, dispatch_generation, dispatch_job_id from calls where call_id = 'C-1042'") == [(2, 1, before + 1, None)]
    assert record(w)["error"] == "STALE_JOB" and w.one("select result_body from dispatch_jobs") is None


def test_saving_the_same_conditions_changes_nothing(w):  # noqa: F811
    select_j17(w)

    def saved():
        return w.sql("select version, state_version, dispatch_generation, dispatch_job_id, wait_limit_at from calls order by call_id"), w.events(), w.count("call_events")
    before = saved()
    done = asyncio.run(proposals.edit_preferences(w.member("P2"), "C-1042", 0, {"walk_limit_minutes": 8, "wait_limit_minutes": 15, "max_size": 3}, uuid.uuid4(), "hash"))
    assert done["state_version"] == 0 and saved() == before
    assert ask_quote(w, w.quote())["outcome"] == "APPLIED"


@pytest.mark.parametrize("is_answered", [False, True], ids=["답을 기다림", "답을 받음"])
def test_changing_one_call_frees_the_rest_of_the_waiting_job(w, is_answered):  # noqa: F811
    """답이 와도 쓸 수 없는 작업이다. 함께 맡긴 호출은 작업 마감을 기다리지 않고 바로 다시 찾는다."""
    (select_j17 if is_answered else register)(w)
    before = w.sql("select version, state_version, wait_limit_at from calls where call_id = 'C-1043'")
    asyncio.run(proposals.edit_preferences(w.member("P2"), "C-1042", 0, {"walk_limit_minutes": 7}, uuid.uuid4(), "hash"))
    assert run(w, lambda c: search.waiting_calls(c)) == (["C-1042"] if is_answered else ["C-1042", "C-1043"])
    assert w.sql("select version, state_version, wait_limit_at from calls where call_id = 'C-1043'") == before and len(w.events("matching.updated")) == 1
    if not is_answered:
        assert record(w)["error"] == "STALE_JOB"


@pytest.mark.parametrize("who, call, error", [("P1", "C-1042", "NOT_REPRESENTATIVE"), ("P3", "C-1042", "NOT_CALL_MEMBER"), ("P2", "C-none", "CALL_NOT_FOUND")],
                         ids=["일행원", "외부인", "없는 호출"])
def test_edit_without_the_right_waits_for_no_one(w, who, call, error):  # noqa: F811
    """배차와 함께 맡긴 호출을 남이 쥐고 있어도 바로 거절한다."""
    register(w)
    before = w.sql("select * from calls order by call_id")
    with ThreadPoolExecutor(1) as pool, psycopg.connect(w.dsn) as other:
        other.execute("select pg_advisory_xact_lock(2, 1)")
        other.execute("select 1 from calls where call_id = 'C-1043' for update")
        done = pool.submit(asyncio.run, proposals.edit_preferences(w.member(who), call, 0, {"walk_limit_minutes": 7}, uuid.uuid4(), "hash"))
        with pytest.raises(ApiError) as e:
            done.result(timeout=10)
    assert e.value.error == error and w.count("idempotency_keys") == 0 and w.sql("select * from calls order by call_id") == before


TWO_REPS = "update party_members set role = 'REPRESENTATIVE', invite_channel = null, invite_expires_at = null where participant_id = 'P1'"


@pytest.mark.parametrize("who, while_waiting", [("P1", False), ("P2", False), ("P2", True)], ids=["새 대표", "원래 대표", "기다리는 사이"])
def test_no_one_edits_while_two_are_representatives(w, who, while_waiting):  # noqa: F811
    """대표가 여럿으로 어긋나 있으면 누구의 말로도 바꾸지 않는다."""
    register(w)

    def seen():
        return [w.sql(f"select t::text from {table} t order by 1") for table in ("calls", "call_conditions", "dispatch_jobs", "outbox", "idempotency_keys")]
    waiting = "select count(*) from pg_stat_activity where datname = current_database() and wait_event_type = 'Lock'"
    if not while_waiting:
        w.sql(TWO_REPS)
    before = seen()
    with ThreadPoolExecutor(1) as pool, psycopg.connect(w.dsn) as other:
        other.execute("select pg_advisory_xact_lock(2, 1)")
        done = pool.submit(asyncio.run, proposals.edit_preferences(w.member(who), "C-1042", 0, {"walk_limit_minutes": 7}, uuid.uuid4(), "hash"))
        if while_waiting:
            until = time.monotonic() + 10
            while not w.one(waiting):
                assert time.monotonic() < until, "잠금을 기다리지 않음"
                time.sleep(0.005)
            w.sql(TWO_REPS)
            other.commit()
        with pytest.raises(ApiError) as e:
            done.result(timeout=10)
    assert e.value.error == "NOT_REPRESENTATIVE" and seen() == before


def test_former_representative_gets_the_first_result_with_the_same_key(w):  # noqa: F811
    register(w)
    key = uuid.uuid4()

    def edit(key, request_hash="hash"):
        return asyncio.run(proposals.edit_preferences(w.member("P2"), "C-1042", 0, {"walk_limit_minutes": 7}, key, request_hash))
    first = edit(key)
    change_representative(w)
    assert edit(key) == first
    for again, request_hash, error in ((key, "other", "IDEMPOTENCY_KEY_REUSED"), (uuid.uuid4(), "hash", "NOT_REPRESENTATIVE")):
        with pytest.raises(ApiError) as e:
            edit(again, request_hash)
        assert e.value.error == error


def test_changing_a_call_leaves_other_jobs_alone(w):  # noqa: F811
    other = w.another("-two", bay="B-4")
    register(w)
    register(other)
    asyncio.run(proposals.edit_preferences(w.member("P2"), "C-1042", 0, {"walk_limit_minutes": 7}, uuid.uuid4(), "hash"))
    assert run(w, lambda c: search.waiting_calls(c)) == ["C-1042", "C-1043"]
    assert record(other)["outcome"] == "APPLIED"


@pytest.mark.parametrize("change", ["snapshot - 'shown'", "jsonb_set(snapshot, '{shown}', 'null')"], ids=["없음", "null"])
@pytest.mark.parametrize("path", ["조회", "응답"])
def test_hold_without_the_shown_route_is_released_once(w, change, path):  # noqa: F811
    """보여 준 경로를 남기지 않던 때의 점유. 오류를 내지 않고 닫는다."""
    to_proposed(w)
    w.sql(f"update dispatch_context set snapshot = {change}")
    if path == "조회":
        assert asyncio.run(proposals.read_proposal(w.member("P2"), w.pid()))["status"] == "CLOSED"
    else:
        with pytest.raises(ApiError) as e:
            reply(w, "P2")
        assert e.value.error == "PROPOSAL_CLOSED"
    assert state(w) == ("CLOSED", "RECHECK_FAILED") and detail(w) == ["HOLD_LOST"] and close(w) == 0
    assert_released(w)


def test_same_conditions_still_need_the_latest_version(w):  # noqa: F811
    """같은 값이어도 옛 번호는 거절한다. 같은 키로 다시 보내면 그 뒤에 번호가 올라도 처음 결과를 준다."""
    select_j17(w)
    same, key = {"walk_limit_minutes": 7}, uuid.uuid4()

    def edit(version, key=None):
        return asyncio.run(proposals.edit_preferences(w.member("P2"), "C-1042", version, same, key or uuid.uuid4(), "hash"))
    first = edit(0, key)
    assert first["state_version"] == 1 and len(w.events("matching.updated")) == 1
    with pytest.raises(ApiError) as e:
        edit(0)
    assert e.value.error == "VERSION_CONFLICT"
    assert edit(1) == edit(0, key) == first
    assert w.sql("select version, state_version from calls where call_id = 'C-1042'") == [(2, 1)] and len(w.events("matching.updated")) == 1


@pytest.mark.parametrize("held", ["select 1 from members where member_id = 'M-P1' for update", "select 1 from call_conditions where call_id = 'C-1042' for update"],
                         ids=["회원", "조건"])
def test_proposal_is_locked_after_the_members_and_conditions(w, held):  # noqa: F811
    """회원이나 조건을 남이 쥐고 있으면 제안을 잠그지 않은 채로 기다린다. 그 사람이 이어서 제안을 잠가도 서로 막히지 않는다."""
    to_proposed(w)
    w.set("13:04:47")
    pid, waiting = w.pid(), "select count(*) from pg_stat_activity where datname = current_database() and wait_event_type = 'Lock'"
    with ThreadPoolExecutor(1) as pool, psycopg.connect(w.dsn) as other:
        other.execute(held)
        done = pool.submit(run, w, lambda c: proposals.close_expired(c, proposal_id=pid))
        until = time.monotonic() + 10
        while not w.one(waiting):
            assert time.monotonic() < until, "잠금을 기다리지 않음"
            time.sleep(0.005)
        other.execute("select 1 from proposals where proposal_id = %s for update nowait", (pid,))
        other.commit()
        assert done.result(timeout=20) == 1
    assert state(w) == ("CLOSED", "REP_TIMEOUT")


# --- 저장된 기록이 서로 어긋난 때

def receipt_with(path, value):
    return f"update offer_parties set reply_receipt = jsonb_set(reply_receipt, '{path}', '{value}') where call_id = 'C-1042'"


BROKEN_RECEIPTS = {
    "참거짓 version": receipt_with("{version}", "true"), "목록": "update offer_parties set reply_receipt = '[1]' where call_id = 'C-1042'",
    "본문 결정": receipt_with("{response,decision}", '"DECLINED"'), "본문 호출": receipt_with("{response,call_id}", '"C-1043"'),
    "본문 제안": receipt_with("{response,proposal_id}", '"other"'), "본문 version": receipt_with("{response,version}", "true"),
    "본문 상태": receipt_with("{response,status}", '"DRIVER_PENDING"'), "본문 시각": receipt_with("{response,expires_at}", '"soon"'),
    "없는 날짜": receipt_with("{response,expires_at}", '"2026-02-30T13:05:32Z"'), "24시": receipt_with("{response,replied_at}", '"2026-12-22T24:00:00Z"'),
    "다른 시간대 표기": receipt_with("{response,expires_at}", '"2026-12-22T22:05:32+09:00"'),
    "소수 version": receipt_with("{version}", "1.0"), "본문 소수 version": receipt_with("{response,version}", "1.0"),
    **{f"본문 {k} 없음": f"update offer_parties set reply_receipt = reply_receipt #- '{{response,{k}}}' where call_id = 'C-1042'"
       for k in ("status", "is_all_accepted", "expires_at", "replied_at", "close_reason")},
    "본문 없음": "update offer_parties set reply_receipt = reply_receipt - 'response' where call_id = 'C-1042'"}


@pytest.mark.parametrize("change", [
    "update dispatch_events set version = 2 where kind = 'REP_ACCEPTED' and call_id = 'C-1042'",
    "delete from dispatch_events where kind = 'REP_ACCEPTED' and call_id = 'C-1042'",
    "update offer_parties set reply_receipt = reply_receipt || '{\"version\": 2}' where call_id = 'C-1042'",
    "update offer_parties set reply_receipt = null where call_id = 'C-1042'", *BROKEN_RECEIPTS.values()],
    ids=["다른 version", "이력 없음", "다른 영수증", "영수증 없음", *BROKEN_RECEIPTS])
def test_only_consent_to_this_version_counts(w, change):  # noqa: F811
    to_agreed(w)
    w.sql(change)
    assert hand_over(w) is None
    assert state(w) == ("CLOSED", "RECHECK_FAILED") and handoffs(w) == [(1, False)]
    assert_released(w)


@pytest.mark.parametrize("change", [
    "'{stops,0,arrival_seconds}', '9999'", "'{stops,0,call_ids}', '[\"C-1043\"]'", "'{parties,0,headcount}', '1'", "'{parties,1,wait_seconds}', '1'",
    "'{duration_seconds}', '1'", "'{stops}', '[]'"], ids=["도착", "하차 일행", "인원", "대기", "소요", "정차 없음"])
@pytest.mark.parametrize("step", ["동의", "인계"])
def test_route_that_was_shown_must_be_the_real_one(w, step, change):  # noqa: F811
    (to_proposed if step == "동의" else to_agreed)(w)
    w.sql(f"update proposals set route_plan = jsonb_set(route_plan, {change})")
    if step == "동의":
        with pytest.raises(ApiError) as e:
            reply(w, "P2")
        assert e.value.error == "PROPOSAL_CLOSED"
    else:
        assert close(w) == 1
    assert state(w) == ("CLOSED", "RECHECK_FAILED")
    assert_released(w)


@pytest.mark.parametrize("change", ["update calls set version = version + 1 where call_id = 'C-1042'", "delete from dispatch_member_holds where member_id = 'M-P1'",
                                    "update reservations set status = 'RELEASED'", "update parties set route_version = route_version + 1 where party_id = 'PA-1'",
                                    "update members set status = 'SUSPENDED' where member_id = 'M-P1'"], ids=["조건", "회원", "예약", "일행 경로", "회원 정지"])
@pytest.mark.parametrize("path", ["제안", "매칭"])
def test_reading_never_offers_a_broken_proposal(w, change, path):  # noqa: F811
    w.driver("V2", zone="B", phase="WAITING", arrived="13:01:00")
    other = w.another("-two", bay="B-4")
    for one in (w, other):
        to_proposed(one)
    w.sql(change + (" where proposal_id = %s" if "reservations" in change else ""), *([w.pid()] if "reservations" in change else []))
    if path == "제안":
        seen = asyncio.run(proposals.read_proposal(w.member("P2"), w.pid()))
        assert (seen["status"], seen["is_response_required"]) == ("CLOSED", False)
    else:
        assert asyncio.run(proposals.read_matching(w.member("P2"), "C-1042"))["matching_status"] == "SEARCHING"
    assert detail(w) == ["HOLD_LOST"] and state(other) == ("REP_PENDING", None)
    assert w.count("dispatch_member_holds", "proposal_id = %s", other.pid()) == 3


def change_representative(w):  # noqa: F811
    """P2 대신 P1이 대표가 된다. J17의 짧은 ID로는 초대 ID가 겹쳐, 새 대표를 먼저 올린다."""
    w.sql("update party_members set role = 'REPRESENTATIVE', invite_channel = null, invite_expires_at = null where participant_id = 'P1'")
    w.sql("update party_members set role = 'MEMBER', invite_channel = 'LINK', invite_expires_at = %s where participant_id = 'P2'", w.at("23:00:00"))


def test_sound_proposal_is_not_picked_for_checking(w):  # noqa: F811
    """멀쩡한 제안은 조회할 때마다 잠그고 다시 검사하지 않게 고르는 단계에서부터 빠진다."""
    def picked():
        return run(w, lambda c: repository.ended_proposals(c, None, None, 10))
    to_proposed(w)
    assert picked() == []
    reply(w, "P2")
    assert picked() == []
    reply(w, "P3")
    assert state(w)[0] == "DRIVER_PENDING" and picked() == []


@pytest.mark.parametrize("field", ["detour", "wait"])
@pytest.mark.parametrize("step", ["동의 전", "인계 전"])
def test_reading_notices_a_changed_detour_or_wait(w, step, field):  # noqa: F811
    """금액과 경로가 그대로여도 대표에게 보일 우회나 대기가 달라졌으면 조회할 때 닫는다."""
    (to_proposed if step == "동의 전" else to_agreed)(w)
    w.sql(f"update offer_parties set {field} = {field} + 1 where call_id = 'C-1042'")
    assert asyncio.run(proposals.read_matching(w.member("P1"), "C-1042"))["matching_status"] == "SEARCHING"
    assert state(w) == ("CLOSED", "RECHECK_FAILED")
    assert_released(w)


@pytest.mark.parametrize("change", BROKEN_RECEIPTS.values(), ids=BROKEN_RECEIPTS)
def test_broken_receipt_closes_the_proposal(w, change):  # noqa: F811
    to_proposed(w)
    reply(w, "P2")
    w.sql(change)
    assert close(w) == 1 and state(w) == ("CLOSED", "RECHECK_FAILED") and detail(w) == ["OFFER_INVALID"]
    assert_released(w)


@pytest.mark.parametrize("change", [
    "delete from dispatch_events where kind = 'REP_ACCEPTED' and call_id = 'C-1042'", BROKEN_RECEIPTS["본문 status 없음"],
    BROKEN_RECEIPTS["없는 날짜"], BROKEN_RECEIPTS["본문 소수 version"],
    "update reservations set start_at = start_at + interval '1 second'", "update reservations set end_at = end_at + interval '1 second'",
    "update reservations set bay_id = 'A-2'", "update offer_parties set pooled_est = pooled_est + 1 where call_id = 'C-1042'"],
    ids=["동의 이력", "영수증", "영수증 날짜", "영수증 번호", "시작", "끝", "칸", "금액"])
def test_reading_after_both_agreed_notices_a_broken_record(w, change):  # noqa: F811
    """인계를 기다리는 동안 조회만 해도 어긋난 제안을 닫는다. 멀쩡한 제안과 이미 넘긴 제안은 건드리지 않는다."""
    to_agreed(w)
    assert close(w) == 0
    w.sql("update dispatch_events set notified_at = clock_timestamp() where kind = 'DRIVER_SEARCH_REQUESTED'")
    w.sql(change)
    assert close(w) == 0
    w.sql("update dispatch_events set notified_at = null where kind = 'DRIVER_SEARCH_REQUESTED'")
    assert asyncio.run(proposals.read_matching(w.member("P1"), "C-1042"))["matching_status"] == "SEARCHING"
    assert state(w) == ("CLOSED", "RECHECK_FAILED") and handoffs(w) == [(1, False)]
    assert_released(w)


@pytest.mark.parametrize("path, value", [(("stops", 0, "arrival_seconds"), 9999), (("parties", 0, "detour_seconds"), 1), (("distance_meters",), 1)])
def test_wrong_candidate_is_refused_from_the_start(w, monkeypatch, path, value):  # noqa: F811
    """확보하는 쪽은 받은 후보를 믿지 않고 저장해 둔 선택과 비교한다."""
    chosen, create = prepare(w), proposals.create

    async def altered(conn, candidate, *args, **kwargs):
        body = candidate.model_dump(mode="json")
        *parents, last = path
        part = body
        for key in parents:
            part = part[key]
        part[last] = value
        return await create(conn, type(candidate).model_validate(body), *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(proposals, "create", altered)
        done = propose(w, chosen)
    assert (done["outcome"], done["error"]) == ("REJECTED", "OFFER_MISMATCH")
    assert_untouched(w)
    assert propose(w, chosen)["outcome"] == "APPLIED"


@pytest.mark.parametrize("decision", ["ACCEPTED", "DECLINED"])
def test_swapped_representatives_never_see_each_others_response(w, decision):  # noqa: F811
    """대표 자리는 그대로인데 두 일행의 회원만 서로 바뀌었다. 어떤 결정을 보내도 오류가 같아 상대의 결정을 알 수 없다."""
    to_proposed(w)
    reply(w, "P2")
    reply(w, "P3")
    p2, p3 = w.member("P2"), w.member("P3")
    w.sql("update party_members set member_id = case participant_id when 'P2' then %s else %s end where participant_id in ('P2', 'P3')", p3, p2)
    with pytest.raises(ApiError) as e:
        asyncio.run(proposals.respond(p2, w.pid(), decision, 1, uuid.uuid4(), "hash"))
    assert e.value.error == "NOT_REPRESENTATIVE" and w.count("driver_requests") == 0


def test_opposite_decision_of_the_same_representative_is_a_conflict(w):  # noqa: F811
    to_proposed(w)
    reply(w, "P2")
    with pytest.raises(ApiError) as e:
        reply(w, "P2", "DECLINED")
    assert e.value.error == "PROPOSAL_ALREADY_RESPONDED" and state(w) == ("REP_PENDING", None)


def test_reading_after_both_agreed_notices_a_new_representative(w):  # noqa: F811
    to_agreed(w)
    change_representative(w)
    assert asyncio.run(proposals.read_matching(w.member("P1"), "C-1042"))["matching_status"] == "SEARCHING"
    assert state(w) == ("CLOSED", "RECHECK_FAILED") and handoffs(w) == [(1, False)]
    assert_released(w)
