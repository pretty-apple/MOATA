"""준비된 두 호출의 첫 제안. DB와 배차 엔진은 실제이고 도보·도로·비용 버전만 공급 대역이다."""
import asyncio
import os
import uuid
from datetime import timedelta

import pytest
from dispatch_world import DROPOFFS, J17
from psycopg import Rollback
from test_dispatch_pipeline import connect, recover  # noqa: F401
from test_dispatch_store import dsn, race, w  # noqa: F401

from dispatch import repository as repo
from dispatch import service, supply
from matching import first_offer, proposals

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
IDS = ["C-1042", "C-1043"]
OTHER_ORIGIN = 127.0735  # C-1043의 출발지. 두 호출의 도보를 출발지로 가린다
STOPS = {lng: f"STOP-{who[1]}" for who, (_, _, lng, _) in DROPOFFS.items()}
COSTS = {(c["from"], c["to"]): c for c in J17["request"]["route_costs"]}
WRITTEN = ("dispatch_jobs", "dispatch_quotes", "proposals", "offer_parties", "dispatch_context", "dispatch_member_holds", "reservations",
           "driver_requests", "outbox")


class Sources:
    """J17의 도보와 도로 비용. 하차 지점은 ID가 아니라 물어본 좌표로 찾는다. during은 도로 응답을 기다리는 동안 할 일이다."""

    def __init__(self, w, until="13:10:00"):  # noqa: F811
        self.w, self.until, self.version, self.during = w, w.at(until), "MAP-2", None
        self.change = self.walk_change = lambda rows: rows
        self.asked = []

    async def walks(self, origin, places):
        seconds = 180 if origin["lng"] == OTHER_ORIGIN else 240
        return self.walk_change([{"pickup_point_id": p["pickup_point_id"], "status": "OK", "walk_seconds": seconds, "source": "ROUTE"} for p in places])

    async def legs(self, queries, depart_at):
        self.asked.append([(q["from"], q["to"]) for q in queries])
        if self.during:
            self.during()
        return self.change([self.answer(q) for q in queries])

    def answer(self, q):
        start = q["from"] if q["from"].startswith("POINT") else STOPS[q["origin"]["lng"]]
        cost = COSTS[start, STOPS[q["destination"]["lng"]]]
        return {"from": q["from"], "to": q["to"], "status": "OK", "duration_seconds": cost["duration_seconds"], "distance_m": cost["distance_m"],
                "route_cost_version": "MAP-2", "valid_until": self.until}

    async def cost_version(self):
        return self.version

    async def is_current(self, version, until):
        return version == self.version and self.w.one("select clock_timestamp()") < until


@pytest.fixture
def sources(w, connect):  # noqa: F811
    w.sql("update calls set origin = %s where call_id = 'C-1043'", f"SRID=4326;POINT({OTHER_ORIGIN} 37.5154)")
    return Sources(w)


def points(w, **changes):  # noqa: F811
    return [{"zone_id": "B", "pickup_point_id": "POINT-01", "stop_seconds": 60, "cutoff_lead_seconds": 0, "blocked": [],
             "open": [(w.at("13:15:00"), w.at("13:16:00"))], "bays": [[(w.at("13:15:00"), w.at("13:17:00"))]], **changes}]


def start(w, connect, sources, job="J17", call_ids=IDS, at=None, **kw):  # noqa: F811
    given = {"walks": sources.walks, "legs": sources.legs, "cost_version": sources.cost_version, **kw}
    return first_offer.offer_first(connect, job, call_ids, at or points(w), **given)


def offer(*args, **kw):
    return asyncio.run(start(*args, **kw))


def counts(w):  # noqa: F811
    return tuple(w.count(t) for t in ("dispatch_jobs", "proposals", "offer_parties", "reservations", "dispatch_member_holds", "driver_requests"))


def assert_refused(w, done, error):  # noqa: F811
    assert (done["outcome"], done["error"]) == ("REJECTED", error), done
    assert [w.count(t) for t in WRITTEN] == [0] * len(WRITTEN)
    assert w.statuses() == dict.fromkeys(IDS, "REQUESTED") and w.count("calls", "dispatch_job_id is not null") == 0


