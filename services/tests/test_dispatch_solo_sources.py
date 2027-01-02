"""시연용 보행·도로 공급으로 혼자 타기가 기사 요청과 수락까지 가는지와, 근거가 모자라면 확보하지 않는지. 길찾기 답만 대역이다."""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from test_dispatch_solo_inputs import CALL, control
from test_dispatch_solo_resume import needs_db, worker, written  # noqa: F401
from test_dispatch_store import dsn, run, w  # noqa: F401

import worker_dispatch
from dispatch import engine_adapter, pipeline, planning, service, views
from dispatch.solo_sources import roads, venue_sources
from navigation.schemas import RouteOut

NOTHING = (0, 0, 0, 0, 0)


def start(worker, venue="VENUE-1", seconds=120, status="OK", route="OK", asked=None, turn=None):  # noqa: F811
    async def find(here, pickup):
        if asked is not None:
            asked.append(pickup)
        return None if status is None else {"status": status, "walk_seconds": seconds if status == "OK" else None, "polyline": None}

    async def calculate(req, traffic):
        if req.waypoints and route == "OK":  # 경유지에 도착한 방향 때문에 돌아가는 길. turn은 승차 지점마다 이어 갈 수 있는지다
            if (turn or {}).get(req.origin.point_id) == "NO_ROUTE":
                return RouteOut(status="NO_ROUTE")
            names = [p.point_id for p in (req.origin, *req.waypoints, req.destination)]
            legs = [{"from": a, "to": b, "distance_meters": m, "duration_seconds": s} for a, b, m, s in zip(names, names[1:], (5300, 7000), (910, 1200))]
            return RouteOut(status="OK", distance_meters=12300, duration_seconds=2110, legs=legs)
        return RouteOut(status=route, distance_meters=5200, duration_seconds=900) if route == "OK" else RouteOut(status=route)

    async def current():
        return None
    given = venue_sources(venue, "MAP-2", find=find, calculate=calculate, current=current)
    done, _ = asyncio.run(pipeline.start_solo(worker.connect, given))
    return [r.get("reason") or r.get("error") for r in done.values()]


@needs_db
def test_call_is_held_asked_and_accepted_with_the_shared_cost_version(w, worker):  # noqa: F811
    w.sql("update call_conditions set zone_id = 'B' where call_id = %s", CALL)  # 기사 V1이 기다리는 구역
    start(worker)
    worker.cycle()
    assert written(w) == (1, 1, 1, 1, 0)
    pid = w.one("select proposal_id from proposals")
    body = {"version": 1, "attempt_no": 1, "decision": "ACCEPTED", "decline_reason": None}
    answered = run(w, lambda c: service.reply_driver(c, "D-V1", pid, body, uuid.uuid4(), "accept", w.supply()))  # API가 대조하는 버전도 MAP-2다
    assert answered["data"]["proposal_status"] == "CONFIRMED" and w.count("trips") == 1


@needs_db
def test_call_near_its_deadline_can_still_board_before_it(w, worker):  # noqa: F811
    w.sql("update call_conditions set zone_id = 'B' where call_id = %s", CALL)
    now = w.one("select at from fake.clock")
    limit = now + timedelta(seconds=120)
    w.sql("update calls set requested_at = %s, wait_limit_at = %s where call_id = %s", limit - timedelta(minutes=15), limit, CALL)
    assert w.one("select stop_seconds from dispatch_pickup_policy where zone_id = 'B'") > 30
    start(worker, seconds=0)
    assert written(w) == (1, 1, 1, 0, 0)
    assert w.one("select pickup_at from proposals") < limit


