"""배차 저장: 작업 등록 → 선택 → 견적 → 임시 확보 → 해제. 실제 Postgres가 있어야 돈다 (DATABASE_URL).

동승 제안은 매칭이 만들므로, 여기의 hold와 close가 매칭이 부르는 순서를 그대로 따라 한다.
"""
import asyncio
import copy
import os
import threading
import time
from datetime import datetime

import psycopg
import pytest
from dispatch_world import World, install_clock
from psycopg.types.json import Jsonb

from dispatch import expiry, search, service
from dispatch import repository as repo
from dispatch.basis import JobBasis
from dispatch.matching_port import DispatchPort, NotHeld, to_candidate
from matching.engine import Candidate

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
BOTH = {"C-1042": "REQUESTED", "C-1043": "REQUESTED"}


@pytest.fixture(scope="module")
def dsn():
    from conftest import temp_db
    with temp_db() as url:
        with psycopg.connect(url, autocommit=True) as conn:
            install_clock(conn)
        yield url


EMPTY = """
    do $$
    declare t text; has_rows boolean;
    begin
      set local session_replication_role = replica;
      for t in select format('%I', tablename) from pg_tables where schemaname = 'public' and tablename not in ('spatial_ref_sys', 'alembic_version') loop
        execute 'select exists (select 1 from ' || t || ')' into has_rows;
        if has_rows then execute 'delete from ' || t; end if;
      end loop;
    end $$"""


@pytest.fixture
def w(dsn):
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(EMPTY)
        world = World(conn).build()
        world.dsn = dsn
        world.set("13:04:02")
        yield world


def run(w, *steps):
    """단계마다 새 연결을 쓴다. 여러 개를 주면 동시에 실행한다."""
    async def one(step):
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            return await step(conn)

    async def main():
        return await asyncio.gather(*[one(s) for s in steps], return_exceptions=True)
    results = asyncio.run(main())
    for r in results:
        if isinstance(r, BaseException) and len(steps) == 1:
            raise r
    return results[0] if len(steps) == 1 else results


def race(w, *steps, meanwhile=None):
    """공통 잠금을 다른 연결이 쥔 동안 단계를 차례로 줄 세우고, 모두 기다릴 때 놓는다. 먼저 준 단계가 먼저 처리된다."""
    waiting = "select count(*) from pg_stat_activity where datname = current_database() and wait_event_type = 'Lock'"
    results = [None] * len(steps)

    def go(i, step):
        try:
            results[i] = run(w, step)
        except Exception as e:  # noqa: BLE001 (다른 스레드의 오류를 테스트 본문으로 넘긴다)
            results[i] = e
    threads = [threading.Thread(target=go, args=item) for item in enumerate(steps)]
    with psycopg.connect(w.dsn) as gate:
        gate.execute("select pg_advisory_xact_lock(2, 1)")
        for n, thread in enumerate(threads, 1):
            thread.start()
            until = time.monotonic() + 10
            while w.one(waiting) < n:
                assert time.monotonic() < until, "잠금을 기다리지 않음"
                time.sleep(0.005)
        if meanwhile:
            meanwhile()
    for thread in threads:
        thread.join(20)
    return results



def register(w, request=None):
    """예시 파일의 요청을 등록한다. new_request를 거치지 않았으므로 근거도 여기서 함께 만든다."""
    request = request or w.j["request"]

    async def go(c):
        async with c.transaction():
            calls = await repo.load_calls(c, [x["call_id"] for x in request["calls"]])
        expected = {i: (x["version"], x["route_version"], x["dispatch_generation"]) for i, x in calls.items()}
        return await service.register_job(c, request, expected, basis=JobBasis.of(request, calls))
    assert run(w, go)["outcome"] == "APPLIED"


def record(w, match=None, waited=0, step=False):
    def go(c):
        return service.record_result(c, match or w.j["result"], w.j["state"], time.monotonic() - waited)
    return go if step else run(w, go)


def select_j17(w):
    register(w)
    done = record(w)
    assert (done["outcome"], done["data"]) == ("APPLIED", w.j["selection"])


