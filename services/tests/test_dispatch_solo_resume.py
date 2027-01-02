"""#278 즉시 단독 호출의 다음 단계 판정. 단위 테스트는 조회를 대신하고, DB 사례는 Postgres가 있는 CI에서 돈다."""
import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.types.json import Jsonb
from test_dispatch_solo_inputs import CALL, Sources, add_solo, area
from test_dispatch_solo_registration import prepare, register
from test_dispatch_store import dsn, hold_alone, run, w  # noqa: F401
from test_fare_estimates import RULE

import worker_dispatch
from dispatch import engine_adapter, pipeline, quoting, recovery, service, solo_resume
from dispatch import repository as repo
from dispatch.solo_candidate import builder
from dispatch.solo_resume import decide
from fares import quotes

REAL_LOAD = pipeline.supply.load

NOW = datetime(2026, 12, 29, 7, 0, tzinfo=timezone.utc)
LATER, PAST = NOW + timedelta(minutes=5), NOW - timedelta(seconds=1)
needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def call(status="REQUESTED", **changes):
    return {"call_id": "C-1", "status": status, "mode": "SOLO", "scheduled_at": None, "wait_limit_at": LATER,
            "dispatch_job_id": None, "dispatch_generation": 0, "active_proposal_id": None} | changes


def job(**changes):
    return {"job_id": "J-1", "request_body": {"job_id": "J-1", "deadline": LATER.isoformat(), "calls": [{"call_id": "C-1"}]}} | changes


def proposal(status="DRIVER_PENDING", **changes):
    return {"proposal_id": "P-1", "status": status, "expires_at": LATER} | changes


def attempt(no=1, decision=None, closed_at=None, expires_at=LATER):
    return {"attempt_no": no, "decision": decision, "closed_at": closed_at, "expires_at": expires_at}


def step(c=None, **kw):
    found = decide({"call": c or call(), "job": None, "proposal": None, "attempt": None, "trip_id": None} | kw, NOW)
    return found.action, found.reason


def held(**changes):
    return call("PROVISIONAL", active_proposal_id="P-1", dispatch_generation=2, **changes)


def test_saved_but_unregistered_call_is_registered():
    assert step() == ("REGISTER", None)


def test_a_current_job_goes_to_the_hold():
    found = decide({"call": call(dispatch_job_id="J-1", dispatch_generation=3), "job": job(), "proposal": None,
                    "attempt": None, "trip_id": None}, NOW)
    assert (found.action, found.job_id, found.generation) == ("HOLD", "J-1", 3)


@pytest.mark.parametrize("deadline", [NOW, PAST], ids=["정각", "지남"])
def test_an_expired_job_is_replaced_while_the_call_still_waits(deadline):
    old = job(request_body={"job_id": "J-1", "deadline": deadline.isoformat(), "calls": [{"call_id": "C-1"}]})
    assert step(call(dispatch_job_id="J-1"), job=old) == ("REGISTER", "JOB_EXPIRED")


def body(**changes):
    return job()["request_body"] | changes


@pytest.mark.parametrize("found", [
    None, job(job_id="J-OTHER"), job(request_body={"job_id": "J-1", "calls": [{"call_id": "C-1"}]}),
    job(request_body=body(deadline="bad")), job(request_body=body(deadline="2026-12-29T07:05:00")),
    job(request_body=body(calls=[{"call_id": "C-9"}])), job(request_body=body(job_id="J-OTHER")),
    job(request_body={k: v for k, v in body().items() if k != "job_id"}),
    job(request_body=body(calls=[{"call_id": "C-1"}, {"call_id": "C-2"}])), job(request_body=body(calls=[])),
], ids=["작업 없음", "다른 작업", "마감 없음", "마감 형식", "시간대 없음", "다른 호출", "본문 ID 불일치", "본문 ID 없음", "호출 둘", "호출 없음"])
def test_a_job_that_cannot_be_trusted_is_held_back(found):
    assert step(call(dispatch_job_id="J-1"), job=found) == ("BLOCKED", "JOB_MISMATCH")