def accept(w, clock, rep):  # noqa: F811
    w.set(clock)
    return asyncio.run(proposals.respond(w.member(rep), w.pid(), "ACCEPTED", 1, uuid.uuid4(), "hash"))


def test_offer_then_both_agree_then_one_request(w, connect, sources):  # noqa: F811
    done = offer(w, connect, sources)
    assert [r["outcome"] for r in done["data"]["proposals"]] == ["APPLIED"], done
    assert counts(w) == (1, 1, 2, 1, 3, 0)
    request = w.one("select request_body from dispatch_jobs")
    assert {c["call_id"]: [p["walk_seconds"] for p in c["pickup_candidates"]] for c in request["calls"]} == {"C-1042": [240], "C-1043": [180]}
    plan = w.one("select snapshot->'route_plan' from dispatch_context")
    assert [s["alight"] for s in plan["stops"]] == [["P1"], ["P2"], ["P3"]] and [leg["duration_seconds"] for leg in plan["legs"]] == [1080, 480, 240]
    asked, = sources.asked
    assert len(asked) == len(set(asked)) == 9

    assert accept(w, "13:04:20", "P2")["is_all_accepted"] is False
    recover(connect)
    assert w.count("driver_requests") == 0
    assert accept(w, "13:04:25", "P3")["is_all_accepted"] is True
    assert w.count("driver_requests") == 0  # 기사 요청은 복구가 이 제안을 지정해 넘길 때 생긴다
    recover(connect)
    recover(connect)
    assert w.sql("select proposal_id, attempt_no from driver_requests") == [(w.pid(), 1)]


def test_lists_changed_while_waiting_do_not_reach_the_offer(w, connect, sources):  # noqa: F811
    """도로 응답을 기다리는 동안 호출 목록이, 비용 버전을 기다리는 동안 이미 준 도로 응답이 바뀐다."""
    call_ids, answered = list(IDS), []
    sources.during = call_ids.pop
    sources.change = lambda rows: answered.extend(rows) or rows

    async def cost_version():
        for row in answered:
            row["duration_seconds"] = 1
        return sources.version
    done = offer(w, connect, sources, call_ids=call_ids, cost_version=cost_version)
    assert call_ids == IDS[:1] and {row["duration_seconds"] for row in answered} == {1}
    assert [r["outcome"] for r in done["data"]["proposals"]] == ["APPLIED"], done
    assert w.sql("select call_id from offer_parties order by call_id") == [(i,) for i in IDS]
    plan = w.one("select snapshot->'route_plan' from dispatch_context")
    assert [leg["duration_seconds"] for leg in plan["legs"]] == [1080, 480, 240]


def test_point_needs_a_shared_boarding_time(w, connect, sources, monkeypatch):  # noqa: F811
    """C-1043은 13:07:02, C-1042는 13:08:02부터 닿는다. 앞 구간의 마지막 초가 13:08:01이면 두 창은 13:08:02에서 닿기만 한다."""
    def split(last, **changes):
        return points(w, open=[(w.at("13:07:00"), w.at(last)), (w.at("13:08:02"), w.at("13:09:00"))],
                      bays=[[(w.at("13:07:00"), w.at("13:17:00"))]], **changes)
    touching = split("13:08:01")
    assert_refused(w, offer(w, connect, sources, at=touching), "NO_COMMON_POINT")
    assert sources.asked == []

    given = []

    async def record(*args):
        given.append(args)
        return {"outcome": "APPLIED"}
    monkeypatch.setattr(first_offer.pipeline, "offer", record)
    offer(w, connect, sources, at=touching + split("13:08:02", zone_id="A", pickup_point_id="POINT-02"))  # 1초가 겹치는 지점만 남는다
    (_, _, call_ids, places, _, _), = given
    assert call_ids == IDS
    assert {i: [(x["pickup_point_id"], x["boarding_window"]) for x in found] for i, found in places.items()} == {
        "C-1042": [("POINT-02", {"from": w.z("13:08:02"), "until": w.z("13:09:01")})],
        "C-1043": [("POINT-02", {"from": w.z("13:07:02"), "until": w.z("13:08:03")})]}
    assert {a for a, _ in sources.asked[0] if a.startswith("POINT")} == {"POINT-02"}


