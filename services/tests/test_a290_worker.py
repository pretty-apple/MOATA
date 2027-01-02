"""격리 전용(#290): 실제 worker_dispatch.run에서 A의 계산 → 근거를 다시 보는 등록·제안 → 동의 → 첫 기사 요청까지.

DB, 매칭, 견적, 확보, 복구 루프와 #400 traffic_source는 실제다. 대역은 도보, 교통 스냅샷과 구간 계산, 도착 시각, 시계뿐이다.
"""
import asyncio
import os
import uuid
from dataclasses import replace
from types import SimpleNamespace

import psycopg
import pytest
from test_dispatch_pipeline import answer, connect, recover  # noqa: F401
from test_dispatch_store import dsn, race, w  # noqa: F401
from test_matching_first_offer import IDS, WRITTEN, accept, assert_refused, counts, points, sources  # noqa: F401

import worker_dispatch
from dispatch import matching_port, pipeline, quoting, registration, search, supply
from dispatch import repository as repo
from dispatch.route_cost_supply import traffic_source
from fares import quotes
from matching import first_offer, proposals
from navigation.schemas import RouteOut

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
VERSION = "j17:t1"
OFFERED = (1, 1, 2, 1, 3, 0)  # counts: 작업, 제안, 일행, 예약, 회원 점유, 기사 요청
PROPOSED = [t for t in WRITTEN if t not in ("dispatch_jobs", "dispatch_quotes")] + ["dispatch_events", "call_events"]


class Traffic:
    """#400 어댑터에 넣는 시계(DB), 교통 스냅샷, 구간 계산."""

    def __init__(self, w, sources):  # noqa: F811
        self.w, self.sources, self.asked = w, sources, []
        self.use("t1")

    def use(self, snapshot_id):
        self.snapshot = snapshot_id and SimpleNamespace(id=snapshot_id, graph_version="j17")

    async def clock(self):
        return self.w.one("select clock_timestamp()")

    async def current(self):
        return self.snapshot

    async def calculate(self, req, snapshot):
        self.asked.append((req.origin.point_id, req.destination.point_id))
        row = self.sources.answer({"from": req.origin.point_id, "to": req.destination.point_id, "origin": {"lng": req.origin.lng},
                                   "destination": {"lng": req.destination.lng}})
        return RouteOut(status="OK", duration_seconds=row["duration_seconds"], distance_meters=row["distance_m"])

    def cost(self, limit="13:18:03"):
        return traffic_source(self.clock, self.w.at(limit), current=self.current, calculate=self.calculate)


async def estimate(pickup, candidates, depart_at):
    return []  # V1은 승차 지점에서 기다리고 있어 도착 시각을 묻지 않는다


@pytest.fixture
def traffic(w, sources):  # noqa: F811
    found = Traffic(w, sources)
    pipeline.configure_eta(estimate, found.cost().cost_version)
    return found


def offer(w, connect, traffic, kept=None, submit=None, limit="13:18:03"):  # noqa: F811
    """A의 계산 한 번과 실제 pipeline.offer. kept에 넘긴 입력과 근거를 남긴다."""
    async def send(*given, evidence):
        if kept is not None:
            kept.append((given, evidence))
        return await pipeline.offer(connect, *given, evidence=evidence)
    return first_offer.offer_guarded(connect, IDS, points(w), walks=traffic.sources.walks, cost=traffic.cost(limit), submit=submit or send)


def calculate(w, connect, traffic):  # noqa: F811
    """저장하지 않고 넘길 입력과 근거만 얻는다."""
    kept = []

    async def keep(*given, evidence):
        kept.append((given, evidence))
        return {"outcome": "APPLIED", "data": None, "error": None}
    asyncio.run(offer(w, connect, traffic, submit=keep))
    return kept[0]


def again(connect, given, evidence=None):  # noqa: F811
    return asyncio.run(pipeline.offer(connect, *given, evidence=evidence))


