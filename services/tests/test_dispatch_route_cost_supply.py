"""#288 길찾기의 방향별 비용을 배차 입력 모양으로 바꾸기. 공급자는 대역이며 실제 발급 응답이 아니다."""
import asyncio
import copy
from datetime import datetime, timedelta, timezone

import pytest

from dispatch import planning
from dispatch.route_cost_supply import legs_source, route_supply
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


@pytest.mark.parametrize("status, reason", [("OK", "INVALID"), ("NO_ROUTE", "INVALID"), ("TIMEOUT", "SUPPLY_FAILED")])
def test_todays_navigation_answer_has_no_issue_basis_so_it_is_held_back(status, reason):
    answer = RouteOut(status=status, distance_meters=5200, duration_seconds=900, traffic_at="2026-12-29T10:00:00Z")
    with pytest.raises(planning.CostsUnavailable) as e:
        through_navigation(answer)
    assert str(e.value) == reason
