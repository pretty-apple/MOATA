"""배차 워커가 기다리는 동승 호출의 짝을 스스로 찾아 첫 제안부터 배정까지 잇는지 (#290). 대역은 도보·길찾기 답, 도착 시각, 시계뿐이다."""
import asyncio
import os
import uuid

import pytest
from test_dispatch_pipeline import IDS, answer, connect, recover, w  # noqa: F401
from test_dispatch_store import dsn  # noqa: F401
from test_dispatch_worker import run_worker

import worker_dispatch
from dispatch import pipeline, recovery
from dispatch.pool_offers import _targets, venue_offers
from matching import first_offer, proposals
from navigation import walking
from navigation.schemas import RouteOut

needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
NEW = "C-3001"


class Roads:
    """직선거리로 답하는 길찾기. during은 계산을 기다리는 동안 할 일이다."""

    def __init__(self):
        self.asked, self.status, self.during = 0, "OK", None
        self.is_cut = False  # 승차 지점에서 떠나는 길만 있고 하차지끼리는 길이 없다

    async def calculate(self, req, traffic):
        self.asked += 1
        if self.during:
            self.during()
        if self.status != "OK":
            return RouteOut(status=self.status)
        if self.is_cut and (req.origin.lat, req.origin.lng) != (37.5154, 127.0731):
            return RouteOut(status="NO_ROUTE")
        far = int(walking.meters((req.origin.lat, req.origin.lng), (req.destination.lat, req.destination.lng)))
        return RouteOut(status="OK", distance_meters=far, duration_seconds=far // 5)


async def walk(here, pickup):
    return {"status": "OK", "walk_seconds": 300, "polyline": None}


async def no_traffic():
    return None


def offers(w, connect, roads=None):  # noqa: F811
    return venue_offers(connect, "VENUE-1", w.j["request"]["route_cost_version"], find=walk, calculate=(roads or Roads()).calculate, current=no_traffic)


def step(run):
    return asyncio.run(run())


def respond(w, rep, decision="ACCEPTED"):  # noqa: F811
    return asyncio.run(proposals.respond(w.member(rep), w.pid(), decision, 1, uuid.uuid4(), "hash"))


def adopt(w):  # noqa: F811
    """w.pid()가 워커가 만든 작업의 제안을 찾게 한다."""
    w.j["request"]["job_id"] = w.one("select job_id from dispatch_context")


def newcomer(w):  # noqa: F811
    w.call(NEW, "PA-9", w.at("13:03:30"), w.at("13:18:30"), [("P2-new", 0)])


@needs_db
def test_waiting_calls_are_paired_offered_and_assigned(w, connect):  # noqa: F811
    async def estimate(pickup, candidates, depart_at):
        return [{**c, "pickup_point_id": pickup["pickup_point_id"], "status": "OK", "eta": w.z("13:08:00")} for c in candidates]
    rounds, run, version = [], offers(w, connect), w.j["request"]["route_cost_version"]

    async def waiting():
        rounds.append(await run())
        return rounds[-1]
    run_worker(connect, lambda: len(rounds) > 3, estimate=estimate, cost_version=version, waiting=waiting)
    assert w.count("dispatch_jobs") == w.count("proposals") == 1, rounds  # 회차를 되풀이해도 한 건이다
    assert w.sql("select call_id from offer_parties order by call_id") == [(i,) for i in IDS]
    adopt(w)

    pipeline.link_dispatch()  # 워커가 끝나며 끊은 연결을 API 프로세스처럼 다시 잇는다
    pipeline.configure_eta(estimate, version)
    w.set("13:04:20")
    respond(w, "P2")
    recover(connect)
    assert w.count("driver_requests") == 0  # 한쪽만 동의했다
    w.set("13:04:25")
    respond(w, "P3")
    recover(connect)
    recover(connect)
    assert w.count("driver_requests") == 1
    w.set("13:04:28")
    done = answer(w, connect)
    assert done["outcome"] == "APPLIED" and w.count("trips") == 1, done  # API 프로세스의 비용 버전과 같아야 확정된다


@needs_db
def test_a_call_without_a_partner_keeps_waiting(w, connect):  # noqa: F811
    w.sql("update calls set status = 'CANCELED' where call_id = %s", IDS[1])
    roads = Roads()
    assert step(offers(w, connect, roads)) == {}
    assert roads.asked == w.count("dispatch_jobs") == 0


@needs_db
def test_a_failed_pair_rests_and_is_tried_again(w, connect):  # noqa: F811
    roads = Roads()
    roads.status = "ERROR"
    run = offers(w, connect, roads)
    assert [d["outcome"] for d in step(run).values()] == ["REJECTED"]
    asked = roads.asked
    assert asked and step(run) == {} and roads.asked == asked  # 같은 짝을 회차마다 다시 계산하지 않는다
    roads.status = "OK"
    w.set("13:04:40")
    w.seen("V1", "13:04:40")
    step(run)
    assert w.count("proposals") == 1


@needs_db
def test_a_pair_is_offered_as_soon_as_the_first_car_is_seen(w, connect):  # noqa: F811
    """기사가 배차 대기를 막 켜서 아직 위치가 없다."""
    w.sql("update dispatch_presence set recorded_at = %s, received_at = %s", w.at("13:00:00"), w.at("13:00:00"))
    roads = Roads()
    run = offers(w, connect, roads)
    assert step(run) == {} and roads.asked == w.count("dispatch_jobs") == 0
    w.seen("V1", "13:04:00")
    step(run)
    assert w.count("proposals") == 1


@needs_db
@pytest.mark.parametrize("missing", ["차", "도로 답", "하차지 사이 길"])
def test_a_new_car_ends_the_rest_only_when_a_car_was_missing(w, connect, missing):  # noqa: F811
    async def estimate(pickup, candidates, depart_at):
        return [{**c, "pickup_point_id": pickup["pickup_point_id"], "status": "OK",
                 "eta": w.z("13:40:00" if c["vehicle_id"] == "V1" and missing == "차" else "13:08:00")} for c in candidates]
    pipeline.configure_eta(estimate, w.j["request"]["route_cost_version"])
    w.sql("update dispatch_presence set phase = 'NEARBY', zone_id = null, arrived_at = null")  # 승차장에서 기다리는 차는 도착 시각을 보지 않는다
    roads = Roads()
    roads.status = "ERROR" if missing == "도로 답" else "OK"
    if missing == "하차지 사이 길":
        roads.is_cut = True
    run = offers(w, connect, roads)
    step(run)
    asked = roads.asked
    assert asked and w.count("proposals") == 0
    w.set("13:04:12")  # 앞 작업의 마감은 지났고 30초는 아직이다
    w.driver("V9", seen="13:04:12")
    step(run)
    step(run)
    assert (w.count("proposals") == 1, roads.asked > asked) == ((True, True) if missing == "차" else (False, False))


@needs_db
def test_a_pair_left_without_a_car_by_another_party_is_offered_when_one_joins(w, connect):  # noqa: F811
    """한 대뿐인 차를 먼저 제안받은 일행이 쓴다."""
    run = offers(w, connect)
    step(run)
    assert w.count("proposals") == 1
    for n in (1, 2):
        w.call(f"C-400{n}", f"PA-G{n}", w.at(f"13:03:3{n}"), w.at(f"13:18:3{n}"), [(f"P{n + 1}-late{n}", 0)])
    step(run)
    assert w.count("proposals") == 1
    w.set("13:04:12")
    w.seen("V1", "13:04:12")
    w.driver("V9", seen="13:04:12")
    step(run)
    step(run)
    assert w.count("proposals") == 2


@needs_db
def test_another_partner_is_tried_after_a_failed_pair(w, connect):  # noqa: F811
    newcomer(w)
    roads, tried = Roads(), []
    roads.status = "ERROR"
    run = offers(w, connect, roads)
    for _ in range(3):
        tried.append(step(run))
    assert sum(len(done) for done in tried) == 3 and tried[-1] == {}  # 세 호출이 만드는 세 짝을 한 번씩만 본다
    assert w.count("dispatch_jobs") == 0


@needs_db
@pytest.mark.parametrize("change", [
    "update calls set version = version + 1 where call_id = 'C-1043'", "update calls set status = 'CANCELED' where call_id = 'C-1043'",
    "update dispatch_pickup_policy set revision = revision + 1"], ids=["조건 변경", "상대 취소", "승차 정책 변경"])
def test_a_change_while_routes_are_computed_saves_nothing(w, connect, change):  # noqa: F811
    roads = Roads()
    roads.during = lambda: w.sql(change) if roads.asked == 1 else None
    done = step(offers(w, connect, roads))
    assert [d["outcome"] for d in done.values()] == ["REJECTED"], done
    assert w.count("dispatch_jobs") == w.count("proposals") == 0


@needs_db
def test_released_calls_are_left_to_reregistration(w, connect):  # noqa: F811
    run = offers(w, connect)
    step(run)
    adopt(w)
    respond(w, "P2", "DECLINED")
    newcomer(w)

    async def main():
        async with connect() as conn:
            return await _targets(conn)
    assert asyncio.run(main()) == [NEW]


@needs_db
def test_a_released_call_is_not_taken_as_a_newcomers_partner(w, connect):  # noqa: F811
    step(offers(w, connect))
    adopt(w)
    respond(w, "P2", "DECLINED")
    newcomer(w)
    done = step(offers(w, connect))
    assert done == {} and w.count("dispatch_jobs") == 1, done  # 풀린 호출의 짝은 재등록 회차가 맡는다


@needs_db
def test_a_partner_behind_five_unreachable_calls_is_reached(w, connect):  # noqa: F811
    w.sql("update calls set status = 'CANCELED' where call_id = %s", IDS[1])
    for n in range(5):  # 대상보다 먼저 접수했고 어느 승차 지점에도 걸어갈 수 없다
        w.call(f"C-200{n}", f"PA-F{n}", w.at(f"13:00:0{n}"), w.at("13:18:00"), [(f"P2-far{n}", 0)])
        w.sql("update calls set origin = st_translate(origin::geometry, 0.00001, 0)::geography where call_id = %s", f"C-200{n}")
    home = w.one("select st_x(origin::geometry) from calls where call_id = %s", IDS[0])
    newcomer(w)

    async def find(here, pickup):
        if here["lng"] != home:
            return {"status": "NO_ROUTE", "walk_seconds": None, "polyline": None}
        return await walk(here, pickup)
    run = venue_offers(connect, "VENUE-1", w.j["request"]["route_cost_version"], find=find, calculate=Roads().calculate, current=no_traffic)
    for _ in range(3):
        step(run)
    assert w.sql("select call_id from offer_parties order by call_id") == [(IDS[0],), (NEW,)]


@needs_db
def test_a_target_released_before_its_turn_is_skipped(w, connect, monkeypatch):  # noqa: F811
    newcomer(w)
    save, declined = first_offer.offer_guarded, []

    async def then_decline(*args, **kw):
        done = await save(*args, **kw)
        if not declined:  # 첫 제안 뒤, 함께 읽은 다음 대상의 차례 전에 거절된다
            adopt(w)
            declined.append(await proposals.respond(w.member("P2"), w.pid(), "DECLINED", 1, uuid.uuid4(), "hash"))
        return done
    monkeypatch.setattr(first_offer, "offer_guarded", then_decline)
    done = step(offers(w, connect))
    assert list(done) == [IDS[0]] and w.count("dispatch_jobs") == 1, done


@needs_db
def test_a_call_released_while_walking_is_not_saved(w, connect):  # noqa: F811
    released = []

    async def find(here, pickup):
        if not released:  # 짝을 읽은 뒤 도보를 계산하는 사이 풀려 세대가 바뀐다
            released.append(w.sql("update calls set dispatch_generation = dispatch_generation + 1 where call_id = %s", IDS[1]))
        return await walk(here, pickup)
    run = venue_offers(connect, "VENUE-1", w.j["request"]["route_cost_version"], find=find, calculate=Roads().calculate, current=no_traffic)
    done = step(run)
    assert done[IDS[0]]["outcome"] == "REJECTED", done
    assert w.count("dispatch_jobs") == w.count("proposals") == 0


@needs_db
def test_a_lone_partner_is_looked_at_again_right_after_a_brief_failure(w, connect):  # noqa: F811
    failing = [True]

    async def find(here, pickup):
        return None if failing else await walk(here, pickup)
    run = venue_offers(connect, "VENUE-1", w.j["request"]["route_cost_version"], find=find, calculate=Roads().calculate, current=no_traffic)
    assert step(run) == {}
    failing.clear()
    step(run)
    assert w.count("proposals") == 1


@needs_db
def test_the_search_moves_on_even_when_rounds_are_slower_than_the_retry(w, connect, monkeypatch):  # noqa: F811
    w.sql("update calls set status = 'CANCELED' where call_id = %s", IDS[1])
    for n in range(10):  # 먼저 접수했고 어느 승차 지점에도 걸어갈 수 없다
        w.call(f"C-200{n}", f"PA-F{n}", w.at(f"13:00:0{n}"), w.at("13:18:00"), [(f"P2-far{n}", 0)])
        w.sql("update calls set origin = st_translate(origin::geometry, 0.00001, 0)::geography where call_id = %s", f"C-200{n}")
    home = w.one("select st_x(origin::geometry) from calls where call_id = %s", IDS[0])
    newcomer(w)

    async def find(here, pickup):
        if here["lng"] != home:
            return {"status": "NO_ROUTE", "walk_seconds": None, "polyline": None}
        return await walk(here, pickup)
    asked = pairs_asked(monkeypatch)
    run = venue_offers(connect, "VENUE-1", w.j["request"]["route_cost_version"], find=find, calculate=Roads().calculate, current=no_traffic)
    for clock in ("13:04:02", "13:04:33", "13:05:04", "13:05:35"):  # 회차 사이가 30초를 넘는다
        w.set(clock)
        w.seen("V1", clock)
        step(run)
    assert w.sql("select call_id from offer_parties order by call_id") == [(IDS[0],), (NEW,)]
    assert asked == [[IDS[0], NEW]]


@needs_db
def test_exactly_five_partners_are_read_again_without_waiting_after_a_brief_failure(w, connect):  # noqa: F811
    for n in range(4):
        w.call(f"C-200{n}", f"PA-X{n}", w.at(f"13:03:4{n}"), w.at("13:18:00"), [(f"P2-more{n}", 0)])
    failing = [True]

    async def find(here, pickup):
        return None if failing else await walk(here, pickup)
    run = venue_offers(connect, "VENUE-1", w.j["request"]["route_cost_version"], find=find, calculate=Roads().calculate, current=no_traffic)
    assert step(run) == {}
    failing.clear()
    step(run)  # 다 본 것을 확인하고 처음으로 돌아간다
    step(run)
    assert w.count("proposals") >= 1


def pairs_asked(monkeypatch, failing=(), error=None):
    """첫 제안 계산에 넘긴 짝을 모은다. failing의 호출이 든 짝은 후보 없음으로 끝나고, error가 있으면 예외로 끝난다."""
    save, asked = first_offer.offer_guarded, []

    async def offer(connect, call_ids, *args, **kw):  # noqa: F811
        asked.append(call_ids)
        if set(failing) & set(call_ids):
            if error:
                raise error
            return {"data": None, "error": "NO_CANDIDATE"}
        return await save(connect, call_ids, *args, **kw)
    monkeypatch.setattr(first_offer, "offer_guarded", offer)
    return asked


def only_the_first_call_searches(monkeypatch):
    """상대 쪽 차례에서 같은 짝이 잡히면 첫 호출이 뒤의 상대를 보는지 알 수 없다."""
    each = recovery.each

    async def first(after, limit):
        return [IDS[0]]
    monkeypatch.setattr(recovery, "each", lambda fetch, *args: each(first, *args))


def later_rounds(w, run, *clocks):  # noqa: F811
    for clock in clocks:  # 회차 사이가 30초를 넘어 쉬던 짝이 매번 풀린다
        w.set(clock)
        w.seen("V1", clock)
        step(run)


@needs_db
@pytest.mark.parametrize("error", [None, RuntimeError("route")], ids=["후보 없음", "계산 예외"])
def test_the_next_partner_is_tried_after_a_pair_that_keeps_failing(w, connect, monkeypatch, error):  # noqa: F811
    newcomer(w)
    only_the_first_call_searches(monkeypatch)
    asked = pairs_asked(monkeypatch, [IDS[1]], error)
    later_rounds(w, offers(w, connect), "13:04:02", "13:04:33")
    assert asked == [IDS, [IDS[0], NEW]]
    assert w.sql("select call_id from offer_parties order by call_id") == [(IDS[0],), (NEW,)]


@needs_db
def test_partners_are_looked_at_from_the_start_once_all_have_failed(w, connect, monkeypatch):  # noqa: F811
    newcomer(w)
    only_the_first_call_searches(monkeypatch)
    failing = [IDS[1], NEW]
    asked = pairs_asked(monkeypatch, failing)
    run = offers(w, connect)
    later_rounds(w, run, "13:04:02", "13:04:33", "13:05:04")  # B, C, 더 볼 상대 없음
    assert asked == [IDS, [IDS[0], NEW]]
    failing.remove(IDS[1])
    later_rounds(w, run, "13:05:35")
    assert w.sql("select call_id from offer_parties order by call_id") == [(i,) for i in IDS]


@pytest.mark.parametrize("venue, version, is_on", [(None, "MAP-2", False), (" ", "MAP-2", False), ("VENUE-1", " ", False), ("VENUE-1", "MAP-2", True)])
def test_worker_starts_first_offers_only_when_the_pool_venue_is_configured(monkeypatch, venue, version, is_on):
    monkeypatch.setenv("DISPATCH_SOLO_VENUE_ID", "VENUE-1")
    monkeypatch.setenv("DISPATCH_ROUTE_COST_VERSION", version)
    monkeypatch.delenv("DISPATCH_POOL_VENUE_ID", raising=False)
    if venue is not None:
        monkeypatch.setenv("DISPATCH_POOL_VENUE_ID", venue)
    assert (worker_dispatch.waiting_offers(None) is not None) == is_on