@pytest.mark.parametrize("other, outcome, error", [("J17", "REPLAY", None), ("J18", "REJECTED", "GROUP_CHANGED")], ids=["같은 작업", "다른 작업"])
def test_two_at_once_make_one_offer(w, connect, sources, other, outcome, error):  # noqa: F811
    first, second = race(w, lambda c: start(w, connect, sources), lambda c: start(w, connect, sources, job=other))
    assert [r["outcome"] for r in first["data"]["proposals"]] == ["APPLIED"], first
    assert (second["outcome"], second["error"]) == (outcome, error), second
    assert counts(w) == (1, 1, 2, 1, 3, 0)


def test_registered_job_is_not_resumed(w, connect, sources):  # noqa: F811
    offer(w, connect, sources)
    before = counts(w)
    assert offer(w, connect, sources)["error"] == "JOB_ALREADY_REGISTERED"
    assert counts(w) == before and len(sources.asked) == 1


def swap(row):
    return {**row, "from": row["to"], "to": row["from"]}


@pytest.mark.parametrize("change, error", [
    (lambda rows: rows[1:], "COST_MISMATCH"),
    (lambda rows: [swap(rows[0]), *rows[1:]], "COST_MISMATCH"),
    (lambda rows: [*rows[:-1], swap(rows[-1])], "COST_MISMATCH"),
    (lambda rows: [*rows, rows[0]], "COST_MISMATCH"),
    (lambda rows: None, "COST_MISMATCH"),
    (lambda rows: [{**rows[0], "status": "TIMEOUT"}, *rows[1:]], "COST_MISSING"),
    (lambda rows: [{**rows[0], "route_cost_version": "MAP-1"}, *rows[1:]], "COST_MIXED_VERSION"),
    (lambda rows: [{**r, "route_cost_version": "MAP-9"} for r in rows], "COST_VERSION_MISMATCH"),
], ids=["누락", "승차 방향 뒤집힘", "하차 방향 뒤집힘", "중복", "답 없음", "시간 초과", "버전 섞임", "다른 버전"])
def test_wrong_leg_answers_write_nothing(w, connect, sources, change, error):  # noqa: F811
    sources.change = change
    assert_refused(w, offer(w, connect, sources), error)


@pytest.mark.parametrize("version, error", [("MAP-9", "COST_VERSION_MISMATCH"), (None, "COST_VERSION_UNKNOWN")])
def test_cost_version_must_be_current(w, connect, sources, version, error):  # noqa: F811
    sources.version = version
    assert_refused(w, offer(w, connect, sources), error)


def test_arrival_source_must_use_the_same_version(w, connect, sources, monkeypatch):  # noqa: F811
    monkeypatch.setattr(supply, "source", (supply.source[0], "MAP-9"))
    assert_refused(w, offer(w, connect, sources), "COST_VERSION_MISMATCH")


@pytest.mark.parametrize("left", [timedelta(seconds=-1), timedelta(0), timedelta(milliseconds=500)], ids=["지남", "정각", "1초 미만"])
def test_shortest_expiry_is_read_after_the_answers(w, connect, sources, left):  # noqa: F811
    """물을 때는 모두 유효했지만 답을 기다리는 사이 한 구간의 기한이 지났다."""
    now = "13:04:10"
    sources.during = lambda: w.set(now)
    sources.change = lambda rows: [*rows[:-1], {**rows[-1], "valid_until": w.at(now) + left}]
    assert_refused(w, offer(w, connect, sources), "COST_STALE")