@pytest.mark.parametrize("limit, reason", [
    (None, "MISSING_LIMIT"), (NOW, "WAIT_EXPIRED"), (PAST, "WAIT_EXPIRED"), (LATER - timedelta(seconds=1), "WAIT_SHORTENED"),
], ids=["한도 소실", "정각", "지남", "확보 마감보다 앞당겨짐"])
@pytest.mark.parametrize("last", [None, attempt()], ids=["요청 전", "응답 대기"])
def test_a_held_call_is_cleaned_when_its_wait_limit_changed(limit, reason, last):
    found = decide({"call": held(wait_limit_at=limit), "job": None, "proposal": proposal(), "attempt": last, "trip_id": None}, NOW)
    assert (found.action, found.reason, found.proposal_id) == ("EXPIRE", reason, "P-1")


@pytest.mark.parametrize("limit", [NOW, PAST], ids=["정각", "지남"])
def test_the_wait_limit_ends_the_search_before_anything_else(limit):
    assert step(call(wait_limit_at=limit)) == ("EXPIRE", "WAIT_EXPIRED")
    assert step(call(wait_limit_at=limit, dispatch_job_id="J-1"), job=job()) == ("EXPIRE", "WAIT_EXPIRED")


def test_no_wait_limit_is_held_back():
    assert step(call(wait_limit_at=None)) == ("BLOCKED", "MISSING_LIMIT")


@pytest.mark.parametrize("last", [None, attempt(closed_at=PAST), attempt(decision="DECLINED", closed_at=PAST)],
                         ids=["첫 요청 전", "무응답", "거절"])
def test_a_live_hold_without_an_open_request_asks_a_driver(last):
    assert step(held(), proposal=proposal(), attempt=last) == ("REQUEST", None)


def test_an_open_request_is_left_to_be_answered():
    assert step(held(), proposal=proposal(), attempt=attempt()) == ("WAIT_DRIVER", None)


@pytest.mark.parametrize("kw", [
    {"proposal": proposal(expires_at=NOW)}, {"proposal": proposal(), "attempt": attempt(expires_at=NOW)},
], ids=["확보 만료 정각", "요청 만료 정각"])
def test_expired_resources_are_cleaned_before_anything_else(kw):
    assert step(held(), **kw)[0] == "EXPIRE"


@pytest.mark.parametrize("kw, reason", [
    ({}, "PROPOSAL_MISSING"), ({"proposal": proposal(proposal_id="P-OLD")}, "PROPOSAL_MISSING"),
    ({"proposal": proposal("CLOSED")}, "PROPOSAL_STATE"), ({"proposal": proposal("REP_PENDING")}, "PROPOSAL_STATE"),
    ({"proposal": proposal(), "attempt": attempt(decision="ACCEPTED", closed_at=PAST)}, "ACCEPTED_NOT_CONFIRMED"),
], ids=["제안 없음", "교체된 제안", "닫힘", "대표 대기", "수락 후 미확정"])
def test_contradicting_evidence_is_held_back(kw, reason):
    assert step(held(), **kw) == ("BLOCKED", reason)


def test_after_acceptance_the_same_trip_is_returned():
    found = decide({"call": call("CONFIRMED"), "job": None, "proposal": None, "attempt": None, "trip_id": "T-1"}, NOW)
    assert (found.action, found.trip_id) == ("ASSIGNED", "T-1")
    assert step(call("BOARDED")) == ("BLOCKED", "TRIP_MISSING")


@pytest.mark.parametrize("status", ["CANCELED", "UNMATCHED", "COMPLETED", "NO_SHOW"])
def test_an_ended_call_is_never_restarted(status):
    assert step(call(status, wait_limit_at=PAST), job=job(), proposal=proposal()) == ("ENDED", status)


@pytest.mark.parametrize("changes", [{"mode": "EXTERNAL_POOL"}, {"scheduled_at": LATER}])
def test_only_immediate_calls_of_one_party_are_taken(changes):
    assert step(call(**changes)) == ("SKIP", "NOT_IMMEDIATE_ALONE")