def ask_quote(w, quote, alone=None):
    async def go(c):
        asked = await service.request_quote(c, w.j["request"]["job_id"], quote["candidate_id"], alone)
        return await service.record_quote(c, asked["data"]["quote_request_id"], quote) if asked["data"] else asked
    return run(w, go)


class Undo(Exception):
    pass


def shown(w):
    """두 대표에게 보일 경로. 매칭의 후보를 JSON으로 바꾼 것이다."""
    request = w.j["request"]
    requested = {c["call_id"]: datetime.fromisoformat(c["requested_at"]) for c in request["calls"]}
    return to_candidate(request, w.j["result"]["candidates"][0], requested).model_dump(mode="json")


async def propose(c, w):
    """매칭이 넣는 제안 한 줄과 일행 두 줄."""
    candidate, request = w.j["result"]["candidates"][0], w.j["request"]
    plan, fares = candidate["route_plan"], {f["call_id"]: f for f in w.j["quote"]["parties"]}
    detours = {x["participant_id"]: x["detour_seconds"] for x in plan["passenger_times"]}
    pid = (await repo.row(c, "insert into proposals (pickup_at, expires_at, status, route_plan, entrance)"
                             " values (%s, clock_timestamp() + interval '45 seconds', 'REP_PENDING', %s, '동문') returning proposal_id",
                          plan["pickup_at"], Jsonb(shown(w))))["proposal_id"]
    for call, party in zip(request["calls"], request["party_snapshots"], strict=True):
        fare = fares[call["call_id"]]
        await c.execute("insert into offer_parties (proposal_id, call_id, rep_id, solo_est, pooled_est, cap, detour, wait)"
                        " values (%s, %s, %s, %s, %s, %s, %s, extract(epoch from %s::timestamptz - %s::timestamptz)::int)",
                        (pid, call["call_id"], party["rep_id"], fare["solo_estimate_krw"], fare["pooled_estimate_krw"], fare["offered_cap_krw"],
                         max(detours[x["participant_id"]] for x in party["participants"]), plan["pickup_at"], call["requested_at"]))
    return pid


def hold(w, supply=None, quote=None, step=False, is_asked=True, spoil=None, is_undone=False, route=shown):
    """APPLIED가 아니면 제안까지 되돌린다. spoil은 제안을 넣은 뒤 확보 전에 망가뜨릴 SQL이다."""
    quote = quote or w.quote()
    if is_asked:
        ask_quote(w, quote)

    async def go(c):
        try:
            async with c.transaction():
                await repo.lock(c)
                pid = await propose(c, w)
                if spoil:
                    await c.execute(spoil, {"pid": pid})
                done = await service.hold(c, pid, w.j["request"]["job_id"], w.j["selection"]["selected"][0]["candidate_id"], quote,
                                          supply or w.supply(), route(w))
                if done["outcome"] != "APPLIED" or is_undone:
                    raise Undo
        except Undo:
            pass
        return done
    return go if step else run(w, go)


def close(w, reason="REP_TIMEOUT", step=False):
    """매칭이 제안을 먼저 닫고 같은 트랜잭션에서 점유를 푼다."""
    pid = w.pid()

    async def go(c):
        async with c.transaction():
            await repo.lock(c)
            await c.execute("update proposals set status = 'CLOSED', close_reason = %s where proposal_id = %s", (reason, pid))
            return await service.release(c, pid, reason)
    return go if step else run(w, go)


def settle(w):
    return run(w, lambda c: expiry.settle(c))


def counts(w):
    return tuple(w.count(t) for t in ("proposals", "offer_parties", "dispatch_context", "dispatch_member_holds", "reservations", "driver_requests"))


def assert_untouched(w):
    assert counts(w) == (0,) * 6 and w.statuses() == BOTH and w.count("calls", "active_proposal_id is not null") == 0


# --- 선택 저장