def test_expiry_during_the_last_read_writes_nothing(w, connect, sources, monkeypatch):  # noqa: F811
    """답을 다 받았을 때는 유효했지만, 마지막 재조회의 끝 조회가 돌아오는 순간 기한 정각이 된다."""
    until = "13:04:10"
    sources.until = w.at(until)
    read, real_offer = first_offer.repo.rows, first_offer.pipeline.offer
    moved, given = [], []

    async def rows(conn, query, *values):
        found = await read(conn, query, *values)
        if sources.asked and not moved and "join dispatch_pickup_policy" in query:  # 도로 비용을 물은 뒤의 조회가 마지막 재조회다
            w.set(until)
            moved.append(until)
        return found

    async def record(*args):
        given.append(args)
        return await real_offer(*args)
    monkeypatch.setattr(first_offer.repo, "rows", rows)
    monkeypatch.setattr(first_offer.pipeline, "offer", record)
    done = offer(w, connect, sources)
    assert moved == [until] and given == []
    assert_refused(w, done, "COST_STALE")


def test_job_time_follows_the_shortest_expiry(w, connect, sources, monkeypatch):  # noqa: F811
    given = []

    async def record(*args):
        given.append(args)
        return {"outcome": "APPLIED"}
    monkeypatch.setattr(first_offer.pipeline, "offer", record)
    for until in ("13:04:03", "13:04:30"):
        sources.until = w.at(until)
        offer(w, connect, sources)
    assert [args[-1] for args in given] == [1, 5]


@pytest.mark.parametrize("change, error", [
    (lambda rows: [], "WALK_MISMATCH"),
    (lambda rows: [{**r, "walk_seconds": None} for r in rows], "WALK_INVALID"),
    (lambda rows: [{**r, "source": None} for r in rows], "WALK_INVALID"),
    (lambda rows: [{**r, "source": "ESTIMATE"} for r in rows], "WALK_ESTIMATE_NOT_ALLOWED"),
    (lambda rows: [{**r, "status": "NO_ROUTE", "walk_seconds": None} for r in rows], "NO_COMMON_POINT"),
], ids=["누락", "초 없음", "출처 없음", "추정", "길 없음"])
def test_walks_are_never_made_up(w, connect, sources, change, error):  # noqa: F811
    sources.walk_change = change
    assert_refused(w, offer(w, connect, sources), error)
    assert sources.asked == []


def test_estimated_walk_only_when_asked_for_a_demo(w, connect, sources):  # noqa: F811
    sources.walk_change = lambda rows: [{**r, "source": "ESTIMATE"} for r in rows]
    assert offer(w, connect, sources, demo=True)["outcome"] == "APPLIED"
    assert w.count("proposals") == 1


def no_route(is_from_pickup):
    """승차 지점에서 나가는 길이나 하차 지점 사이의 길 가운데 가장 긴 하나가 없다."""
    def change(rows):
        lost = max((r for r in rows if r["from"].startswith("POINT") is is_from_pickup), key=lambda r: r["duration_seconds"])
        return [{**r, "status": "NO_ROUTE", "duration_seconds": None, "distance_m": None} if r is lost else r for r in rows]
    return change


def test_no_route_between_dropoffs_drops_only_that_direction(w, connect, sources):  # noqa: F811
    sources.change = no_route(False)
    assert offer(w, connect, sources)["outcome"] == "APPLIED"
    assert w.count("proposals") == 1 and len(w.one("select request_body->'route_costs' from dispatch_jobs")) == 8


def test_no_route_from_the_pickup_writes_nothing(w, connect, sources):  # noqa: F811
    sources.change = no_route(True)
    assert_refused(w, offer(w, connect, sources), "NO_ROUTE")


@pytest.mark.parametrize("change", [
    "update calls set origin = 'SRID=4326;POINT(127.08 37.51)' where call_id = 'C-1042'",
    "update calls set dispatch_generation = dispatch_generation + 1 where call_id = 'C-1043'",
    "update call_conditions set detour_limit = 5 where call_id = 'C-1042'",
    "update party_members set dropoff = 'SRID=4326;POINT(126.9794 37.5665)' where participant_id = 'P1'",
    "update dispatch_pickup_policy set stop_seconds = 90 where zone_id = 'B'"], ids=["출발지", "작업 세대", "조건", "하차 위치", "지점 정책"])