def test_read_asks_only_for_what_the_call_points_to(monkeypatch):
    asked = []

    async def rows(conn, query, *values):
        asked.append((query, values))
        return {solo_resume.CALL: [held()], solo_resume.PROPOSAL: [proposal()], solo_resume.ATTEMPT: [attempt()]}.get(query, [])

    async def clock(conn):
        return NOW
    monkeypatch.setattr(repo, "rows", rows)
    monkeypatch.setattr(repo, "clock", clock)
    found = asyncio.run(solo_resume.read(Conn(), "C-1"))
    assert (found.action, found.proposal_id) == ("WAIT_DRIVER", "P-1")
    assert [q for q, _ in asked] == [solo_resume.CALL, solo_resume.PROPOSAL, solo_resume.ATTEMPT]
    assert asked[1][1] == ("C-1", "P-1")


def test_read_of_a_missing_call(monkeypatch):
    async def rows(conn, query, *values):
        return []
    monkeypatch.setattr(repo, "rows", rows)
    found = asyncio.run(solo_resume.read(Conn(), "none"))
    assert (found.action, found.reason) == ("BLOCKED", "CALL_NOT_FOUND")


class Conn:
    def transaction(self):
        class Tx:
            async def __aenter__(_):
                return None

            async def __aexit__(_, *args):
                return False
        return Tx()

    async def execute(self, query, values=None):
        assert query == "set transaction isolation level repeatable read read only"


def test_queries_only_read():
    for query in (solo_resume.CALL, solo_resume.JOB, solo_resume.PROPOSAL, solo_resume.ATTEMPT, solo_resume.TRIP,
                  solo_resume.PENDING):
        assert query.lstrip().startswith("select") and "for update" not in query


@needs_db
def test_one_call_moves_through_the_steps(w):  # noqa: F811
    def now():
        return run(w, lambda c: solo_resume.read(c, "C-1042"))
    w.sql("update calls set mode = 'SOLO' where call_id = 'C-1042'")
    assert now().action == "REGISTER"
    assert [i for _, i in run(w, lambda c: solo_resume.pending(c, 0, 20))] == ["C-1042"]
    hold_alone(w)
    w.sql("update calls set mode = 'SOLO' where call_id = 'C-1042'")
    assert now().action == "REQUEST"
    assert now() == now() and w.count("proposals") == 1
    w.sql("update calls set status = 'CANCELED', active_proposal_id = null where call_id = 'C-1042'")
    assert now().action == "ENDED"
    assert run(w, lambda c: solo_resume.pending(c, 0, 20)) == []


FOUND = {"outcome": "READY", "call_id": "C-1", "pickups": []}


def stored_basis(monkeypatch, basis):
    async def row(conn, query, *values):
        return None if basis == "no job" else {"basis": basis}
    monkeypatch.setattr(repo, "row", row)
    return asyncio.run(solo_resume.load_input(None, "J-1"))


def test_the_saved_input_is_read_back(monkeypatch):
    assert stored_basis(monkeypatch, {"C-1": {"members": {}, "dropoffs": {}, "resume": FOUND}}) == FOUND


@pytest.mark.parametrize("basis", [
    "no job", None, {"C-1": {"members": {}}}, {"C-1": {"resume": "bad"}}, {"C-1": {"resume": FOUND | {"call_id": "C-9"}}},
    {"C-1": {"resume": FOUND}, "C-2": {"resume": FOUND | {"call_id": "C-2"}}},
], ids=["작업 없음", "근거 없음", "이전에 등록한 작업", "모양 다름", "다른 호출", "두 호출"])
def test_nothing_is_guessed_when_the_input_is_missing(monkeypatch, basis):
    assert stored_basis(monkeypatch, basis) is None