@pytest.mark.parametrize("change", [lambda m: {"job_id": "Other", "candidates": []}, lambda m: {**m, "job_id": "Other"}, lambda m: {**m, "route_cost_version": "MAP-9"}])
def test_answer_that_is_not_ours_does_not_block_the_real_one(w, change):
    register(w)
    assert record(w, change(w.j["result"]))["outcome"] == "REJECTED"
    assert w.count("dispatch_jobs", "result_body is not null") == 0
    assert record(w)["data"] == w.j["selection"]


def test_result_that_ran_out_of_time_stays_dropped(w):
    register(w)
    dropped = {"job_id": "J17", "action": "DROP_RESULT", "selected": []}
    assert (record(w, waited=60)["data"], record(w)["data"]) == (dropped, dropped)
    assert hold(w)["error"] == "NOT_SELECTED"
    assert_untouched(w)


def test_result_of_a_replaced_job_is_not_saved(w):
    register(w)
    register(w.another("-two", bay="B-4", calls="same"))
    assert record(w)["error"] == "STALE_JOB" and w.count("dispatch_jobs", "result_body is not null") == 0


def test_saved_result_is_replayed_even_after_the_job_is_replaced(w):
    select_j17(w)
    register(w.another("-two", bay="B-4", calls="same"))
    again = record(w)
    assert (again["outcome"], again["data"]) == ("REPLAY", w.j["selection"])
    assert record(w, {**w.j["result"], "x": 1})["error"] == "RESULT_ALREADY_RECORDED"


def test_selection_runs_without_the_dispatch_lock(w, monkeypatch):
    seen, evaluate = [], service.evaluate_selection

    def watched(*args, **options):
        seen.append(w.one("select count(*) from pg_locks where locktype = 'advisory' and database = (select oid from pg_database where datname = current_database())"))
        return evaluate(*args, **options)
    monkeypatch.setattr(service, "evaluate_selection", watched)
    select_j17(w)
    assert seen == [0]


def test_two_first_answers_are_saved_once(w):
    register(w)
    assert sorted(d["outcome"] for d in race(w, record(w, step=True), record(w, step=True))) == ["APPLIED", "REPLAY"]


# --- 임시 확보

def test_eight_connections_hold_once(w):
    select_j17(w)
    ask_quote(w, w.quote())
    done = run(w, *[hold(w, step=True, is_asked=False)] * 8)
    assert sorted(d["outcome"] for d in done) == ["APPLIED"] + ["REPLAY"] * 7 and all(d["data"] == done[0]["data"] for d in done)
    assert (done[0]["data"]["respond_by"], done[0]["data"]["hold_expires_at"]) == (w.z("13:04:47"), w.z("13:05:32"))
    assert counts(w) == (1, 2, 1, 3, 1, 0) and w.statuses() == {"C-1042": "PROVISIONAL", "C-1043": "PROVISIONAL"}


def test_undoing_the_proposal_undoes_the_hold(w):
    select_j17(w)
    assert hold(w, is_undone=True)["outcome"] == "APPLIED"
    assert_untouched(w)


def test_port_holds_nothing_without_the_selection(w):
    select_j17(w)
    candidate = Candidate.model_validate(shown(w))

    async def go(c):
        async with c.transaction():
            await repo.lock(c)
            pid = await propose(c, w)
            await DispatchPort().hold(c, pid, candidate, candidate.pickup_at, selected=None)
    with pytest.raises(NotHeld) as e:
        run(w, go)
    assert e.value.reply["error"] == "OFFER_MISMATCH"
    assert_untouched(w)


def test_route_is_written_after_the_hold(w):
    """실제 매칭은 경로를 비운 제안으로 확보한 뒤 같은 경로를 적는다. 적고 나면 그대로로 본다."""
    select_j17(w)
    assert hold(w, spoil="update proposals set route_plan = '{}' where proposal_id = %(pid)s")["outcome"] == "APPLIED"
    pid = w.pid()
    w.sql("update proposals set route_plan = %s where proposal_id = %s", Jsonb(shown(w)), pid)
    assert run(w, lambda c: service.is_held(c, pid)) is True