def test_input_changed_while_waiting_writes_nothing(w, connect, sources, change):  # noqa: F811
    sources.during = lambda: w.sql(change)
    assert_refused(w, offer(w, connect, sources), "INPUT_CHANGED")


@pytest.mark.parametrize("source, error", [("walks", "WALK_MISSING"), ("legs", "COST_MISSING"), ("cost_version", "COST_VERSION_MISSING")])
def test_unconnected_source_writes_nothing(w, connect, sources, source, error):  # noqa: F811
    assert_refused(w, offer(w, connect, sources, **{source: None}), error)


def test_only_two_waiting_pool_calls(w, connect, sources):  # noqa: F811
    assert_refused(w, offer(w, connect, sources, call_ids=IDS[:1] * 2), "CALL_PAIR_REQUIRED")
    w.sql("update calls set mode = 'PARTY_ONLY' where call_id = 'C-1042'")
    assert_refused(w, offer(w, connect, sources), "CALL_NOT_WAITING")
    assert sources.asked == []


# --- 검증용 진입점. 저장 단계(B)는 아래 대역이고, 근거를 읽고 되돌리는 DB는 실제다

class Guarded:
    """B의 저장 단계 대역. 배차 잠금 안에서 세대를 올리는 쓰기 하나를 하고, 그 직전과 직후에 근거를 본다. 어긋나면 되돌린다."""

    def __init__(self, connect):  # noqa: F811
        self.connect, self.given = connect, []
        self.before = self.after = lambda: None

    async def __call__(self, job_id, call_ids, places, costs, seconds, *, evidence):
        self.given.append((job_id, call_ids, places, costs, seconds, evidence))
        moved = {**evidence.basis, "calls": [{**c, "dispatch_generation": c["dispatch_generation"] + 1} for c in evidence.basis["calls"]]}
        async with self.connect() as conn:
            async with conn.transaction() as tx:
                await repo.lock(conn)
                self.before()
                if error := await self.find_error(conn, evidence, evidence.basis):
                    raise Rollback(tx)
                await conn.execute("update calls set dispatch_generation = dispatch_generation + 1 where call_id = any(%s)", (call_ids,))
                self.after()
                if error := await self.find_error(conn, evidence, moved):
                    raise Rollback(tx)
        return service.rejected(error) if error else service.result("APPLIED")

    async def find_error(self, conn, evidence, expected):
        if await evidence.read(conn) != expected:
            return "CHANGED"
        if await repo.clock(conn) >= evidence.cost_until:
            return "EXPIRED"
        return None if await evidence.is_current() else "STALE"


@pytest.fixture
def guarded(connect):  # noqa: F811
    return Guarded(connect)


def offer_guarded(w, connect, sources, submit, call_ids=IDS, **kw):  # noqa: F811
    return asyncio.run(first_offer.offer_guarded(connect, call_ids, points(w), walks=sources.walks, **{"cost": sources, "submit": submit, **kw}))


def generations(w):  # noqa: F811
    return [n for n, in w.sql("select dispatch_generation from calls order by call_id")]


def test_each_calculation_submits_once_with_its_own_grounds(w, connect, sources, guarded):  # noqa: F811
    sources.change = lambda rows: [*rows[:-1], {**rows[-1], "valid_until": w.at("13:06:00")}]
    started = generations(w)
    assert offer_guarded(w, connect, sources, guarded, call_ids=IDS[::-1])["outcome"] == "APPLIED"
    assert offer_guarded(w, connect, sources, guarded)["outcome"] == "APPLIED"
    assert generations(w) == [n + 2 for n in started] and len(sources.asked) == 2
    first, second = guarded.given
    assert first[0] != second[0]
    for job_id, call_ids, places, costs, seconds, evidence in guarded.given:
        assert uuid.UUID(job_id.removeprefix("A290-")).version == 4 and job_id.startswith("A290-")
        assert (evidence.job_id, list(evidence.call_ids), call_ids, list(places)) == (job_id, IDS, IDS, IDS)
        assert (evidence.route_cost_version, evidence.cost_until, seconds) == (costs["route_cost_version"], w.at("13:06:00"), 5)
        assert [c["call_id"] for c in evidence.basis["calls"]] == IDS and [p["participant_id"] for p in evidence.basis["people"]] == ["P1", "P2", "P3"]
        assert [z["pickup_point_id"] for z in evidence.basis["zones"]] == list(evidence.point_ids) == ["POINT-01"]
        assert "127.0" not in repr(evidence) and "M-P1" not in repr(evidence)
    assert [w.count(t) for t in WRITTEN] == [0] * len(WRITTEN)  # A는 저장하지 않는다