@needs_db
def test_waypoint_is_kept_from_the_quote_to_the_trip(w, worker):  # noqa: F811
    w.sql("update call_conditions set zone_id = 'B', headcount = 3 where call_id = %s", CALL)
    w.sql("update calls set via = 'SRID=4326;POINT(127.09 37.51)', via_name = '모아빌딩', via_address = '서울 송파구 잠실동 27-1' where call_id = %s", CALL)
    start(worker)
    worker.cycle()
    assert written(w) == (1, 1, 1, 1, 0)
    plan, quote = w.sql("select snapshot -> 'route_plan', snapshot -> 'quote' from dispatch_context")[0]
    assert [(leg["from"], leg["to"], len(leg["on_board"])) for leg in plan["legs"]] == [("POINT-01", "VIA@POINT-01", 1), ("VIA@POINT-01", "STOP-1", 1)]
    assert [leg["distance_m"] for leg in plan["legs"]] == [5300, 7000] and plan["passenger_times"][0]["solo_seconds"] == 2110  # 한 번에 계산한 두 구간
    assert len(quote["leg_fares_krw"]) == 2 and sum(quote["leg_fares_krw"]) == quote["estimated_income_krw"]

    event, = (e[4] for e in w.events("dispatch.requested"))
    pending = run(w, lambda c: views.driver_current(c, "D-V1", engine_adapter.request_viewer(service.request_view), views.trip_view))["pending_request"]
    for shown in (event, pending):
        assert (shown["via_areas"], len(shown["dropoff_areas"]), shown["passenger_count"]) == (["송파구 잠실동"], 1, 3)
        assert "모아빌딩" not in str(shown) and "27-1" not in str(shown)

    body = {"version": 1, "attempt_no": 1, "decision": "ACCEPTED", "decline_reason": None}
    pid = w.one("select proposal_id from proposals")
    assert run(w, lambda c: service.reply_driver(c, "D-V1", pid, body, uuid.uuid4(), "accept", w.supply()))["data"]["proposal_status"] == "CONFIRMED"
    assert w.sql("select kind from trip_stops order by sequence") == [("PICKUP",), ("DROPOFF",)] and w.count("trip_passengers") == 1


@needs_db
@pytest.mark.parametrize("headcount", [1, 2, 4])
def test_reopened_app_sees_the_first_request_again(w, worker, headcount):  # noqa: F811
    w.driver("V2")
    for table in ("vehicles", "registrations"):
        w.sql(f"update {table} set capacity = 4 where vehicle_id = 'V1'")
    w.sql("update call_conditions set zone_id = 'B', headcount = %s where call_id = %s", headcount, CALL)
    start(worker)
    worker.cycle()

    def pending(driver):
        view = engine_adapter.request_viewer(service.request_view)
        return run(w, lambda c: views.driver_current(c, driver, view, views.trip_view))["pending_request"]
    event, = (e[4] for e in w.events("dispatch.requested"))
    before = written(w), w.count("outbox")
    for _ in range(2):
        shown = pending("D-V1")
        assert {k: shown[k] for k in event} == event and shown["can_respond"]
    assert (event["passenger_count"], len(event["dropoff_areas"])) == (headcount, 1)
    assert (written(w), w.count("outbox")) == before  # 조회는 요청을 다시 보내지 않는다
    assert pending("D-V2") is None

    body = {"version": 1, "attempt_no": 1, "decision": "REJECTED", "decline_reason": None}
    run(w, lambda c: service.reply_driver(c, "D-V1", event["proposal_id"], body, uuid.uuid4(), "decline", w.supply()))
    assert pending("D-V1") is None


@needs_db
@pytest.mark.parametrize("turn, held", [({"POINT-02": "NO_ROUTE"}, ["POINT-01"]), ({"POINT-01": "NO_ROUTE"}, ["POINT-02"]), ({"POINT-01": "NO_ROUTE", "POINT-02": "NO_ROUTE"}, [])],
                         ids=["A에서 못 감", "B에서 못 감", "둘 다 못 감"])
def test_waypoint_is_compared_for_each_pickup(w, worker, monkeypatch, turn, held):  # noqa: F811
    """경유지까지와 경유지부터는 각각 갈 수 있어도, 그 승차 지점에서 이어 갈 수 있는 곳만 확보한다."""
    w.sql("update calls set via = 'SRID=4326;POINT(127.09 37.51)', via_name = '모아빌딩' where call_id = %s", CALL)
    both = w.supply({("V1", "A"): "13:05:00", ("V1", "B"): "13:05:00"})

    async def load(conn, *args, **kw):
        return both
    monkeypatch.setattr(pipeline.supply, "load", load)
    assert start(worker, turn=turn) == ([None] if held else ["NO_ROUTE"])
    assert [p for p, in w.sql("select snapshot ->> 'pickup_point_id' from dispatch_context")] == held