@pytest.mark.parametrize("spoil", [
    "update offer_parties set solo_est = solo_est + 1 where proposal_id = %(pid)s", "update offer_parties set rep_id = 'P1' where proposal_id = %(pid)s and call_id = 'C-1042'",
    "update offer_parties set detour = detour + 600 where proposal_id = %(pid)s", "update offer_parties set wait = wait + 600 where proposal_id = %(pid)s",
    "update offer_parties set decision = 'ACCEPTED', replied_at = clock_timestamp() where proposal_id = %(pid)s",
    "update proposals set expires_at = clock_timestamp() - interval '1 second' where proposal_id = %(pid)s",
    "update proposals set pickup_at = pickup_at + interval '1 second' where proposal_id = %(pid)s",
    "delete from offer_parties where proposal_id = %(pid)s and call_id = 'C-1043'"])
def test_offer_that_differs_is_not_held(w, spoil):
    select_j17(w)
    assert hold(w, spoil=spoil)["error"] == "OFFER_MISMATCH"
    assert_untouched(w)


@pytest.mark.parametrize("route", [lambda w: None, lambda w: {}, lambda w: w.j["result"]["candidates"][0]["route_plan"],
                                   lambda w: {**shown(w), "candidate_id": "K-other"}, lambda w: {**shown(w), "pickup_at": w.z("13:16:00")},
                                   lambda w: {**shown(w), "duration_seconds": shown(w)["duration_seconds"] + 1}],
                         ids=["없음", "빈 값", "계약 형식", "다른 후보", "다른 시각", "제안과 다름"])
def test_hold_needs_the_route_that_will_be_shown(w, route):
    """확보에 성공했으면 바로 다시 확인해도 그대로다. 그렇지 않을 경로는 쓰기 전에 거절한다."""
    select_j17(w)
    assert hold(w, route=route)["error"] == "OFFER_MISMATCH"
    assert_untouched(w)
    assert hold(w)["outcome"] == "APPLIED"
    pid = w.pid()
    assert run(w, lambda c: service.is_held(c, pid)) is True


@pytest.mark.parametrize("change, error", [
    ({"supply": "MAP-9"}, "STALE_COST"), ({"quote": 1}, "REQUOTE"),
    ({"sql": "update party_members set dropoff = 'SRID=4326;POINT(126.9794 37.5665)' where participant_id = 'P1'"}, "ROUTE_CHANGED"),
    ({"sql": "update party_members set pool_consent_at = null where participant_id = 'P1'"}, "PARTY_INELIGIBLE"),
    ({"sql": "update registrations set capacity = 2 where vehicle_id = 'V1'"}, "RESELECT_RESOURCE")])
def test_changed_condition_holds_nothing(w, change, error):
    select_j17(w)
    ask_quote(w, w.quote())
    if "sql" in change:
        w.sql(change["sql"])
    quote = w.quote(estimated_income_krw=1) if "quote" in change else None
    assert hold(w, supply=w.supply(cost=change.get("supply", "MAP-2")), quote=quote, is_asked=False)["error"] == error
    assert_untouched(w)


@pytest.mark.parametrize("case, error", [("same bay", "RESELECT_RESOURCE"), ("same member", "MEMBER_BUSY")])
def test_only_one_of_two_groups_gets_the_resource(w, case, error):
    w.driver("V2", zone="B", phase="WAITING", arrived="13:01:00")
    other = w.another("-two") if case == "same bay" else w.another("-two", bay="B-4", members={"P3-two": "M-P3"})
    select_j17(w)
    select_j17(other)
    first, second = race(w, hold(w, step=True), hold(other, step=True))
    assert (first["outcome"], second["error"]) == ("APPLIED", error) and counts(w) == (1, 2, 1, 3, 1, 0)


def test_every_held_group_can_still_get_its_own_car(w):
    other = w.another("-two", bay="B-4")
    select_j17(w)
    select_j17(other)
    assert hold(w)["outcome"] == "APPLIED"
    assert hold(other)["error"] == "RESELECT_RESOURCE"  # V1 한 대뿐이다
    w.driver("V2", zone="B", phase="WAITING", arrived="13:01:00")
    assert hold(other)["outcome"] == "APPLIED"


