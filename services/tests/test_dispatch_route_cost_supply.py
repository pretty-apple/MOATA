"""#288 길찾기의 방향별 비용을 배차 입력 모양으로 바꾸기. 공급자와 교통 스냅샷·경로 계산은 대역이다."""
import asyncio
import copy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from test_nav_engine import BLOCK, VIA, VIA_WAYS, at, block, build  # noqa: F401
from test_navigation import jam, use_map  # noqa: F401

from dispatch import planning, route_cost_supply
from dispatch.route_cost_supply import current_traffic, legs_source, route_supply, traffic_source
from navigation import service as navigation
from navigation.schemas import RouteOut

NOW = datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)
P, D = {"lat": 37.1, "lng": 127.1}, {"lat": 37.2, "lng": 127.2}
QUERIES = [{"from": "P1", "to": "S1", "origin": P, "destination": D}, {"from": "P2", "to": "S1", "origin": D, "destination": D}]


def rows(queries=QUERIES, depart_at=NOW, **changes):
    return [{"from": q["from"], "to": q["to"], "origin": dict(q["origin"]), "destination": dict(q["destination"]), "depart_at": depart_at,
             "status": "OK", "distance_meters": 5200, "duration_seconds": 900, "route_cost_version": "V1",
             "issued_at": NOW - timedelta(seconds=5), "valid_until": NOW + timedelta(minutes=2)} | changes for q in queries]


def ask(answer=None, current="V1", queries=QUERIES, at=NOW):
    async def supply(asked, depart_at):
        if isinstance(answer, Exception):
            raise answer
        return rows(asked, depart_at) if answer is None else answer

    async def cost_version():
        if isinstance(current, Exception):
            raise current
        return current

    async def clock():
        if isinstance(at, Exception):
            raise at
        return at
    return asyncio.run(legs_source(supply, cost_version, clock)(queries, NOW))


def held(reason, **kw):
    with pytest.raises(planning.CostsUnavailable) as e:
        ask(**kw)
    assert str(e.value) == reason


def one_bad(**changes):
    return rows()[:1] + rows(QUERIES[1:], **changes)


def test_supplied_legs_become_the_answers_the_planner_already_takes():
    got = ask()
    assert got[0] == {"from": "P1", "to": "S1", "status": "OK", "distance_m": 5200, "duration_seconds": 900, "route_cost_version": "V1",
                      "valid_until": NOW + timedelta(minutes=2)}
    built = planning.build_costs([("P1", "S1"), ("P2", "S1")], got, {"ptc": "S1"}, NOW)
    assert built["route_cost_version"] == "V1" and len(built["route_costs"]) == 2


def test_no_route_is_an_answer_not_a_failure():
    got = ask(answer=one_bad(status="NO_ROUTE", distance_meters=None, duration_seconds=None))
    assert [a["status"] for a in got] == ["OK", "NO_ROUTE"]
    assert len(planning.build_costs([("P1", "S1"), ("P2", "S1")], got, {"ptc": "S1"}, NOW)["route_costs"]) == 1


def test_each_leg_keeps_its_own_expiry_so_the_shortest_one_rules():
    got = ask(answer=one_bad(valid_until=NOW + timedelta(seconds=30)))
    assert min(a["valid_until"] for a in got) == NOW + timedelta(seconds=30)


@pytest.mark.parametrize("answer, reason", [
    (RuntimeError(), "SUPPLY_FAILED"), (TimeoutError(), "SUPPLY_FAILED"), (None.__class__, "INVALID"), ([1, 2], "INVALID"),
    (rows()[:1], "MISSING"), ([], "MISSING"), (rows() + rows()[:1], "DUPLICATE"),
    (rows() + rows([{"from": "S1", "to": "P1", "origin": D, "destination": P}]), "UNASKED"),
    (one_bad(origin={"lat": 37.2, "lng": 127.3}), "MISMATCH"), (one_bad(destination=P), "MISMATCH"),
    (one_bad(depart_at=NOW + timedelta(seconds=1)), "MISMATCH"), (one_bad(depart_at=None), "MISMATCH"),
    (one_bad(status="TIMEOUT"), "SUPPLY_FAILED"), (one_bad(status="ERROR"), "SUPPLY_FAILED"), (one_bad(status="DONE"), "INVALID"),
    (one_bad(distance_meters=None), "INVALID"), (one_bad(distance_meters=-1), "INVALID"), (one_bad(distance_meters=5200.0), "INVALID"),
    (one_bad(duration_seconds=True), "INVALID"),
    (one_bad(issued_at=None), "STALE"), (one_bad(valid_until=None), "STALE"), (one_bad(valid_until=NOW), "STALE"),
    (one_bad(valid_until=(NOW + timedelta(minutes=2)).replace(tzinfo=None)), "STALE"),
    (one_bad(issued_at=NOW + timedelta(minutes=2)), "STALE"),
    (one_bad(route_cost_version="V2"), "MIXED_VERSION"), (one_bad(route_cost_version=" "), "INVALID"),
])
def test_an_untrustworthy_supply_is_held_back(answer, reason):
    held(reason, answer={} if answer is None.__class__ else answer)