@needs_db
def test_the_same_candidate_is_chosen_after_memory_is_lost(w):  # noqa: F811
    add_solo(w)
    ready = prepare(w)
    ready["request"].found = ready["found"]
    assert register(w, ready) == ("APPLIED", None)
    restored = run(w, lambda c: solo_resume.load_input(c, "J-S1"))
    assert restored == ready["found"]
    chosen = run(w, lambda c: builder(restored)(c, "J-S1"))
    assert chosen is not None and chosen == run(w, lambda c: builder(ready["found"])(c, "J-S1"))
    ready["request"].found = ready["found"] | {"pickups": []}
    assert register(w, ready) == ("REPLAY", None)  # 처음 근거를 덮지 않는다
    assert run(w, lambda c: solo_resume.load_input(c, "J-S1")) == restored


# 워커가 부를 결합: 등록 → 확보 → 기존 기사 요청


@pytest.mark.parametrize("sources, source", [(None, object()), ("일부", object()), ("모두", None)], ids=["공급 없음", "일부 없음", "ETA 없음"])
def test_nothing_starts_without_every_supplier(monkeypatch, sources, source):
    given = sources and pipeline.SoloSources(1, 1, None if sources == "일부" else 1, 1, 60, 1)
    monkeypatch.setattr(pipeline.supply, "source", source)

    def connect():
        raise AssertionError("공급이 없으면 읽지도 않는다")
    assert asyncio.run(pipeline.start_solo(connect, given, 7)) == ({}, 7)


@pytest.fixture
def worker(w, monkeypatch):  # noqa: F811
    """워커가 쓰는 연결과 공급자 대역. 기사 V1은 B구역에서 기다린다."""
    add_solo(w)
    w.sql("update fare_policies set fare_rule = %s", Jsonb(RULE))  # 실제 견적기를 쓴다
    sources = Sources(w, walk=120)

    @asynccontextmanager
    async def connect():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            yield conn

    async def load(conn, zones=(), **kw):
        return w.supply()

    async def within(call_id):
        return area(w, "B")
    monkeypatch.setattr(pipeline.supply, "source", object())
    monkeypatch.setattr(pipeline.supply, "load", load)
    async def is_current(version, valid_until):
        return True
    given = pipeline.SoloSources(within, sources.walks, sources.legs, sources.cost_version, 60, is_current)
    return SimpleNamespace(connect=connect, sources=sources, given=given,
                           start=lambda: asyncio.run(pipeline.start_solo(connect, given)),
                           cycle=lambda: asyncio.run(recovery.run_once(pipeline.recovery_ports(connect))))


def written(w):  # noqa: F811
    return tuple(w.count(t) for t in ("dispatch_jobs", "proposals", "reservations", "driver_requests", "trips"))


def stop_before_hold(monkeypatch):
    """등록한 직후 멈춘 것처럼 확보만 실패시킨다. 되돌리는 함수를 준다."""
    hold = quoting.hold_single

    async def stopped(*args, **kw):
        raise RuntimeError("등록 직후 중단")
    monkeypatch.setattr(quoting, "hold_single", stopped)
    return lambda: monkeypatch.setattr(quoting, "hold_single", hold)


@needs_db
def test_a_saved_call_reaches_one_driver_request(w, worker):  # noqa: F811
    worker.start()
    assert written(w) == (1, 1, 1, 0, 0)
    for _ in range(2):  # 중복 주기
        worker.start()
        worker.cycle()
    assert written(w) == (1, 1, 1, 1, 0)


@needs_db
def test_a_stop_after_registration_resumes_the_same_job(w, worker, monkeypatch):  # noqa: F811
    resume = stop_before_hold(monkeypatch)
    worker.start()
    assert written(w) == (1, 0, 0, 0, 0)
    resume()
    worker.start()
    assert written(w) == (1, 1, 1, 0, 0)


@needs_db
def test_an_expired_job_is_dropped_and_registered_again(w, worker, monkeypatch):  # noqa: F811
    resume = stop_before_hold(monkeypatch)
    worker.start()
    resume()
    w.set("13:05:30")  # 작업 마감(60초)은 지났고 대기 한도는 남았다
    w.seen("V1", "13:05:30")  # 기사 위치는 살아 있다
    worker.start()
    assert written(w) == (2, 1, 1, 0, 0)