def adopt(w):  # noqa: F811
    """w.pid()가 이 작업의 제안을 찾게 한다."""
    w.j["request"]["job_id"] = w.one("select j.job_id from dispatch_jobs j join dispatch_context x using (job_id)")
    return w.pid()


def replies(done):
    assert done["outcome"] == "APPLIED", done
    return [(r["outcome"], r["error"]) for r in done["data"]["proposals"]]


def follow(monkeypatch, owner, name, effect):
    """owner.name이 끝난 바로 뒤에 effect(받은 연결)를 일으킨다."""
    real = getattr(owner, name)

    async def wrapped(conn, *args, **kw):
        done = await real(conn, *args, **kw)
        if (waiting := effect(conn)) is not None:
            await waiting
        return done
    monkeypatch.setattr(owner, name, wrapped)


def interrupt(w, connect, traffic, monkeypatch, limit="13:18:03"):  # noqa: F811
    """등록만 하고 매칭에서 끊긴 작업의 (입력, 근거)."""
    async def broken(*args):
        raise ConnectionError
    kept = []
    with monkeypatch.context() as patch:
        patch.setattr(matching_port, "find_matches", broken)
        with pytest.raises(ConnectionError):
            asyncio.run(offer(w, connect, traffic, kept, limit=limit))
    assert counts(w) == (1, 0, 0, 0, 0, 0)
    return kept[0]


def work(connect, stage, until, then=None):  # noqa: F811
    """실제 워커를 until이 참이 될 때까지 돌리고, then을 마친 뒤 몇 회차 더 돌려 되풀이가 없는지 본다."""
    async def wait(is_ready):
        while not is_ready():
            await asyncio.sleep(0.02)

    async def main():
        stop = asyncio.Event()
        task = asyncio.create_task(worker_dispatch.run(connect, stop, estimate=estimate, interval=0.01, first=stage))
        try:
            async with asyncio.timeout(20):
                await wait(until)
                if then:
                    await then(wait)
                await asyncio.sleep(0.2)
        finally:
            stop.set()
            await task
    asyncio.run(main())


def stage_of(w, traffic):  # noqa: F811
    return worker_dispatch.FirstOffer(IDS, points(w), walks=traffic.sources.walks, cost=traffic.cost())


# --- 실제 워커

def test_worker_offers_once_and_asks_a_driver_after_both_agree(w, connect, traffic, monkeypatch):  # noqa: F811
    offered, real, asked = [], pipeline.offer, []

    async def watched(connect, job_id, *given, evidence):
        offered.append((job_id, evidence.job_id))
        return await real(connect, job_id, *given, evidence=evidence)
    monkeypatch.setattr(pipeline, "offer", watched)

    async def agree(wait):
        pid = adopt(w)
        for clock, rep, is_last in (("13:04:20", "P2", False), ("13:04:25", "P3", True)):
            w.set(clock)
            asked.append(w.count("driver_requests"))
            done = await proposals.respond(w.member(rep), pid, "ACCEPTED", 1, uuid.uuid4(), "hash")
            assert done["is_all_accepted"] is is_last
            await asyncio.sleep(0.1)
        await wait(lambda: w.count("driver_requests"))
    stage = stage_of(w, traffic)
    work(connect, stage, lambda: w.count("proposals"), agree)
    assert asked == [0, 0] and stage.is_done and stage.held == {}
    (job_id, evidence_id), = offered
    assert job_id == evidence_id == w.one("select job_id from dispatch_jobs") and job_id.startswith("A290-")
    assert w.one("select request_body->>'route_cost_version' from dispatch_jobs") == VERSION
    assert counts(w) == (*OFFERED[:-1], 1) and w.sql("select proposal_id, attempt_no from driver_requests") == [(w.pid(), 1)]
    assert len(traffic.asked) == len(set(traffic.asked)) == 9
    assert supply.source is None