@pytest.mark.parametrize("current, reason", [
    ("V2", "VERSION_MISMATCH"), (None, "VERSION_UNKNOWN"), ("", "VERSION_UNKNOWN"), (RuntimeError(), "VERSION_UNKNOWN"),
], ids=["다른 버전", "없음", "빈값", "조회 실패"])
def test_the_version_must_still_be_current(current, reason):
    held(reason, current=current)


def test_a_supplier_cannot_change_what_was_asked():
    queries = copy.deepcopy(QUERIES)

    async def supply(asked, depart_at):
        asked[0]["origin"]["lat"] = 0.0
        return rows(asked, depart_at)

    async def cost_version():
        return "V1"
    async def clock():
        return NOW
    with pytest.raises(planning.CostsUnavailable):
        asyncio.run(legs_source(supply, cost_version, clock)(queries, NOW))
    assert queries == QUERIES


@pytest.mark.parametrize("supply, cost_version, clock", [(None, len, len), (len, None, len), (len, len, None)])
def test_without_a_supplier_there_is_no_source(supply, cost_version, clock):
    assert legs_source(supply, cost_version, clock) is None


def test_a_cost_issued_after_it_was_received_is_held_back():
    late = one_bad(issued_at=NOW + timedelta(minutes=1))
    held("STALE", answer=late)
    assert len(ask(answer=late, at=NOW + timedelta(minutes=1))) == 2  # 출발 뒤에 발급돼도 받은 시각 안이면 된다


def test_a_cost_that_ended_while_waiting_is_held_back():
    held("STALE", at=NOW + timedelta(minutes=2))


@pytest.mark.parametrize("at", [RuntimeError(), None, NOW.replace(tzinfo=None)], ids=["조회 실패", "없음", "시간대 없음"])
def test_without_a_trusted_time_nothing_is_accepted(at):
    held("CLOCK_UNKNOWN", at=at)


class IssuedRoute(RouteOut):
    """길찾기가 발급 근거를 붙였을 때의 모양. 지금 RouteOut에는 없다."""
    route_cost_version: str
    issued_at: datetime
    valid_until: datetime


def through_navigation(answer):
    asked = []

    async def calculate(req):
        asked.append(req)
        return answer

    async def cost_version():
        return "V1"

    async def clock():
        return NOW
    return asyncio.run(legs_source(route_supply(calculate), cost_version, clock)(QUERIES, NOW)), asked


def test_each_direction_is_asked_of_navigation_as_it_was_queried():
    answer = IssuedRoute(status="OK", distance_meters=5200, duration_seconds=900, route_cost_version="V1",
                         issued_at=NOW - timedelta(seconds=1), valid_until=NOW + timedelta(minutes=1))
    got, asked = through_navigation(answer)
    assert [(a["from"], a["to"], a["distance_m"]) for a in got] == [("P1", "S1", 5200), ("P2", "S1", 5200)]
    assert [(r.origin.point_id, r.destination.point_id, r.depart_at) for r in asked] == [("P1", "S1", NOW), ("P2", "S1", NOW)]
    assert (asked[0].origin.lat, asked[0].destination.lng) == (P["lat"], D["lng"])