@needs_db
@pytest.mark.parametrize("is_open", [True, False], ids=["갈 수 있음", "갈 수 없음"])
def test_a_waypoint_job_saved_in_the_old_form_is_collected_again(w, worker, monkeypatch, is_open):  # noqa: F811
    """경유지 ID가 하나뿐이던 입력(via_id)으로는 확보하지 않고, 작업 마감 뒤 새로 모은다 (#590)."""
    w.sql("update calls set via = 'SRID=4326;POINT(127.09 37.51)', via_name = '모아빌딩' where call_id = %s", CALL)
    resume = stop_before_hold(monkeypatch)
    worker.start()
    resume()
    request, basis = w.sql("select request_body, basis from dispatch_jobs")[0]
    found = basis[CALL]["resume"]
    (via,) = found.pop("via_ids").values()
    found["via_id"] = "VIA"
    for leg in (*request["route_costs"], *found["route_costs"], *found["route_legs"]):
        leg |= {k: "VIA" for k in ("from", "to") if leg[k] == via}
    assert {(c["from"], c["to"]) for c in request["route_costs"]} == {(c["from"], c["to"]) for c in found["route_costs"]} == {("POINT-01", "VIA"), ("VIA", "STOP-1")}
    w.sql("update dispatch_jobs set request_body = %s, basis = %s", Jsonb(request), Jsonb(basis))
    asked = len(worker.sources.asked_legs)
    for _ in range(2):
        worker.start()
        assert written(w) == (1, 0, 0, 0, 0) and len(worker.sources.asked_legs) == asked
    if not is_open:
        worker.sources.change = lambda answers: [a | ({"status": "NO_ROUTE"} if a["from"].startswith("VIA") else {}) for a in answers]
    w.set("13:05:30")
    w.seen("V1", "13:05:30")
    worker.start()
    assert written(w) == ((2, 1, 1, 0, 0) if is_open else (1, 0, 0, 0, 0)) and len(worker.sources.asked_legs) > asked


@needs_db
def test_the_wait_limit_closes_once_and_nothing_restarts(w, worker):  # noqa: F811
    w.set("13:19:00")
    worker.start()
    for _ in range(2):
        worker.cycle()
    worker.start()
    assert w.sql("select status from calls where call_id = %s", CALL) == [("UNMATCHED",)]
    assert written(w) == (0, 0, 0, 0, 0) and [e[2] for e in w.events("call.unmatched")].count(CALL) == 1


@needs_db
def test_an_accepted_request_becomes_one_trip_and_stays_one(w, worker):  # noqa: F811
    worker.start()
    worker.cycle()
    pid = w.one("select proposal_id from proposals")
    body = {"version": 1, "attempt_no": 1, "decision": "ACCEPTED", "decline_reason": None}
    assert run(w, lambda c: service.reply_driver(c, "D-V1", pid, body, uuid.uuid4(), "accept", w.supply()))["outcome"] == "APPLIED"
    worker.start()
    worker.cycle()
    assert written(w) == (1, 1, 1, 1, 1)
    assert run(w, lambda c: solo_resume.read(c, CALL)).action == "ASSIGNED"


@needs_db
def test_a_call_canceled_after_registration_is_not_held(w, worker, monkeypatch):  # noqa: F811
    resume = stop_before_hold(monkeypatch)
    worker.start()
    resume()
    w.sql("update calls set status = 'CANCELED', dispatch_job_id = null, dispatch_generation = dispatch_generation + 1 where call_id = %s", CALL)
    worker.start()
    assert written(w) == (1, 0, 0, 0, 0)


@needs_db
def test_a_call_canceled_while_quoting_gets_no_hold(w, worker, monkeypatch):  # noqa: F811
    make_quote = quotes.make_quote

    async def canceled_meanwhile(conn, basis):
        quote = await make_quote(conn, basis)
        w.sql("update calls set status = 'CANCELED', dispatch_job_id = null, dispatch_generation = dispatch_generation + 1"
              " where call_id = %s", CALL)
        return quote
    monkeypatch.setattr(quotes, "make_quote", canceled_meanwhile)
    worker.start()
    assert written(w) == (1, 0, 0, 0, 0)
    assert w.sql("select status from calls where call_id = %s", CALL) == [("CANCELED",)]