def test_worker_continues_an_interrupted_job_with_its_own_grounds(w, connect, traffic, monkeypatch):  # noqa: F811
    real, tried = matching_port.find_matches, []

    async def flaky(*args):
        tried.append(1)
        if len(tried) < 3:
            raise ConnectionError
        return await real(*args)
    monkeypatch.setattr(matching_port, "find_matches", flaky)
    work(connect, stage_of(w, traffic), lambda: w.count("proposals"))
    assert counts(w) == OFFERED and len(tried) == 3 and len(traffic.asked) == 9


def test_restarted_worker_leaves_the_job_until_it_ends(w, connect, traffic, monkeypatch):  # noqa: F811
    """근거는 앞 프로세스와 함께 사라졌다. 마감까지는 잇지도 새로 등록하지도 않고, 지나면 새 작업을 만든다."""
    first, _ = interrupt(w, connect, traffic, monkeypatch)
    before = len(traffic.asked)

    async def end(wait):
        assert counts(w) == (1, 0, 0, 0, 0, 0) and w.count("dispatch_quotes") == 0
        w.set("13:04:08")
        await wait(lambda: w.count("proposals"))
    work(connect, stage_of(w, traffic), lambda: len(traffic.asked) >= before + 18, end)
    assert counts(w) == (2, *OFFERED[1:])
    assert w.one("select job_id from dispatch_context") != first[0]


def test_worker_without_the_stage_makes_nothing(w, connect, traffic):  # noqa: F811
    work(connect, None, lambda: True)
    assert [w.count(t) for t in WRITTEN] == [0] * len(WRITTEN) and traffic.asked == []


# --- 기사를 찾지 못했을 때

def close_events(w, type):  # noqa: F811
    return sorted(e[2] for e in w.events(type) if type == "dispatch.failed" or e[4]["status"] == "CLOSED")


def agree_all(w, connect, traffic):  # noqa: F811
    assert replies(asyncio.run(offer(w, connect, traffic))) == [("APPLIED", None)]
    adopt(w)
    accept(w, "13:04:20", "P2")
    recover(connect)
    assert w.count("driver_requests") == 0
    accept(w, "13:04:25", "P3")


def test_no_driver_before_the_first_request_ends_each_call_once(w, connect, traffic):  # noqa: F811
    agree_all(w, connect, traffic)
    w.sql("update shifts set offline_at = %s, duty_status = 'OFFLINE' where shift_id = 'S-V1'", w.at("13:04:25"))
    for _ in range(3):
        recover(connect)
    assert w.sql("select status, close_reason from proposals") == [("CLOSED", "NO_DRIVER")]
    assert close_events(w, "proposal.updated") == IDS and w.count("driver_requests") == 0
    assert close_events(w, "dispatch.failed") == []  # 인계 전에는 매칭이 닫고 알린다
    assert w.statuses() == dict.fromkeys(IDS, "REQUESTED") and w.count("dispatch_member_holds") == 0


def test_no_driver_after_the_first_request_ends_each_call_once(w, connect, traffic):  # noqa: F811
    agree_all(w, connect, traffic)
    recover(connect)
    w.set("13:04:28")
    answer(w, connect, "DECLINED")
    for _ in range(3):
        recover(connect)
    assert w.sql("select status, close_reason from proposals") == [("CLOSED", "NO_DRIVER")]
    assert close_events(w, "dispatch.failed") == IDS and w.count("driver_requests") == 1
    assert close_events(w, "proposal.updated") == []  # 인계 후에는 배차가 닫고 알린다
    assert w.statuses() == dict.fromkeys(IDS, "REQUESTED") and w.count("dispatch_member_holds") == 0


# --- 저장 직전과 직후

SAVES = {"등록 직전": (search, "new_request"), "등록 직후": (registration, "register_open"),
         "제안 직전": (quotes, "make_quote"), "제안 직후": (pipeline, "PROPOSE")}
BREAKS = {"만료": (lambda w, traffic: w.set("13:04:07"), "EVIDENCE_EXPIRED"), "교체": (lambda w, traffic: traffic.use("t2"), "STALE_COST"),
          "누락": (lambda w, traffic: traffic.use(None), "STALE_COST")}