@pytest.mark.parametrize("moment", ["before", "after"])
@pytest.mark.parametrize("clock, error", [("13:05:59", None), ("13:05:59.999999", None), ("13:06:00", "EXPIRED"), ("13:06:01", "EXPIRED")])
def test_grounds_end_exactly_at_the_cost_deadline(w, connect, sources, guarded, moment, clock, error):  # noqa: F811
    sources.until = w.at("13:06:00")
    setattr(guarded, moment, lambda: w.set(clock))
    started = generations(w)
    assert offer_guarded(w, connect, sources, guarded)["error"] == error
    assert generations(w) == [n + (error is None) for n in started] and len(guarded.given) == 1


@pytest.mark.parametrize("moment", ["before", "after"])
@pytest.mark.parametrize("version", ["MAP-3", None], ids=["교체", "누락"])
def test_replaced_cost_version_undoes_the_write(w, connect, sources, guarded, moment, version):  # noqa: F811
    setattr(guarded, moment, lambda: setattr(sources, "version", version))
    started = generations(w)
    assert offer_guarded(w, connect, sources, guarded)["error"] == "STALE"
    assert generations(w) == started


@pytest.mark.parametrize("change", [
    "update calls set origin = 'SRID=4326;POINT(127.08 37.51)' where call_id = 'C-1042'",
    "update calls set agreed_cap = 1000 where call_id = 'C-1043'",
    "update calls set wait_limit_at = wait_limit_at - interval '1 second' where call_id = 'C-1043'",
    "update call_conditions set detour_limit = 5 where call_id = 'C-1042'",
    "update party_members set pool_consent_at = null where participant_id = 'P1'",
    "update members set phone_verified = false where member_id = 'M-P3'",
    "update dispatch_pickup_policy set revision = revision + 1 where zone_id = 'B'"],
    ids=["출발지", "동의 상한", "대기 마감", "조건", "동승 동의", "회원", "지점 정책"])
def test_changed_original_is_seen_before_the_write(w, connect, sources, guarded, change):  # noqa: F811
    guarded.before = lambda: w.sql(change)
    started = generations(w)
    assert offer_guarded(w, connect, sources, guarded)["error"] == "CHANGED"
    assert generations(w) == started


def test_change_while_preparing_is_seen_even_if_the_offer_does_not_look(w, connect, sources, guarded):  # noqa: F811
    """준비 단계가 대조하지 않는 칸도 계산을 시작하기 전의 원본과 견준다."""
    sources.during = lambda: w.sql("update calls set agreed_cap = 1000 where call_id = 'C-1042'")
    assert offer_guarded(w, connect, sources, guarded)["error"] == "CHANGED"


@pytest.mark.parametrize("back, error, walked", [
    ("제출 직전", "INPUT_CHANGED", []), ("도로 응답 중", None, [{"C-1042": [240], "C-1043": [180]}])], ids=["제출 직전", "도로 응답 중"])