@pytest.mark.parametrize("saved_at, error", [("13:11:00", None), ("13:11:01", "PICKUP_UNREACHABLE")])
@pytest.mark.parametrize("is_alone", [False, True])
def test_hold_is_undone_when_it_is_too_late_to_walk(w, monkeypatch, is_alone, saved_at, error):
    """240초를 걸어 13:15:00에 타려면 13:11:00에는 나서야 한다. 검사한 뒤 호출을 바꾸기 직전에 늦어진 경우다."""
    if not is_alone:
        select_j17(w)
    w.set("13:11:00")
    w.seen("V1", "13:11:00")
    change = repo.change

    async def slow(conn, query, *values):
        if "set status = 'PROVISIONAL'" in query:
            w.set(saved_at)
        return await change(conn, query, *values)
    monkeypatch.setattr(repo, "change", slow)
    until = w.z("13:12:00")
    done = hold_alone(w, valid_until=until) if is_alone else hold(w, quote=w.quote(valid_until=until))
    assert (done["outcome"], done["error"]) == ("REJECTED" if error else "APPLIED", error)
    if error:
        assert_untouched(w)


# --- 해제와 만료

def test_unrelated_expired_hold_does_not_delay_the_answer(w):
    """막고 있는 제안이 살아 있으면, 다른 제안이 만료됐더라도 확보할 수 없다고 바로 답한다."""
    w.driver("V2", zone="B", phase="WAITING", arrived="13:01:00")
    alive = w.another("-two", bay="B-4")
    same_member = w.another("-three", bay="B-5", members={"P3-three": "M-P3-two"})
    same_bay = w.another("-four", bay="B-4")
    for one in (w, alive, same_member, same_bay):
        select_j17(one)
    assert hold(w)["outcome"] == "APPLIED"
    w.set("13:04:30")
    assert hold(alive)["outcome"] == "APPLIED"
    w.set("13:04:47")
    for vehicle in ("V1", "V2"):
        w.seen(vehicle, "13:04:47")
    assert run(w, lambda c: expiry.find_due(c)) == {w.pid()}
    assert ask_quote(same_member, same_member.quote())["error"] == "MEMBER_BUSY"
    assert hold(same_bay)["error"] == "RESELECT_RESOURCE"
    w.set("13:05:15")
    assert ask_quote(same_member, same_member.quote())["error"] == "CLEANUP_PENDING"


def test_live_bay_answers_before_the_cars_are_counted(w):
    """칸을 쥔 제안이 살아 있으면, 만료된 다른 제안을 정리해야 차가 나는 때에도 바로 답한다."""
    w.driver("V2", zone="B", phase="WAITING", arrived="13:01:00")
    alive, same_bay = w.another("-two", bay="B-4"), w.another("-three", bay="B-4")
    for one in (w, alive, same_bay):
        select_j17(one)
    assert hold(w)["outcome"] == "APPLIED"
    w.set("13:04:30")
    assert hold(alive)["outcome"] == "APPLIED"
    w.set("13:04:47")
    w.seen("V1", "13:04:47")
    w.sql("update shifts set offline_at = %s, duty_status = 'OFFLINE' where shift_id = 'S-V2'", w.at("13:04:47"))
    assert hold(same_bay)["error"] == "RESELECT_RESOURCE"


def test_expired_pool_is_released_once_by_matching(w):
    other = w.another("-two")
    select_j17(w)
    select_j17(other)
    assert hold(w)["outcome"] == "APPLIED"
    w.set("13:04:47")
    w.seen("V1", "13:04:47")
    assert run(w, lambda c: expiry.find_due(c)) == {w.pid()} and settle(w) == 0
    assert hold(other)["error"] == "CLEANUP_PENDING"
    done = run(w, *[close(w, step=True)] * 8)
    assert sorted(done, key=len) == [{}] * 7 + [BOTH] and w.count("dispatch_exclusions") == 1
    assert hold(other)["outcome"] == "APPLIED"
    before = w.sql("select * from calls order by call_id"), w.sql("select * from reservations order by 1"), w.sql("select * from dispatch_member_holds order by 1")
    assert close(w) == {}
    assert before == (w.sql("select * from calls order by call_id"), w.sql("select * from reservations order by 1"), w.sql("select * from dispatch_member_holds order by 1"))