def held_back(w):  # noqa: F811
    return w.sql("select dispatch_job_id is not null, dispatch_generation from calls where call_id = %s", CALL)


@needs_db
def test_the_same_worker_resumes_after_the_cost_version_changes(w, worker, monkeypatch):  # noqa: F811
    resume = stop_before_hold(monkeypatch)
    worker.start()
    resume()
    monkeypatch.setattr(pipeline.supply, "load", REAL_LOAD)  # 워커가 설정한 원천을 그대로 탄다
    worker.sources.version = "MAP-3"
    worker.sources.change = lambda answers: [a | {"route_cost_version": "MAP-3"} for a in answers]

    async def estimate(pickup, candidates, depart_at):
        return []

    async def main():
        stop = asyncio.Event()
        task = asyncio.create_task(worker_dispatch.run(worker.connect, stop, estimate=estimate, cost_version="MAP-2",
                                                       solo=worker.given, interval=0.01))
        async with asyncio.timeout(30):
            while not w.count("reservations"):
                await asyncio.sleep(0.02)
            stop.set()
            await task
    asyncio.run(main())
    assert written(w)[:3] == (2, 1, 1)
    versions = w.sql("select basis -> %s -> 'resume' ->> 'route_cost_version' from dispatch_jobs order by 1", CALL)
    assert versions == [("MAP-2",), ("MAP-3",)]


@pytest.mark.parametrize("answers, expected", [
    (["MAP-3", "MAP-3"], "MAP-3"), (["MAP-2", "MAP-3"], None), ([" ", " "], None), ([True, True], None), ([RuntimeError()] * 2, None),
], ids=["그대로", "조회 중 변경", "공백", "불리언", "조회 실패"])
def test_the_supply_carries_only_a_version_that_held_during_the_eta_lookup(monkeypatch, answers, expected):
    replies = iter(answers)

    async def cost_version():
        answer = next(replies)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def nothing(*args):
        return []

    async def clock(conn):
        return datetime(2026, 12, 24, tzinfo=timezone.utc)

    @asynccontextmanager
    async def transaction():
        yield
    monkeypatch.setattr(repo, "clock", clock)
    monkeypatch.setattr(repo, "rows", nothing)
    monkeypatch.setattr(pipeline.supply, "source", engine_adapter.eta_source(nothing, cost_version))
    got = asyncio.run(REAL_LOAD(SimpleNamespace(transaction=transaction)))
    assert got["route_cost_version"] == expected


@needs_db
@pytest.mark.parametrize("version", [" ", True, 3, ""], ids=["공백", "불리언", "숫자", "빈값"])
def test_a_malformed_cost_version_keeps_the_job(w, worker, monkeypatch, version):  # noqa: F811
    resume = stop_before_hold(monkeypatch)
    worker.start()
    resume()
    before = held_back(w)
    worker.sources.version = version
    worker.start()
    assert written(w) == (1, 0, 0, 0, 0) and held_back(w) == before


@needs_db
@pytest.mark.parametrize("answer", [None, RuntimeError()], ids=["버전 없음", "조회 실패"])
def test_without_a_current_cost_version_nothing_is_written(w, worker, monkeypatch, answer):  # noqa: F811
    resume = stop_before_hold(monkeypatch)
    worker.start()
    resume()
    before = held_back(w)

    async def cost_version():
        if answer:
            raise answer
    asyncio.run(pipeline.start_solo(worker.connect, worker.given._replace(cost_version=cost_version)))
    assert written(w) == (1, 0, 0, 0, 0) and held_back(w) == before
    worker.start()
    assert written(w) == (1, 1, 1, 0, 0)