@needs_db
@pytest.mark.parametrize("change, reasons", [
    ({"status": "NO_ROUTE"}, ["UNREACHABLE"]), ({"status": None}, ["WALK_MISSING"]), ({"seconds": 301}, []),
    ({"route": "NO_ROUTE"}, ["NO_ROUTE"]), ({"route": "ERROR"}, ["COST_FAILED"]), ({"venue": "다른 행사장"}, [])],
                         ids=["걸어갈 수 없음", "보행 계산 실패", "탐색 한도 초과", "차로 갈 수 없음", "길찾기 실패", "행사장 밖"])
def test_without_usable_grounds_nothing_is_held(w, worker, change, reasons):  # noqa: F811
    assert start(worker, **change) == reasons
    assert written(w) == NOTHING


@needs_db
def test_far_zone_without_an_answer_does_not_block_a_near_one(w, worker):  # noqa: F811
    w.sql("update zones set location = 'SRID=4326;POINT(127.5 37.9)' where zone_id = 'A'")
    asked = []
    start(worker, asked=asked)
    assert w.one("select b.zone_id from reservations join bays b using (bay_id)") == "B"
    assert all(place["lat"] < 37.6 for place in asked)


@needs_db
def test_chosen_zone_is_used_even_when_it_is_far(w, worker):  # noqa: F811
    w.sql("update call_conditions set zone_id = 'B' where call_id = %s", CALL)
    start(worker, seconds=301)
    assert w.one("select b.zone_id from reservations join bays b using (bay_id)") == "B"


@needs_db
@pytest.mark.parametrize("is_closed", [True, False], ids=["닫힘", "통제"])
def test_controlled_zones_are_not_held(w, worker, is_closed):  # noqa: F811
    if is_closed:
        w.sql("update zones set status = 'CLOSED'")
    else:
        for zone in ("A", "B"):
            control(w, "13:00:00", None, zone=zone)
    assert start(worker) == ["NO_OPEN_SPACE"]
    assert written(w) == NOTHING


@pytest.mark.parametrize("venue, version, is_on", [(None, "MAP-2", False), (" ", "MAP-2", False), ("VENUE-1", None, False), ("VENUE-1", " ", False), ("VENUE-1", "MAP-2", True)])
def test_worker_supplies_only_when_the_venue_is_configured(monkeypatch, venue, version, is_on):
    for name, value in (("DISPATCH_SOLO_VENUE_ID", venue), ("DISPATCH_ROUTE_COST_VERSION", version)):
        monkeypatch.delenv(name, raising=False)
        if value is not None:
            monkeypatch.setenv(name, value)
    made = worker_dispatch.solo_sources()
    assert (made is not None) == is_on
    assert not is_on or asyncio.run(made.cost_version()) == "MAP-2"


@pytest.mark.parametrize("appears", [True, False], ids=["계산 중 교통이 생김", "교통이 계속 없음"])
def test_costs_started_without_traffic_are_not_mixed_with_traffic(appears):
    now, traffic = datetime(2026, 12, 24, 13, tzinfo=timezone.utc), []

    async def clock():
        return now

    async def current():
        return traffic[0] if traffic else None

    async def calculate(req, snapshot):
        if appears and not traffic:
            traffic.append(object())  # 첫 구간을 계산한 뒤 내비가 교통을 읽는다
        return RouteOut(status="OK", distance_meters=5200, duration_seconds=900)

    place = {"lat": 37.51, "lng": 127.07}
    queries = [{"from": a, "to": b, "origin": place, "destination": place} for a, b in (("A", "B"), ("B", "C"))]
    supply = roads(clock, "MAP-2", now + timedelta(minutes=10), calculate, current)
    if appears:
        with pytest.raises(planning.CostsUnavailable):
            asyncio.run(supply(queries, now))
    else:
        assert [r["route_cost_version"] for r in asyncio.run(supply(queries, now))] == ["MAP-2", "MAP-2"]