def assert_undone(w, done, save, error):  # noqa: F811
    if save.startswith("등록"):
        assert_refused(w, done, error)
        return
    assert replies(done) == [("REJECTED", error)]
    assert [w.count(t) for t in PROPOSED] == [0] * len(PROPOSED) and w.statuses() == dict.fromkeys(IDS, "REQUESTED")
    assert w.sql("select distinct dispatch_job_id from calls") == w.sql("select job_id from dispatch_jobs")


@pytest.mark.parametrize("save", SAVES)
@pytest.mark.parametrize("broken", BREAKS)
def test_grounds_lost_around_a_save_undo_it(w, connect, traffic, monkeypatch, save, broken):  # noqa: F811
    effect, error = BREAKS[broken]
    follow(monkeypatch, *SAVES[save], lambda conn: effect(w, traffic))
    assert_undone(w, asyncio.run(offer(w, connect, traffic)), save, error)


@pytest.mark.parametrize("save", ["등록 직전", "등록 직후", "제안 직전"])
def test_changed_original_undoes_the_save(w, connect, traffic, monkeypatch, save):  # noqa: F811
    """제안 직후에는 확보가 정책 줄을 잠그고 있어 남이 바꿀 수 없다."""
    follow(monkeypatch, *SAVES[save], lambda conn: w.sql("update dispatch_pickup_policy set revision = revision + 1 where zone_id = 'B'"))
    assert_undone(w, asyncio.run(offer(w, connect, traffic)), save, "EVIDENCE_CHANGED")


@pytest.mark.parametrize("save", ["등록 직후", "제안 직후"])
def test_only_the_exact_transition_is_kept(w, connect, traffic, monkeypatch, save):  # noqa: F811
    """같은 트랜잭션이 정해진 것보다 세대를 한 번 더 올렸다."""
    async def extra(conn):
        await conn.execute("update calls set dispatch_generation = dispatch_generation + 1 where call_id = 'C-1042'")
    follow(monkeypatch, *SAVES[save], extra)
    assert_undone(w, asyncio.run(offer(w, connect, traffic)), save, "EVIDENCE_CHANGED")


def test_deadline_passing_while_waiting_for_the_lock_saves_nothing(w, connect, traffic):  # noqa: F811
    done, = race(w, lambda c: offer(w, connect, traffic), meanwhile=lambda: w.set("13:04:07"))
    assert_refused(w, done, "EVIDENCE_EXPIRED")


LOCK_WAITERS = """select count(*) from pg_locks where locktype = 'advisory' and classid = 2 and objid = 1 and not granted
    and database = (select oid from pg_database where datname = current_database())"""
BEFORE_LOCK = {"등록": (search, "new_request"), "제안": (quoting, "quote_for")}  # 이것이 끝난 다음에 하는 일이 공통 잠금을 얻는 것이다


@pytest.mark.parametrize("stage", BEFORE_LOCK)
@pytest.mark.parametrize("broken", ["교체", "누락"])
def test_version_lost_while_waiting_for_the_lock_saves_nothing(w, connect, traffic, monkeypatch, stage, broken):  # noqa: F811
    """다른 연결이 공통 잠금을 쥐고, 저장하려는 쪽이 그 잠금을 기다리는 것을 본 뒤에 버전을 바꾸고 놓는다."""
    effect, error = BREAKS[broken]
    waited, tasks = [], []

    async def let_go(holder):
        try:
            async with asyncio.timeout(10):
                while not w.one(LOCK_WAITERS):
                    await asyncio.sleep(0.005)
            waited.append(traffic.snapshot.id)
            effect(w, traffic)
        finally:
            await holder.rollback()
            await holder.close()

    async def hold_lock(conn):
        holder = await psycopg.AsyncConnection.connect(w.dsn)
        await repo.lock(holder)
        tasks.append(asyncio.create_task(let_go(holder)))

    async def main():
        done = await offer(w, connect, traffic)
        await asyncio.gather(*tasks)
        return done
    follow(monkeypatch, *BEFORE_LOCK[stage], hold_lock)
    done = asyncio.run(main())
    assert waited == ["t1"]  # 기다리기 시작할 때까지는 계산한 버전 그대로였다
    assert_undone(w, done, stage, error)