@needs_db
def test_the_worker_starts_solo_calls_only_when_the_suppliers_are_passed(w, worker):  # noqa: F811
    async def estimate(pickup, candidates, depart_at):
        return []

    async def main(solo, rounds):
        stop = asyncio.Event()
        task = asyncio.create_task(worker_dispatch.run(worker.connect, stop, estimate=estimate, cost_version="MAP-2", solo=solo, interval=0.01))
        async with asyncio.timeout(30):
            while not rounds():
                await asyncio.sleep(0.02)
            stop.set()
            await task

    ticks = iter(range(10))
    asyncio.run(main(None, lambda: next(ticks, None) is None))
    assert written(w) == (0, 0, 0, 0, 0)
    asyncio.run(main(worker.given, lambda: w.count("reservations")))
    assert written(w)[:3] == (1, 1, 1)  # 첫 기사 요청은 같은 워커의 인계 주기가 이어서 할 수 있다


def test_a_cost_replaced_before_saving_reserves_nothing(w, worker):  # noqa: F811
    asked = []

    async def replaced(version, valid_until):
        asked.append((version, valid_until.tzinfo is not None))
        return False

    asyncio.run(pipeline.start_solo(worker.connect, worker.given._replace(is_current=replaced)))

    assert asked == [("MAP-2", True)]
    assert written(w) == (1, 0, 0, 0, 0)
    worker.start()  # 다시 쓸 수 있으면 같은 작업으로 확보한다
    assert written(w)[:3] == (1, 1, 1)