def test_only_the_call_that_ran_out_is_unmatched(w):
    w.sql("update calls set wait_limit_at = %s, requested_at = %s where call_id = 'C-1042'", w.at("13:04:40"), w.at("12:49:40"))
    w.j["request"]["calls"][0] |= {"requested_at": w.z("12:49:40"), "wait_limit_at": w.z("13:04:40")}
    w.j["request"]["party_snapshots"][0]["ready_at"] = w.z("12:49:40")
    select_j17(w)
    assert hold(w)["data"]["hold_expires_at"] == w.z("13:04:40")
    w.set("13:04:40")
    assert close(w, "RECHECK_FAILED") == {"C-1042": "UNMATCHED", "C-1043": "REQUESTED"}
    assert [e[2] for e in w.events("call.unmatched")] == ["C-1042"] and w.count("dispatch_exclusions") == 0


def hold_alone(w, **changes):
    """C-1042 일행만 타는 일행 전용 제안."""
    w.sql("update calls set mode = 'PARTY_ONLY' where call_id = 'C-1042'")
    whole, fare = w.j["result"]["candidates"][0], w.quote()["parties"][0]
    plan = whole["route_plan"]
    plan = {**plan, "stops": plan["stops"][:2], "passenger_times": plan["passenger_times"][:2],
            "legs": [{**leg, "on_board": [i for i in leg["on_board"] if i != "P3"]} for leg in plan["legs"][:2]]}
    alone = {**copy.deepcopy(whole), "candidate_id": "S1", "calls": whole["calls"][:1], "seat_count": 2, "route_plan": plan}
    fare |= {"solo_estimate_krw": 24000, "pooled_estimate_krw": 24000, "saving_krw": 0, "offered_cap_krw": 24000,
             "shares": [{"participant_id": "P1", "estimate_krw": 12000}, {"participant_id": "P2", "estimate_krw": 12000}]}
    quote = w.quote(candidate_id="S1", parties=[fare], leg_fares_krw=[18000, 6000], estimated_income_krw=24000, **changes)
    w.j["request"] |= {"job_id": "J40", "calls": w.j["request"]["calls"][:1], "party_snapshots": w.j["request"]["party_snapshots"][:1]}
    register(w)
    assert ask_quote(w, quote, alone)["outcome"] == "APPLIED"
    return run(w, lambda c: service.hold_alone(c, "J40", alone, "B-3", quote, w.supply()))


def test_party_only_hold_is_settled_once(w):
    data = hold_alone(w)["data"]
    assert (data["proposal_status"], data["respond_by"], data["hold_expires_at"]) == ("DRIVER_PENDING", None, w.z("13:05:32"))
    assert counts(w) == (1, 1, 1, 2, 1, 0)
    w.set("13:05:32")
    assert sum(run(w, *[lambda c: expiry.settle(c)] * 4)) == 1
    assert w.sql("select status, close_reason from proposals") == [("CLOSED", "RECHECK_FAILED")] and w.statuses() == BOTH
    assert w.count("dispatch_member_holds") == w.count("reservations", "status = 'HELD'") == 0 and len(w.events("dispatch.failed")) == 1


def test_deadline_only_moves_earlier(w):
    hold_alone(w)
    for limit in ("13:05:00", "13:18:03"):
        w.sql("update calls set wait_limit_at = %s where call_id = 'C-1042'", w.at(limit))
        assert settle(w) == 0
        assert w.sql("select p.expires_at, r.expires_at from proposals p join reservations r using (proposal_id)") == [(w.at("13:05:00"),) * 2]
    w.sql("update calls set wait_limit_at = null where call_id = 'C-1042'")
    assert settle(w) == 1 and w.statuses() == BOTH


def test_waiting_calls_come_back_after_the_answer_is_due(w):
    register(w)
    assert run(w, lambda c: search.waiting_calls(c)) == []
    w.set("13:05:00")
    assert run(w, lambda c: search.waiting_calls(c)) == ["C-1042", "C-1043"]