# --- 작업 시간 5초보다 먼저 끝나는 기한

SAVED = {"등록 직후": {"dispatch_jobs"}, "제안 직후": set(PROPOSED) - {"driver_requests"}}  # 그 저장이 쓰는 표


def expire_inside(w, clock, seen):  # noqa: F811
    """저장한 것이 그 트랜잭션 안에서만 보일 때 (쓴 표, 작업 마감)을 seen에 남기고 시계를 옮긴다."""
    async def effect(conn):
        written = set()
        for table in ("dispatch_jobs", *PROPOSED):
            if (await repo.row(conn, f"select count(*) as n from {table}"))["n"] > w.count(table):
                written.add(table)
        seen.append((written, (await repo.row(conn, "select request_body->>'deadline' as at from dispatch_jobs"))["at"]))
        w.set(clock)
    return effect


def assert_nothing_proposed(w):  # noqa: F811
    assert [w.count(t) for t in PROPOSED] == [0] * len(PROPOSED)


@pytest.mark.parametrize("save", SAVED)
def test_cost_ending_first_undoes_the_save(w, connect, traffic, monkeypatch, save):  # noqa: F811
    """비용이 2초 남았다. 쓰기를 마치고 트랜잭션이 끝나기 전에 비용 기한 정각이 된다. 작업 5초(13:04:07)였다면 아직 유효하다."""
    kept, seen = [], []
    follow(monkeypatch, *SAVES[save], expire_inside(w, "13:04:04", seen))
    done = asyncio.run(offer(w, connect, traffic, kept, limit="13:04:04"))
    (given, evidence), = kept
    assert given[-1] == 2 and evidence.cost_until == w.at("13:04:04")
    assert seen == [(SAVED[save], w.z("13:04:04"))]
    assert_undone(w, done, save, "EVIDENCE_EXPIRED")
    assert_nothing_proposed(w)


@pytest.mark.parametrize("way", ["offer", "resume"])
@pytest.mark.parametrize("moment", ["재개 전", "제안 직후"])
def test_cost_ending_first_stops_an_interrupted_job(w, connect, traffic, monkeypatch, way, moment):  # noqa: F811
    given, evidence = interrupt(w, connect, traffic, monkeypatch, limit="13:04:04")
    assert evidence.cost_until == w.at("13:04:04") and w.one("select request_body->>'deadline' from dispatch_jobs") == w.z("13:04:04")
    seen = []
    if moment == "재개 전":
        w.set("13:04:04")
    else:
        follow(monkeypatch, *SAVES[moment], expire_inside(w, "13:04:04", seen))
    done = again(connect, given, evidence) if way == "offer" else resume(connect, {given[0]: evidence}).get(given[0])
    if moment == "제안 직후":
        assert seen == [(SAVED[moment], w.z("13:04:04"))]
        assert_undone(w, done, moment, "EVIDENCE_EXPIRED")
    elif way == "offer":
        assert (done["outcome"], done["error"]) == ("REJECTED", "EVIDENCE_EXPIRED")
    else:
        assert done is None  # 마감이 지난 작업은 고르지도 않는다
    assert counts(w) == (1, 0, 0, 0, 0, 0)
    assert_nothing_proposed(w)


def test_wait_limit_ending_first_undoes_the_registration(w, connect, traffic, monkeypatch):  # noqa: F811
    """한 호출의 대기 마감이 작업 5초(13:04:07)와 비용 기한보다 먼저다."""
    w.sql("update calls set wait_limit_at = %s where call_id = 'C-1042'", w.at("13:04:05"))
    kept, seen = [], []
    follow(monkeypatch, *SAVES["등록 직후"], expire_inside(w, "13:04:05", seen))
    done = asyncio.run(offer(w, connect, traffic, kept))
    (given, evidence), = kept
    assert given[-1] == 5 and evidence.cost_until > w.at("13:04:07")
    assert seen == [(SAVED["등록 직후"], w.z("13:04:05"))]
    assert_undone(w, done, "등록 직후", "EVIDENCE_EXPIRED")
    assert_nothing_proposed(w)