def test_a_waypoint_turn_is_measured_on_real_roads(build, use_map):  # noqa: F811
    """좌회전이 막힌 길. 경유지부터 따로 물으면 바로 꺾는 짧은 길이 나오고, 이어서 물으면 돌아가는 길이 나온다."""
    use_map(VIA, VIA_WAYS, restrictions=[("no_left_turn", 1, [2], 5)])
    start, via, stop = ({"lat": lat, "lng": lng} for lat, lng in (at(-100, 0), at(50, 0), at(100, 200)))
    last = {"from": "VIA@P1", "to": "S1", "origin": via, "destination": stop}
    queries = [{"from": "P1", "to": "VIA@P1", "origin": start, "destination": via}, last | {"after": {"point_id": "P1", **start}}]
    supply = route_supply(navigation.calculate_route)
    (apart,), (first, joined) = asyncio.run(supply([last], NOW)), asyncio.run(supply(queries, NOW))
    assert first["status"] == joined["status"] == apart["status"] == "OK" and first["distance_meters"] == pytest.approx(150, abs=2)
    assert joined["distance_meters"] > apart["distance_meters"] + 500


def test_a_leg_after_a_waypoint_keeps_the_way_it_was_reached():
    """경유지 앞뒤 두 구간은 한 번에 계산한 경로에서 함께 나온다."""
    asked, answers = [], iter([
        RouteOut(status="OK", distance_meters=12200, duration_seconds=2100, legs=[
            {"from": "P1", "to": "VIA", "distance_meters": 5200, "duration_seconds": 900},
            {"from": "VIA", "to": "S1", "distance_meters": 7000, "duration_seconds": 1200}]),
        RouteOut(status="NO_ROUTE")])

    async def calculate(req):
        asked.append([p.point_id for p in (req.origin, *req.waypoints, req.destination)])
        return next(answers)
    via = {"lat": 37.5, "lng": 127.0}
    queries = [{"from": "P1", "to": "VIA", "origin": P, "destination": via}, {"from": "VIA", "to": "S1", "origin": via, "destination": D, "after": {"point_id": "P1", **P}}]
    got = [row for _ in range(2) for row in asyncio.run(route_supply(calculate)(queries, NOW))]
    assert [(r["from"], r["status"], r["distance_meters"], r["duration_seconds"]) for r in got] == [
        ("P1", "OK", 5200, 900), ("VIA", "OK", 7000, 1200), ("P1", "NO_ROUTE", None, None), ("VIA", "NO_ROUTE", None, None)]
    assert asked == [["P1", "VIA", "S1"]] * 2


@pytest.mark.parametrize("status, reason", [("OK", "INVALID"), ("NO_ROUTE", "INVALID"), ("TIMEOUT", "SUPPLY_FAILED")])
def test_todays_navigation_answer_has_no_issue_basis_so_it_is_held_back(status, reason):
    answer = RouteOut(status=status, distance_meters=5200, duration_seconds=900, traffic_at="2026-12-29T10:00:00Z")
    with pytest.raises(planning.CostsUnavailable) as e:
        through_navigation(answer)
    assert str(e.value) == reason


# 교통 스냅샷으로 발급하기

LIMIT = NOW + timedelta(minutes=15)
FIRST, SECOND = SimpleNamespace(id="t1", graph_version="g1"), SimpleNamespace(id="t2", graph_version="g1")


class World:
    def __init__(self, seconds=2):
        self.now, self.traffic, self.seconds, self.used = NOW, FIRST, seconds, []
        self.during = lambda: None

    async def clock(self):
        return self.now

    async def current(self):
        return self.traffic

    async def calculate(self, req, snapshot):
        self.used.append(snapshot)
        self.now += timedelta(seconds=self.seconds)
        self.during()
        return RouteOut(status="OK", distance_meters=5200, duration_seconds=900)

    def source(self, limit=LIMIT):
        return traffic_source(self.clock, limit, current=self.current, calculate=self.calculate)


def legs(source):
    return asyncio.run(source.legs(QUERIES, NOW))


def blocked(source):
    with pytest.raises(planning.CostsUnavailable):
        legs(source)


def test_every_direction_is_calculated_and_issued_from_one_snapshot():
    w = World()
    source = w.source()
    got = legs(source)
    assert w.used == [FIRST, FIRST]
    assert {(a["route_cost_version"], a["valid_until"]) for a in got} == {("g1:t1", NOW + timedelta(seconds=300))}
    assert asyncio.run(source.is_current("g1:t1", got[0]["valid_until"]))


def test_the_call_wait_limit_shortens_the_expiry():
    got = legs(World().source(NOW + timedelta(seconds=40)))
    assert {a["valid_until"] for a in got} == {NOW + timedelta(seconds=40)}