@pytest.mark.parametrize("failing", [False, True], ids=["정상 종료", "워커 실패"])
def test_the_worker_process_opens_and_always_closes_navigation(monkeypatch, failing):
    done, given = [], object()

    async def prepare():
        done.append("prepare")

    async def stop_traffic():
        done.append("stop")

    async def run_worker(connect, stop, **kw):
        done.append(kw["solo"])
        assert kw["reservation"] is given  # 예약도 같은 공급자로 확보한다
        if failing:
            raise RuntimeError

    class Pool:
        connection = None

        def __init__(self, *args, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(worker_dispatch.navigation, "prepare", prepare)
    monkeypatch.setattr(worker_dispatch.traffic, "stop", stop_traffic)
    monkeypatch.setattr(worker_dispatch, "AsyncConnectionPool", Pool)
    monkeypatch.setattr(worker_dispatch, "database_url", lambda: "")
    monkeypatch.setattr(worker_dispatch, "solo_sources", lambda: given)
    monkeypatch.setattr(worker_dispatch, "run", run_worker)
    if failing:
        with pytest.raises(RuntimeError):
            asyncio.run(worker_dispatch.main())
    else:
        asyncio.run(worker_dispatch.main())
    assert done == ["prepare", given, "stop"]


def test_without_operating_suppliers_the_worker_gets_none():
    assert worker_dispatch.solo_sources() is None


# 시연 전용 주입 자료


def demo_sheet(w):  # noqa: F811
    """지금 DB의 값으로 만든 시연 자료. 실제 시연 자료가 아니다."""
    [(version, lat, lng)] = w.sql("select version, st_y(origin::geometry), st_x(origin::geometry) from calls where call_id = %s", CALL)
    [(venue, point, zone_lat, zone_lng)] = w.sql(
        "select z.event_venue_id, d.pickup_point_id, st_y(z.location::geometry), st_x(z.location::geometry)"
        " from zones z join dispatch_pickup_policy d using (zone_id) where z.zone_id = 'B'")
    spot = {"zone_id": "B", "pickup_point_id": point, "lat": zone_lat, "lng": zone_lng, "status": "OK", "walk_seconds": 120, "source": "ROUTE"}
    return {CALL: {"version": version, "origin": {"lat": lat, "lng": lng}, "event_venue_id": venue, "valid_until": w.at("13:30:00"),
                   "spots": [spot]}}


def start_demo(worker, sheet):
    made = []

    def costs(wait_limit_at):
        made.append(wait_limit_at)
        return SimpleNamespace(legs=worker.sources.legs, cost_version=worker.sources.cost_version, is_current=worker.given.is_current)
    given = pipeline.demo_sources(sheet, costs, worker.sources.cost_version, 60)
    asyncio.run(pipeline.start_solo(worker.connect, given))
    return made


def test_a_verified_demo_sheet_reaches_one_hold_with_its_own_wait_limit(w, worker):  # noqa: F811
    made = start_demo(worker, demo_sheet(w))

    assert written(w)[:3] == (1, 1, 1)
    [(limit,)] = w.sql("select wait_limit_at from calls where call_id = %s", CALL)
    assert made == [limit, limit]  # 등록 직전과 확보 직전에 새로 만든다


@pytest.mark.parametrize("change", [
    None,
    lambda e: e.update(version=e["version"] + 1),
    lambda e: e["origin"].update(lat=e["origin"]["lat"] + 0.001),
    lambda e: e.update(event_venue_id="다른 행사장"),
    lambda e: e.update(valid_until=e["valid_until"] - timedelta(hours=1)),
    lambda e: e.update(spots=[]),
    lambda e: e["spots"][0].update(pickup_point_id="POINT-X"),
    lambda e: e["spots"][0].update(lat=e["spots"][0]["lat"] + 0.001),
    lambda e: e["spots"][0].update(source="ESTIMATE"),
    lambda e: e["spots"][0].pop("walk_seconds"),
    lambda e: e["spots"][0].update(walk_seconds=301),
    lambda e: e.update(walk_limit_seconds=60),
], ids=["자료 없음", "호출 버전", "출발 좌표", "행사장", "기한 지남", "지점 없음", "지점 ID", "지점 좌표", "추정 출처", "보행 초 누락",
        "탐색 한도 초과", "더 짧은 한도"])
def test_a_missing_or_different_demo_sheet_is_held(w, worker, change):  # noqa: F811
    sheet = demo_sheet(w)
    if change is None:
        sheet = {}
    else:
        change(sheet[CALL])

    assert start_demo(worker, sheet) == []
    assert written(w) == (0, 0, 0, 0, 0)


# 등록 뒤에 바뀐 보행 자료


def register_demo_only(w, worker, monkeypatch):  # noqa: F811
    sheet = demo_sheet(w)
    resume = stop_before_hold(monkeypatch)
    start_demo(worker, sheet)
    resume()
    assert written(w) == (1, 0, 0, 0, 0)
    return sheet


@pytest.mark.parametrize("change", [
    lambda e: e["spots"][0].update(status="NO_ROUTE", walk_seconds=None),
    lambda e: e.update(walk_limit_seconds=60),
], ids=["경로 없음", "한도 축소"])
def test_a_registered_job_is_not_held_on_walking_that_no_longer_holds(w, worker, monkeypatch, change):  # noqa: F811
    sheet = register_demo_only(w, worker, monkeypatch)
    change(sheet[CALL])

    start_demo(worker, sheet)
    assert written(w) == (1, 0, 0, 0, 0)
    start_demo(worker, sheet)  # 다시 모아도 갈 수 없으므로 그대로다
    assert written(w) == (1, 0, 0, 0, 0)


def test_changed_walk_seconds_are_collected_again_before_the_hold(w, worker, monkeypatch):  # noqa: F811
    sheet = register_demo_only(w, worker, monkeypatch)
    sheet[CALL]["spots"][0]["walk_seconds"] = 150

    start_demo(worker, sheet)
    assert written(w) == (1, 0, 0, 0, 0)  # 옛 작업만 떼고 확보하지 않는다
    start_demo(worker, sheet)
    assert written(w)[:3] == (2, 1, 1)


def test_walking_that_changes_while_quoting_reserves_nothing(w, worker):  # noqa: F811
    answered = []

    async def walks(origin, places):
        answered.append(len(places))
        rows = await worker.sources.walks(origin, places)
        # 수집과 확보 전 대조까지는 같고, 저장 직전에만 사라진다
        return rows if len(answered) < 3 else [{**r, "status": "NO_ROUTE", "walk_seconds": None} for r in rows]

    asyncio.run(pipeline.start_solo(worker.connect, worker.given._replace(walks=walks)))

    assert len(answered) == 3 and written(w) == (1, 0, 0, 0, 0)