@pytest.mark.parametrize("is_seen", [True, False], ids=["읽기 직전", "읽은 직후"])
def test_review_job_ending_inside_the_cost_clock_undoes_the_proposal(w, connect, traffic, monkeypatch, is_seen):  # noqa: F811
    """제안을 쓴 뒤의 확인에서 #400이 시계를 읽는 순간 작업 기한 정각이 된다. 비용 기한은 아직 남았다.

    읽기 직전이면 #400이 그 시각을 보고, 읽은 직후면 #400은 지나기 전 시각을 받아 마지막 DB 시각만 안다.
    """
    kept, written, moved, real = [], [], [], traffic.clock

    async def arm(conn):
        written.append({t for t in PROPOSED if (await repo.row(conn, f"select count(*) as n from {t}"))["n"]})

    async def clock():
        before = await real()
        if not written or moved:
            return before
        moved.append(before)
        w.set("13:04:07")
        return await real() if is_seen else before
    monkeypatch.setattr(traffic, "clock", clock)
    follow(monkeypatch, *SAVES["제안 직후"], arm)
    done = asyncio.run(offer(w, connect, traffic, kept))
    (_, evidence), = kept
    assert written == [SAVED["제안 직후"]] and moved == [w.at("13:04:02")]  # 쓰기를 마칠 때까지 시간은 그대로였다
    assert w.one("select request_body->>'deadline' from dispatch_jobs") == w.z("13:04:07") and evidence.cost_until > w.at("13:04:07")
    assert_undone(w, done, "제안 직후", "EVIDENCE_EXPIRED")
    assert_nothing_proposed(w)


def test_check_that_fails_or_hangs_saves_nothing(w, connect, traffic, monkeypatch):  # noqa: F811
    monkeypatch.setattr(pipeline, "CHECK_SECONDS", 0.05)
    given, evidence = calculate(w, connect, traffic)

    async def broken(version, until):
        raise ConnectionError

    async def hung(version, until):
        await asyncio.sleep(5)
        return True
    for check in (broken, hung):
        assert_refused(w, again(connect, given, replace(evidence, check=check)), "EVIDENCE_UNKNOWN")
    assert replies(again(connect, given, evidence)) == [("APPLIED", None)]


def test_saved_deadline_does_not_pass_the_cost(w, connect, traffic):  # noqa: F811
    """계산한 뒤 1초가 흘러, 작업 시간 2초를 그대로 더하면 비용 기한(13:04:04.5)을 넘는다."""
    async def later(*given, evidence):
        assert given[-1] == 2 and evidence.cost_until == w.at("13:04:04.500000")
        w.set("13:04:03")
        return await pipeline.offer(connect, *given, evidence=evidence)
    assert replies(asyncio.run(offer(w, connect, traffic, submit=later, limit="13:04:04.500000"))) == [("APPLIED", None)]
    assert w.one("select request_body->>'deadline' from dispatch_jobs") == w.z("13:04:04")


# --- 근거 없는 작업, 재개, 재생

def test_grounds_must_belong_to_the_job(w, connect, traffic):  # noqa: F811
    given, evidence = calculate(w, connect, traffic)
    assert_refused(w, again(connect, given), "EVIDENCE_REQUIRED")
    for job_id, held in (("A290-other", evidence), ("J17", evidence), (given[0], replace(evidence, route_cost_version="j17:t2")),
                         (given[0], replace(evidence, call_ids=("C-1042",))), (given[0], object())):
        assert_refused(w, again(connect, (job_id, *given[1:]), held), "EVIDENCE_MISMATCH")


def resume(connect, evidence=None):  # noqa: F811
    return asyncio.run(pipeline.resume(connect, VERSION, evidence=evidence))[0]