@pytest.mark.parametrize("after", [SECOND, None, SimpleNamespace(id="t1", graph_version="g2")], ids=["교체", "소실", "도로망 변경"])
def test_a_snapshot_that_changes_during_the_calculation_is_discarded(after):
    w = World()
    w.during = lambda: setattr(w, "traffic", after)
    blocked(w.source())


@pytest.mark.parametrize("traffic", [None, SimpleNamespace(id="", graph_version="g1")], ids=["교통 없음", "ID 없음"])
def test_without_a_snapshot_nothing_is_calculated(traffic):
    w = World()
    w.traffic = traffic
    blocked(w.source())
    assert w.used == []


@pytest.mark.parametrize("limit, seconds", [(NOW, 0), (NOW + timedelta(seconds=3), 2), (LIMIT, 150)],
                         ids=["마감 정각", "계산 중 마감", "계산 중 한 주기 지남"])
def test_a_cost_that_is_already_over_is_not_issued(limit, seconds):
    blocked(World(seconds).source(limit))


@pytest.mark.parametrize("change", [
    {"traffic": SECOND}, {"traffic": None}, {"now": NOW + timedelta(seconds=300)},
], ids=["교체 또는 다른 프로세스", "소실", "만료 정각"])
def test_the_check_before_saving_rejects_a_changed_or_expired_cost(change):
    w = World()
    source = w.source()
    until = legs(source)[0]["valid_until"]
    w.__dict__.update(change)
    assert not asyncio.run(source.is_current("g1:t1", until))


def test_the_default_snapshot_is_the_one_navigation_routes_with(monkeypatch):
    graph = object()
    monkeypatch.setattr(navigation, "_graph", lambda: graph)
    monkeypatch.setattr(navigation, "_traffic_for", lambda g: FIRST if g is graph else None)
    assert asyncio.run(current_traffic()) is FIRST


@pytest.mark.parametrize("after", [SECOND, None], ids=["교체", "소실"])
def test_a_snapshot_that_changes_while_the_clock_is_read_is_not_current(after):
    w = World()

    async def clock():
        w.traffic = after
        return w.now
    source = traffic_source(clock, LIMIT, current=w.current, calculate=w.calculate)
    assert not asyncio.run(source.is_current("g1:t1", LIMIT))


def test_real_navigation_on_a_synthetic_map_becomes_the_planner_input(use_map, monkeypatch):  # noqa: F811
    """지도와 교통 값은 합성이고 calculate_route와 스냅샷 선택은 실제 코드다. 실지도·실교통 확인은 아니다."""
    graph = use_map(BLOCK, block())
    monkeypatch.setattr(navigation.traffic, "_current", jam(graph, 6))
    (lat, lng), (to_lat, to_lng) = at(-100, 0), at(500, 0)
    queries = [{"from": "P1", "to": "S1", "origin": {"lat": lat, "lng": lng}, "destination": {"lat": to_lat, "lng": to_lng}}]

    async def clock():
        return NOW
    source = traffic_source(clock, LIMIT)
    got = asyncio.run(source.legs(queries, NOW))
    costs = planning.build_costs([("P1", "S1")], got, {"ptc": "S1"}, NOW)

    assert [(c["from"], c["to"], c["duration_seconds"]) for c in costs["route_costs"]] == [("P1", "S1", 360)]
    assert costs["route_cost_version"] == asyncio.run(source.cost_version())
    assert asyncio.run(source.is_current(costs["route_cost_version"], got[0]["valid_until"]))
    monkeypatch.setattr(navigation.traffic, "_current", replace(jam(graph, 3), id="t2"))  # 실제 갱신은 새 ID를 붙인다
    assert not asyncio.run(source.is_current(costs["route_cost_version"], got[0]["valid_until"]))


@pytest.mark.parametrize("waited, expected", [(39, True), (40, False)], ids=["만료 전", "만료 정각"])
def test_expiry_while_the_version_is_looked_up_is_not_current(monkeypatch, waited, expected):
    w, ticks = World(), [0.0]
    monkeypatch.setattr(route_cost_supply.time, "monotonic", lambda: ticks[0])

    async def slow_current():
        ticks[0] += waited
        return w.traffic
    source = traffic_source(w.clock, LIMIT, current=slow_current, calculate=w.calculate)
    assert asyncio.run(source.is_current("g1:t1", NOW + timedelta(seconds=40))) is expected