def test_review_walks_use_the_origin_in_the_grounds(w, connect, sources, guarded, monkeypatch, back, error, walked):  # noqa: F811
    """원본을 처음 읽은 직후 다른 연결이 C-1043의 출발지를 옮겼다가 제출 전에 되돌린다. 옮긴 곳의 도보(240초)는 넘기지 않는다.

    출발지만 바꾸고 호출의 버전은 건드리지 않는다. 버전도 그대로라 저장 단계의 대조로는 옮겼던 것을 알 수 없다.
    """
    (origin, version), = w.sql("select origin::text, version from calls where call_id = 'C-1043'")
    read, walk, check = first_offer._read_basis, sources.walks, sources.is_current
    moved, asked = [], []

    def move(to):
        w.sql("update calls set origin = %s where call_id = 'C-1043'", to)
        moved.append(to)

    async def read_basis(*args):
        found = await read(*args)
        if not moved:
            move("SRID=4326;POINT(127.08 37.51)")
        return found

    async def walks(at, places):
        asked.append(at["lng"])
        return await walk(at, places)

    async def is_current(*args):  # 준비를 마친 뒤, 제출하기 전에 처음 불린다
        if len(moved) == 1:
            move(origin)
        return await check(*args)
    monkeypatch.setattr(first_offer, "_read_basis", read_basis)
    sources.walks, sources.is_current = walks, is_current
    if back == "도로 응답 중":
        sources.during = lambda: move(origin)
    started = generations(w)
    done = offer_guarded(w, connect, sources, guarded)
    assert [{i: [p["walk_seconds"] for p in found] for i, found in given[2].items()} for given in guarded.given] == walked
    assert asked[1] == OTHER_ORIGIN and 127.08 not in asked and len(asked) == 2
    assert done["error"] == error and generations(w) == [n + (error is None) for n in started]
    assert w.one("select version from calls where call_id = 'C-1043'") == version


def test_unused_point_does_not_spoil_the_grounds(w, connect, sources, guarded):  # noqa: F811
    """함께 탈 수 없어 빠진 지점(A 구역)의 변경은 이 제안과 상관없다."""
    late = points(w, zone_id="A", pickup_point_id="POINT-02", open=[(w.at("13:04:03"), w.at("13:04:04"))])
    guarded.before = lambda: w.sql("update dispatch_pickup_policy set revision = revision + 1 where zone_id = 'A'")
    done = asyncio.run(first_offer.offer_guarded(connect, IDS, points(w) + late, walks=sources.walks, cost=sources, submit=guarded))
    assert done["outcome"] == "APPLIED" and guarded.given[0][-1].point_ids == ("POINT-01",)


def test_missing_or_failing_check_never_submits(w, connect, sources, guarded):  # noqa: F811
    async def broken(version, until):
        raise ConnectionError

    async def refused(version, until):
        return False

    class Cost:
        legs, cost_version, is_current = sources.legs, sources.cost_version, None
    for check, error in ((None, "COST_CHECK_MISSING"), (broken, "COST_CHECK_FAILED"), (refused, "COST_STALE")):
        Cost.is_current = staticmethod(check) if check else None
        assert_refused(w, offer_guarded(w, connect, sources, guarded, cost=Cost), error)
    assert_refused(w, offer_guarded(w, connect, sources, None), "SUBMIT_MISSING")
    assert guarded.given == []


def test_failed_submit_is_not_repeated(w, connect, sources):  # noqa: F811
    asked = []

    async def submit(job_id, *given, evidence):
        asked.append(job_id)
        raise ConnectionError
    with pytest.raises(ConnectionError):
        offer_guarded(w, connect, sources, submit)
    assert len(asked) == 1


@pytest.mark.parametrize("version, error", [("MAP-2", None), ("MAP-9", "COST_VERSION_MISMATCH"), (None, "ROUTE_COST_UNKNOWN"),
                                            (ConnectionError(), "ROUTE_COST_UNKNOWN")], ids=["같음", "다름", "모름", "오류"])
def test_arrival_version_may_be_a_function(w, connect, sources, guarded, monkeypatch, version, error):  # noqa: F811
    async def current():
        if isinstance(version, Exception):
            raise version
        return version
    monkeypatch.setattr(supply, "source", (supply.source[0], current))
    assert offer_guarded(w, connect, sources, guarded)["error"] == error
    assert len(guarded.given) == (error is None)