def test_unfinished_job_waits_without_grounds(w, connect, traffic, monkeypatch):  # noqa: F811
    given, evidence = interrupt(w, connect, traffic, monkeypatch)
    before = w.sql("select * from calls order by call_id"), w.sql("select * from dispatch_jobs")
    assert again(connect, given)["error"] == "EVIDENCE_REQUIRED"
    assert resume(connect) == resume(connect, {"A290-other": evidence}) == {}
    assert before == (w.sql("select * from calls order by call_id"), w.sql("select * from dispatch_jobs")) and w.count("dispatch_quotes") == 0


@pytest.mark.parametrize("way", ["offer", "resume"])
def test_unfinished_job_continues_with_its_grounds(w, connect, traffic, monkeypatch, way):  # noqa: F811
    given, evidence = interrupt(w, connect, traffic, monkeypatch)
    done = again(connect, given, evidence) if way == "offer" else resume(connect, {given[0]: evidence})[given[0]]
    assert replies(done) == [("APPLIED", None)]
    assert resume(connect, {given[0]: evidence}) == {} and counts(w) == OFFERED


@pytest.mark.parametrize("way", ["offer", "resume"])
@pytest.mark.parametrize("broken", BREAKS)
def test_unfinished_job_does_not_continue_on_lost_grounds(w, connect, traffic, monkeypatch, way, broken):  # noqa: F811
    given, evidence = interrupt(w, connect, traffic, monkeypatch)
    effect, error = BREAKS[broken]
    effect(w, traffic)
    if way == "offer":
        assert again(connect, given, evidence)["error"] == error
    elif broken == "만료":
        assert resume(connect, {given[0]: evidence}) == {}  # 마감이 지난 작업은 고르지도 않는다
    else:
        assert resume(connect, {given[0]: evidence})[given[0]]["error"] == error
    assert counts(w) == (1, 0, 0, 0, 0, 0) and w.count("dispatch_quotes") == 0


def test_finished_job_is_replayed_from_what_was_saved(w, connect, traffic, monkeypatch):  # noqa: F811
    kept = []
    first = asyncio.run(offer(w, connect, traffic, kept))
    (given, evidence), = kept

    async def forbidden(*args, **kw):
        raise AssertionError("재생이 저장한 것 말고 다른 것을 물었다")
    for owner, name in ((quotes, "make_quote"), (matching_port, "find_matches"), (supply, "load"), (pipeline, "PROPOSE")):
        monkeypatch.setattr(owner, name, forbidden)
    monkeypatch.setattr(supply, "source", None)
    w.set("13:04:30")
    tables = [*WRITTEN, "dispatch_events", "call_events", "calls"]
    before = [w.sql(f"select * from {t} order by 1") for t in tables]
    for held in (None, evidence):
        done = again(connect, given, held)
        assert replies(done) == [("REPLAY", None)] and done["data"]["selection"] == first["data"]["selection"]
        assert done["data"]["proposals"][0]["data"]["proposal_id"] == first["data"]["proposals"][0]["data"]["proposal_id"]
    job_id, call_ids, places, costs, seconds = given
    assert again(connect, (job_id, call_ids, places, {**costs, "route_costs": []}, seconds))["error"] == "JOB_ID_REUSED"
    assert before == [w.sql(f"select * from {t} order by 1") for t in tables]


# --- 동시성

def test_two_calculations_at_once_make_one_offer(w, connect, traffic):  # noqa: F811
    first, second = race(w, lambda c: offer(w, connect, traffic), lambda c: offer(w, connect, traffic))
    assert replies(first) == [("APPLIED", None)]
    assert (second["outcome"], second["error"]) == ("REJECTED", "EVIDENCE_CHANGED")
    assert counts(w) == OFFERED


def test_same_job_at_once_is_saved_once(w, connect, traffic):  # noqa: F811
    given, evidence = calculate(w, connect, traffic)

    def send(c):
        return pipeline.offer(connect, *given, evidence=evidence)
    done = race(w, send, send)
    assert not any(isinstance(d, Exception) for d in done), done
    assert counts(w) == OFFERED
    assert replies(again(connect, given)) == [("REPLAY", None)]
