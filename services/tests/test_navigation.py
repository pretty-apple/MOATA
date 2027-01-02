import asyncio
import math
import random
import threading
import time
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from navigation import engine, service
from navigation.engine import find_path, find_paths_to, remake_path
from navigation.graph import distance_meters, load_graph
from navigation.schemas import PickupEtasIn, RouteIn, RoutePoint
from test_boarding import person
from test_nav_engine import (
    AROUND, BLOCK, CROSS, CROSS_WAYS, DIVIDED, STUB, VIA, VIA_WAYS, at, block, build, divided,
    random_timetable, timetable, town, way_ids)

DEPART = "2026-12-24T13:04:02Z"
BUSAN = (35.1796, 129.0756)


class NoDatabase:
    async def open(self):
        pass

    async def close(self):
        pass


@pytest.fixture
def use_map(build, monkeypatch, tmp_path):
    def _use(*args, **kwargs):
        graph = build(*args, **kwargs)
        monkeypatch.setenv("NAV_GRAPH_FILE", str(tmp_path / "roads.osm"))
        return graph
    yield _use
    service._load.cache_clear()


def point(name, where, **extra):
    return {"point_id": name, "lat": where[0], "lng": where[1], **extra}


def ask(origin, *stops, heading=None):
    names = [f"p{i}" for i in range(len(stops))]
    *waypoints, destination = [point(n, s) for n, s in zip(names, stops)]
    return RouteIn(depart_at=DEPART, origin=point("start", origin, heading_degrees=heading),
                   waypoints=waypoints, destination=destination)


def route(origin, *stops, heading=None):
    return asyncio.run(service.calculate_route(ask(origin, *stops, heading=heading)))


def tracked(origin, *stops, heading=None):
    return asyncio.run(service.calculate_tracked_route(ask(origin, *stops, heading=heading)))


def etas(pickup, *drivers):
    candidates = [{"driver_id": f"drv_{i}", "vehicle_id": f"veh_{i}", "lat": where[0],
                   "lng": where[1], "recorded_at": DEPART, "heading_degrees": heading}
                  for i, (where, heading) in enumerate(drivers)]
    body = PickupEtasIn(depart_at=DEPART, candidates=candidates, pickup={
        "pickup_point_id": "pick_1", "lat": pickup[0], "lng": pickup[1]})
    return asyncio.run(service.estimate_pickup_etas(body)).results


def test_waypoint_order_and_total(use_map):
    use_map(BLOCK, block())
    out = route(at(-100, 0), at(500, 0), at(200, 0), at(-200, 0), heading=90)
    assert out.status == "OK"
    legs = [leg.model_dump(by_alias=True) for leg in out.legs]
    assert [(leg["from"], leg["to"]) for leg in legs] == [
        ("start", "p0"), ("p0", "p1"), ("p1", "p2")]
    assert out.distance_meters == sum(leg["distance_meters"] for leg in legs)
    assert out.duration_seconds == sum(leg["duration_seconds"] for leg in legs)
    assert legs[0]["distance_meters"] == 600
    assert legs[1]["distance_meters"] == 200 + 300 + 200
    line = [(p.lat, p.lng) for p in out.polyline]
    assert line[0] == pytest.approx(at(-100, 0))
    assert line[-1] == pytest.approx(at(-200, 0))
    assert all(a != b for a, b in zip(line, line[1:]))
    assert [m.point_id for m in out.maneuvers if m.type == "arrive"] == ["p0", "p1", "p2"]


def test_waypoint_keeps_restriction(use_map):
    use_map(CROSS, CROSS_WAYS, restrictions=[("no_left_turn", 1, "o", 2)])
    direct = route(at(-200, 0), at(0, 200), heading=90)
    stopped = route(at(-200, 0), at(-100, 0), at(0, 200), heading=90)
    assert stopped.distance_meters == direct.distance_meters


def test_origin_at_the_stop_is_a_zero_leg(use_map):
    use_map(BLOCK, block())
    here = at(-100, 0)
    only = route(here, here, heading=90)
    assert only.status == "OK" and only.distance_meters == 0
    assert [(p.lat, p.lng) for p in only.polyline] == [pytest.approx(here)]
    assert [(m.type, m.along_meters) for m in only.maneuvers] == [("arrive", 0)]
    first = route(here, here, at(200, 0), heading=90)
    assert [leg.distance_meters for leg in first.legs] == [0, 300]
    assert len(first.polyline) >= 2
    assert [m.along_meters for m in first.maneuvers if m.type == "arrive"] == [0, 300]


@pytest.mark.parametrize("stops", [(BUSAN,), (at(200, 0), BUSAN), (BUSAN, at(200, 0))])
def test_no_route_outside_region(use_map, stops):
    use_map(BLOCK, block())
    out = route(at(-100, 0), *stops)
    assert out.status == "NO_ROUTE"
    assert out.distance_meters is None and out.duration_seconds is None
    assert out.legs == [] and out.polyline == []


def test_region_edge_is_not_snapped_inside(use_map):
    nodes = {"a": (0, 22_200), "b": (300, 22_200)}
    graph = use_map(nodes, {1: ("ab", {})})
    inside, outside = at(100, 22_200), at(200, 22_300)
    assert inside[0] < 37.70 < outside[0]
    assert find_path(graph, inside, outside)
    assert route(inside, outside).status == "NO_ROUTE"


def test_timeout(use_map, monkeypatch):
    use_map(BLOCK, block())
    monkeypatch.setattr(service, "TIME_LIMIT_SECONDS", -1)
    out = route(at(-100, 0), at(500, 0))
    assert (out.status, out.distance_meters, out.duration_seconds) == ("TIMEOUT", None, None)


@pytest.mark.parametrize("path", [None, "/없는/파일.osm"])
def test_error_without_map(monkeypatch, path):
    monkeypatch.delenv("NAV_GRAPH_FILE", raising=False)
    if path:
        monkeypatch.setenv("NAV_GRAPH_FILE", path)
    out = route(at(-100, 0), at(500, 0))
    assert (out.status, out.distance_meters, out.duration_seconds) == ("ERROR", None, None)
    results = etas(at(500, 0), (at(-100, 0), None), (at(0, 0), None))
    assert [(r.status, r.distance_meters, r.duration_seconds, r.eta)
            for r in results] == [("ERROR", None, None, None)] * 2


def test_map_is_read_once(use_map, monkeypatch):
    use_map(BLOCK, block())
    reads = []
    load = service.load_graph
    monkeypatch.setattr(service, "load_graph", lambda path: reads.append(path) or load(path))
    body = RouteIn(depart_at=DEPART, origin=point("a", at(-100, 0)),
                   destination=point("b", at(500, 0)))

    async def together():
        return await asyncio.gather(*(service.calculate_route(body) for _ in range(5)))

    assert {out.status for out in asyncio.run(together())} == {"OK"}
    assert len(reads) == 1


def test_server_reads_map_at_start(use_map):
    import api
    use_map(BLOCK, block())

    async def start_and_stop():
        async with api.lifespan(api.app):
            return service._load.cache_info().currsize

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(api, "db", NoDatabase())
        assert asyncio.run(start_and_stop()) == 1


@pytest.mark.parametrize("path", [None, "/없는/파일.osm"])
def test_server_starts_without_map(monkeypatch, path):
    monkeypatch.delenv("NAV_GRAPH_FILE", raising=False)
    if path:
        monkeypatch.setenv("NAV_GRAPH_FILE", path)
    asyncio.run(service.prepare())


def test_eta(use_map, monkeypatch):
    use_map(BLOCK, block())
    path = find_path(service._graph(), at(-100, 0), at(500, 0))
    slow = type(path)(path.meters, 638.4, path.points, path.edge_ids, path.end)
    monkeypatch.setattr(service, "find_paths_to", lambda *args: [(0, slow)])
    [result] = etas(at(500, 0), (at(-100, 0), None))
    assert result.model_dump() == {
        "driver_id": "drv_0", "vehicle_id": "veh_0", "pickup_point_id": "pick_1",
        "status": "OK", "distance_meters": 600, "duration_seconds": 638,
        "eta": "2026-12-24T13:14:40Z"}


def test_one_driver_fails(use_map):
    use_map(BLOCK, block())
    results = etas(at(500, 0), (at(-100, 0), None), (BUSAN, None))
    assert [r.status for r in results] == ["OK", "NO_ROUTE"]
    assert (results[1].distance_meters, results[1].duration_seconds, results[1].eta) == (
        None, None, None)


def test_error_keeps_drivers_already_found(use_map, monkeypatch):
    use_map(BLOCK, block())

    def break_after_one(*args):
        yield next(find_paths_to(*args))
        raise RuntimeError("고장")

    monkeypatch.setattr(service, "find_paths_to", break_after_one)
    results = etas(at(500, 0), (at(-100, 0), None), (at(400, 0), None))
    assert [r.status for r in results] == ["ERROR", "OK"]


def test_eta_past_the_last_date_is_error(use_map):
    use_map(BLOCK, block())
    body = PickupEtasIn(
        depart_at="9999-12-31T23:59:59Z",
        pickup={"pickup_point_id": "p", "lat": 37.5, "lng": at(500, 0)[1]},
        candidates=[{"driver_id": name, "vehicle_id": "v", "lat": 37.5,
                     "lng": at(east, 0)[1], "recorded_at": DEPART}
                    for name, east in (("here", 500), ("away", -100))])
    here, away = asyncio.run(service.estimate_pickup_etas(body)).results
    assert (here.status, here.eta) == ("OK", "9999-12-31T23:59:59Z")
    assert (away.status, away.distance_meters, away.duration_seconds, away.eta) == (
        "ERROR", None, None, None)


@pytest.mark.parametrize("nodes, ways, pickup, drivers", [
    (BLOCK, block(highway="service"), at(500, 0), [(at(-100, 0), None), (at(-200, 0), 270)]),
    (DIVIDED, divided() | {6: AROUND}, at(-100, 20), [(at(-100, 0), 90), (at(300, 0), None)]),
])
def test_eta_matches_route(use_map, nodes, ways, pickup, drivers):
    use_map(nodes, ways)
    for (where, heading), result in zip(drivers, etas(pickup, *drivers)):
        out = route(where, pickup, heading=heading)
        assert result.status == out.status == "OK"
        assert (result.distance_meters, result.duration_seconds) == (
            out.distance_meters, out.duration_seconds)


def test_eta_time_limit(use_map, monkeypatch):
    use_map(BLOCK, block())

    def out_of_time_after_one(*args):
        yield next(find_paths_to(*args))
        raise TimeoutError

    monkeypatch.setattr(service, "find_paths_to", out_of_time_after_one)
    far, near, middle = (at(-250, 0), None), (at(400, 0), None), (at(100, 0), None)
    results = etas(at(500, 0), far, near, middle)
    assert [r.driver_id for r in results] == ["drv_0", "drv_1", "drv_2"]
    assert [r.status for r in results] == ["TIMEOUT", "OK", "TIMEOUT"]
    assert [r.eta is None for r in results] == [True, False, True]


@pytest.mark.parametrize("count, valid", [(0, False), (1, True), (30, True), (31, False)])
def test_candidate_count(count, valid):
    driver = {"driver_id": "d", "vehicle_id": "v", "lat": 37.5, "lng": 127.0,
              "recorded_at": DEPART}
    body = {"depart_at": DEPART, "candidates": [driver] * count,
            "pickup": {"pickup_point_id": "p", "lat": 37.5, "lng": 127.0}}
    if valid:
        depart_at = PickupEtasIn(**body).depart_at
        assert depart_at == datetime(2026, 12, 24, 13, 4, 2, tzinfo=timezone.utc)
    else:
        with pytest.raises(ValidationError):
            PickupEtasIn(**body)


def guides(out):
    assert out.status == "OK"
    assert out.maneuvers[-1].type == "arrive"
    return [(m.type, m.modifier, m.name, m.along_meters) for m in out.maneuvers
            if m.type != "arrive"]


NAMED_CROSS = {way_id: (names, {"name": f"길{way_id}"})
               for way_id, (names, _) in CROSS_WAYS.items()}


@pytest.mark.parametrize("to, expected", [
    ((0, 200), [("turn", "left", "길2", 200)]),
    ((0, -200), [("turn", "right", "길4", 200)]),
    ((200, 0), []),
])
def test_turns(use_map, to, expected):
    use_map(CROSS, NAMED_CROSS)
    assert guides(route(at(-200, 0), at(*to), heading=90)) == expected


@pytest.mark.parametrize("ways", [
    {1: ("abc", {})}, {1: ("ab", {"name": "길"}), 2: ("bc", {"name": "이름이 바뀐 길"})}])
def test_bend_is_not_a_turn(use_map, ways):
    use_map({"a": (0, 0), "b": (300, 0), "c": (300, 300)}, ways)
    assert guides(route(at(100, 0), at(300, 200), heading=90)) == []


@pytest.mark.parametrize("incoming, rules", [
    ({"oneway": "yes"}, []),
    ({}, [("no_left_turn", 1, "o", 2)]),
])
def test_turn_where_other_exits_are_banned(use_map, incoming, rules):
    graph = use_map(CROSS, {1: ("wo", {}), 2: ("no", incoming), 4: ("os", {"name": "샛길"})},
                    restrictions=rules)
    [enter] = [e for e in graph.edges if e.way_id == 1 and e.points[-1] == pytest.approx(at(0, 0))]
    assert [graph.edges[i].way_id for i in graph.next_edges[enter.id]] == [4]
    assert guides(route(at(-200, 0), at(0, -200), heading=90)) == [
        ("turn", "right", "샛길", 200)]


@pytest.mark.parametrize("side, modifier", [(80, "left"), (-80, "right")])
@pytest.mark.parametrize("name", ["", "샛길"])
def test_fork(use_map, side, modifier, name):
    nodes = {"w": (-300, 0), "o": (0, 0), "e": (300, 0), "f": (300, side)}
    use_map(nodes, {1: ("woe", {"name": "큰길"}), 2: ("of", {"name": name})})
    assert guides(route(at(-200, 0), at(290, side), heading=90)) == [
        ("fork", modifier, name, 200)]
    assert guides(route(at(-200, 0), at(290, 0), heading=90)) == []


@pytest.mark.parametrize("name", ["", "큰길"])
@pytest.mark.parametrize("other, side, expected", [
    (10, 80, ["left"]), (80, 10, []), (10, -80, ["right"]),
    (-80, 80, ["left"]), (80, -80, ["right"]), (-300, 80, [])])
def test_fork_names_do_not_tell(use_map, name, other, side, expected):
    nodes = {"w": (-300, 0), "o": (0, 0), "e": (300, other), "f": (300, side)}
    use_map(nodes, {1: ("wo", {"name": name}), 2: ("oe", {"name": name}), 3: ("of", {"name": name})})
    found = guides(route(at(-200, 0), at(290, side * 290 / 300), heading=90))
    assert found == [("fork", modifier, name, 200) for modifier in expected]


def test_no_fork_when_the_road_ends(use_map):
    nodes = {"w": (-300, 0), "o": (0, 0), "f": (300, 80), "s": (0, -300)}
    use_map(nodes, {1: ("wo", {"name": "큰길"}), 2: ("of", {"name": "샛길"}), 3: ("os", {})})
    assert guides(route(at(-200, 0), at(290, 78), heading=90)) == []


def test_uturn_across_roads_is_one(use_map):
    use_map(DIVIDED, divided())
    assert guides(route(at(-100, 0), at(-100, 20), heading=90)) == [
        ("turn", "uturn", "큰길", 100)]


@pytest.mark.parametrize("name", ["옆 골목", ""])
def test_turning_into_another_road_is_not_a_uturn(use_map, name):
    back = {"highway": "primary", "name": name, "oneway": "yes"}
    use_map(DIVIDED, divided() | {2: ("xpby", back)})
    assert guides(route(at(-100, 0), at(-100, 20), heading=90)) == [
        ("turn", "left", "가로길", 100), ("turn", "left", name, 120)]


def test_sharp_turn_into_another_road_is_not_a_uturn(use_map):
    nodes = {"w": (-300, 0), "o": (0, 0), "e": (300, 0), "f": (-300, 80)}
    use_map(nodes, {1: ("woe", {"name": "큰길"}), 2: ("of", {"name": "샛길"})})
    assert guides(route(at(-200, 0), at(-200, 53), heading=90)) == [
        ("turn", "left", "샛길", 200)]


@pytest.mark.parametrize("name, degrees, expected", [
    ("큰길", 40, []), ("큰길", 50, ["left"]), ("다른 길", 40, ["left"])])
def test_slight_bend_on_the_same_road(use_map, name, degrees, expected):
    far = math.cos(math.radians(degrees)) * 300, math.sin(math.radians(degrees)) * 300
    use_map({"w": (-300, 0), "o": (0, 0), "f": far, "s": (0, -300)},
            {1: ("wo", {"name": "큰길"}), 2: ("of", {"name": name}), 3: ("os", {})})
    to = at(far[0] * .9, far[1] * .9)
    assert [m[1] for m in guides(route(at(-200, 0), to, heading=90))] == expected


def test_uturn_at_dead_end(use_map):
    use_map({"w": (0, 0), "e": (1000, 0)}, {1: ("we", {"name": "막다른 길"})})
    assert guides(route(at(500, 0), at(300, 0), heading=90)) == [
        ("turn", "uturn", "막다른 길", 500)]


def test_uturn_at_stop_before_dead_end(use_map):
    use_map({"w": (-300, 0), "a": (0, 0), "e": (300, 0), "s": (0, 130)},
            {1: ("wa", {}), 2: ("ae", {"name": "큰길"}), 3: ("as", {"highway": "service"})})
    out = route(at(-200, 0), at(0, 100), at(200, 0), heading=90)
    assert [(m.type, m.modifier, m.along_meters) for m in out.maneuvers] == [
        ("turn", "left", 200), ("arrive", None, 300), ("turn", "uturn", 300),
        ("turn", "left", 400), ("arrive", None, 600)]
    assert out.distance_meters == 600
    line = [(p.lat, p.lng) for p in out.polyline]
    assert sum(map(distance_meters, line, line[1:])) == pytest.approx(600, abs=1)


def test_far_apart_turns_stay_two(use_map):
    nodes = {"w": (-300, 0), "a": (0, 0), "e": (300, 0),
             "b": (0, -100), "x": (-300, -100), "y": (300, -100)}
    use_map(nodes, {1: ("wae", {"name": "큰길"}), 2: ("ab", {"name": "샛길"}),
                    3: ("xby", {"name": "큰길"})})
    assert guides(route(at(-200, 0), at(-200, -100), heading=90)) == [
        ("turn", "right", "샛길", 200), ("turn", "right", "큰길", 300)]


def test_bend_between_turns_is_counted(use_map):
    nodes = {"w": (-300, 0), "a": (0, 0), "e": (300, 0), "b": (0, -5),
             "c": (19, -27), "x": (24, -13), "d": (-15, -121)}
    use_map(nodes, {1: ("wae", {"name": "큰길"}), 2: ("ab", {}), 3: ("bc", {}),
                    4: ("xcd", {"name": "큰길"})})
    turns = guides(route(at(-200, 0), at(-10, -107), heading=90))
    assert [(kind, modifier) for kind, modifier, *_ in turns] == [
        ("turn", "right"), ("turn", "right")]


def test_along_with_waypoints(use_map):
    use_map(BLOCK, block())
    out = route(at(-100, 0), at(200, 0), at(400, 200), at(100, 400), at(500, 0), heading=90)
    line = [(p.lat, p.lng) for p in out.polyline]
    marks = [0.0]
    for a, b in zip(line, line[1:]):
        marks.append(marks[-1] + distance_meters(a, b))
    alongs = [m.along_meters for m in out.maneuvers]
    assert alongs == sorted(alongs)
    for m in out.maneuvers:
        assert min(abs(mark - m.along_meters) for p, mark in zip(line, marks)
                   if distance_meters(p, (m.lat, m.lng)) < 1) <= 1
    arrivals = [m for m in out.maneuvers if m.type == "arrive"]
    assert [m.point_id for m in arrivals] == ["p0", "p1", "p2", "p3"]
    assert arrivals[-1].along_meters == pytest.approx(marks[-1], abs=1)
    assert all(m.point_id is None for m in out.maneuvers if m.type != "arrive")


@pytest.fixture
def server(monkeypatch):
    from fastapi.testclient import TestClient

    import api
    monkeypatch.setenv("JWT_SECRET", "test-secret-test-secret-test-secret")
    return TestClient(api.app)


DEMO = [("GET", "/api/v1/driver/nav-demo/trip"), ("POST", "/api/v1/driver/nav-demo/route"),
        ("PUT", "/api/v1/driver/nav-demo/traffic"),
        ("DELETE", "/api/v1/driver/nav-demo/traffic")]


@pytest.mark.parametrize("value", [None, "", "0", "true"])
@pytest.mark.parametrize("method, path", DEMO)
def test_demo_is_off_by_default(server, monkeypatch, method, path, value):
    monkeypatch.delenv("NAV_DEMO", raising=False)
    if value is not None:
        monkeypatch.setenv("NAV_DEMO", value)
    res = server.request(method, path)
    assert (res.status_code, res.json()["error"]) == (404, "NOT_FOUND")


@pytest.mark.parametrize("method, path", DEMO)
def test_demo_needs_driver_token(server, monkeypatch, method, path):
    from core.auth import create_access_token
    monkeypatch.setenv("NAV_DEMO", "1")
    customer, _ = create_access_token("customer", "mem_1", "ses_1")
    for headers in ({}, {"Authorization": f"Bearer {customer}"}):
        res = server.request(method, path, headers=headers)
        assert (res.status_code, res.json()["error"]) == (401, "UNAUTHORIZED")


def test_mock_trip_shape(api, monkeypatch):
    monkeypatch.setenv("NAV_DEMO", "1")
    trip = api("GET", "/driver/nav-demo/trip", person(api, "driver").token)
    assert (trip["status"], trip["state_version"]) == ("ASSIGNED", 12)
    assert (trip["pickup"]["lat"], trip["pickup"]["lng"]) == (37.5154, 127.0731)
    assert [stop["sequence"] for stop in trip["stops"]] == [1, 2, 3]
    assert [stop["name"] for stop in trip["stops"]] == ["잠실새내역", "잠실역", "석촌역"]
    assert [p["display_name"] for stop in trip["stops"] for p in stop["passengers"]] == [
        "민지", "윤서", "지호"]
    assert (trip["passenger_count"], trip["party_count"]) == (3, 2)
    assert trip["pickup_at"].endswith("Z")
    for stop in trip["stops"]:
        assert {"stop_id", "sequence", "lat", "lng", "passengers"} <= stop.keys()


def test_demo_route(api, use_map, monkeypatch):
    use_map(CROSS, NAMED_CROSS)
    monkeypatch.setenv("NAV_DEMO", "1")
    body = {"depart_at": DEPART, "origin": point("start", at(-200, 0), heading_degrees=90),
            "destination": point("end", at(0, 200))}
    out = api("POST", "/driver/nav-demo/route", person(api, "driver").token,
              json=body)
    assert (out["status"], out["legs"][0]["from"]) == ("OK", "start")
    assert [(m["type"], m["modifier"], m["point_id"]) for m in out["maneuvers"]] == [
        ("turn", "left", None), ("arrive", None, "end")]


def jam(graph, kmh):
    return timetable(graph, {e.id: [(0, 1, kmh)] for e in graph.edges})


def test_route_tells_when_traffic_was_seen(use_map, monkeypatch):
    graph = use_map(BLOCK, block())
    trip = at(-100, 0), at(500, 0)
    fixed = route(*trip)
    assert fixed.traffic_at is None
    monkeypatch.setattr(service.traffic, "_current", jam(graph, 6))
    slow = route(*trip)
    assert (slow.status, slow.duration_seconds) == ("OK", 360)
    assert slow.traffic_at == "2026-12-27T12:35:00Z"
    assert set(slow.model_dump()) == {"status", "distance_meters", "duration_seconds", "legs",
                                      "polyline", "maneuvers", "traffic_at"}
    [eta] = etas(trip[1], (trip[0], None))
    assert (eta.status, eta.duration_seconds) == ("OK", 360)
    assert route(at(-100, 0), BUSAN).traffic_at is None


def test_other_map_traffic_is_not_used(use_map, monkeypatch):
    graph = use_map(BLOCK, block())
    trip = at(-100, 0), at(500, 0)
    fixed, [eta] = route(*trip), etas(trip[1], (trip[0], None))
    monkeypatch.setattr(service.traffic, "_current",
                        replace(jam(graph, 6), graph_version="x", seconds=()))
    assert route(*trip) == fixed
    assert etas(trip[1], (trip[0], None)) == [eta]


def test_one_snapshot_for_the_whole_answer(use_map, monkeypatch):
    graph = use_map(BLOCK, block())
    slow, slower = jam(graph, 6), jam(graph, 3)
    used = []

    def swap(*args, traffic, **kwargs):
        used.append(traffic)
        service.traffic._current = slower
        return find_path(*args, traffic=traffic, **kwargs)

    def swap_back(*args):
        used.append(args[4])  # traffic
        service.traffic._current = slower
        return find_paths_to(*args)

    monkeypatch.setattr(service.traffic, "_current", slow)
    monkeypatch.setattr(service, "find_path", swap)
    monkeypatch.setattr(service, "find_paths_to", swap_back)
    out = route(at(-100, 0), at(500, 0), at(200, 0), at(-200, 0))
    assert len(out.legs) == 3 and out.traffic_at
    service.traffic._current = slow
    results = etas(at(500, 0), *[(at(-10 * i, 0), None) for i in range(30)])
    assert {r.status for r in results} == {"OK"}
    assert len(used) == 4 and all(t is slow for t in used)


@pytest.fixture
def jammed(api, use_map, monkeypatch):
    from navigation import demo
    graph = use_map(BLOCK, block(name="올림픽로"))
    monkeypatch.setenv("NAV_DEMO", "1")
    monkeypatch.setattr(demo, "_jams", {})
    clock = [1000.0]
    monkeypatch.setattr(demo, "_clock", lambda: clock[0])
    body = {"depart_at": DEPART, "origin": point("start", at(-100, 0)),
            "destination": point("end", at(500, 0))}

    class Demo:
        def drive(self, token):
            return api("POST", "/driver/nav-demo/route", token, json=body)

        def jam(self, token, road_name="올림픽로", kmh=2, **expected):
            return api("PUT", "/driver/nav-demo/traffic", token, **expected,
                       json={"road_name": road_name, "kmh": kmh})

    demo_ = Demo()
    demo_.graph, demo_.clock = graph, clock
    demo_.me, demo_.other = person(api, "driver").token, person(api, "driver").token
    return demo_


@pytest.mark.parametrize("live", [False, True])
def test_congestion_only_for_the_driver_who_asked(api, jammed, monkeypatch, live):
    base = jam(jammed.graph, 30) if live else None
    monkeypatch.setattr(service.traffic, "_current", base)
    trip = at(-100, 0), at(500, 0)

    def everyone_else():
        return jammed.drive(jammed.other), route(*trip), etas(trip[1], (trip[0], None))

    mine, others = jammed.drive(jammed.me), everyone_else()
    assert mine["distance_meters"] == 600
    jammed.jam(jammed.me)
    assert jammed.drive(jammed.me)["distance_meters"] == 1400
    assert jammed.drive(jammed.me)["traffic_at"]
    assert everyone_else() == others
    assert service.traffic.current() is base
    api("DELETE", "/driver/nav-demo/traffic", jammed.me)
    assert jammed.drive(jammed.me) == mine
    api("DELETE", "/driver/nav-demo/traffic", jammed.me)


def test_congestion_ends_after_30_minutes(jammed):
    fixed = jammed.drive(jammed.me)
    jammed.jam(jammed.me)
    jammed.clock[0] += 30 * 60 - 1
    assert jammed.drive(jammed.me) != fixed
    jammed.clock[0] += 1
    assert jammed.drive(jammed.me) == fixed


@pytest.mark.parametrize("bad", [
    {"road_name": "없는길"}, {"road_name": ""}, {"kmh": 1e-310}, {"kmh": 0}, {"kmh": -5}, {"kmh": 151},
    {"kmh": "NaN"}, {"kmh": "Infinity"}, {"kmh": None}])
def test_rejects_bad_congestion(jammed, bad):
    fixed = jammed.drive(jammed.me)
    jammed.jam(jammed.me, **bad, status=400, error="INVALID_REQUEST")
    assert jammed.drive(jammed.me) == fixed


def at_the_same_time(monkeypatch, name, *requests):
    """요청을 한꺼번에 보내고 (동시에 계산한 가장 큰 수, 결과)를 준다"""
    running, most, lock = 0, 0, threading.Lock()
    real = getattr(service, name)

    def slow(*args):
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(.05)
        try:
            return real(*args)
        finally:
            with lock:
                running -= 1

    monkeypatch.setattr(service, name, slow)

    async def together():
        return await asyncio.gather(*requests)

    return asyncio.run(together()), most


def trip(*east):
    first, *middle, last = [point(str(i), at(x, 0)) for i, x in enumerate(east)]
    return RouteIn(depart_at=DEPART, origin=first, waypoints=middle, destination=last)


@pytest.mark.parametrize("stops, most", [
    ((-100, 500), service.SHORT_AT_ONCE),
    ((0, service.LONG_METERS + 100), 1),
    ((0, service.LONG_METERS * .6, 0), 1)])
def test_long_routes_are_calculated_one_at_a_time(use_map, monkeypatch, stops, most):
    use_map(BLOCK, block())
    routes = [service.calculate_route(trip(*stops)) for _ in range(6)]
    assert at_the_same_time(monkeypatch, "_calculate_route", *routes)[1] == most


def pickup_etas():
    lat, lng = at(500, 0)
    start_lat, start_lng = at(-100, 0)
    return PickupEtasIn(
        depart_at=DEPART, pickup={"pickup_point_id": "p", "lat": lat, "lng": lng},
        candidates=[{"driver_id": "d", "vehicle_id": "v", "recorded_at": DEPART,
                     "lat": start_lat, "lng": start_lng}])


def test_etas_wait_for_long_routes_but_short_routes_do_not(use_map, monkeypatch):
    use_map(BLOCK, block())
    gate, started = threading.Event(), []
    real = service._estimate_pickup_etas
    monkeypatch.setattr(service, "_estimate_pickup_etas",
                        lambda *args: started.append(1) or real(*args))

    async def together():
        service._long.submit(gate.wait, 5)
        eta = asyncio.create_task(service.estimate_pickup_etas(pickup_etas()))
        short = await asyncio.gather(*(service.calculate_route(trip(-100, 500))
                                       for _ in range(2)))
        before = list(started)
        gate.set()
        return before, [out.status for out in short], (await eta).results[0].status

    assert asyncio.run(together()) == ([], ["OK", "OK"], "OK")


@pytest.mark.parametrize("pool, east", [
    ("_short", 500), ("_long", service.LONG_METERS + 100), ("_long", None)])
def test_answers_in_time_even_if_the_turn_never_comes(use_map, monkeypatch, pool, east):
    use_map(BLOCK, block())
    monkeypatch.setattr(service, "TIME_LIMIT_SECONDS", .2)
    gate = threading.Event()

    async def wait_behind():
        for _ in range(service.SHORT_AT_ONCE):
            getattr(service, pool).submit(gate.wait, 5)
        try:
            if east is None:
                return (await service.estimate_pickup_etas(pickup_etas())).results[0].status
            return (await service.calculate_route(trip(0, east))).status
        finally:
            assert not gate.is_set()
            gate.set()

    began = time.monotonic()
    assert asyncio.run(wait_behind()) == "TIMEOUT"
    assert time.monotonic() - began < 2


def test_started_etas_keep_what_they_found(use_map, monkeypatch):
    use_map(BLOCK, block())
    monkeypatch.setattr(service, "TIME_LIMIT_SECONDS", .2)
    real = service._estimate_pickup_etas

    def slow(*args):
        out = real(*args)
        time.sleep(.4)
        return out

    service._graph()
    monkeypatch.setattr(service, "_estimate_pickup_etas", slow)
    out = asyncio.run(service.estimate_pickup_etas(pickup_etas()))
    assert out.results[0].status == "OK"


def test_many_waypoints_are_long_without_measuring(monkeypatch):
    monkeypatch.setattr(service, "distance_meters", None)
    assert service._is_long(trip(*range(service.MANY_WAYPOINTS + 3)))


def test_cancelled_request_never_starts(use_map, monkeypatch):
    use_map(BLOCK, block())
    started, gate = [], threading.Event()
    monkeypatch.setattr(service, "_calculate_route", lambda *args: started.append(args))

    async def leave():
        busy = service._long.submit(gate.wait, 5)
        waiting = asyncio.create_task(service.calculate_route(trip(0, service.LONG_METERS + 100)))
        await asyncio.sleep(.05)
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        gate.set()
        await asyncio.wrap_future(busy)
        await asyncio.wrap_future(service._long.submit(lambda: None))

    asyncio.run(leave())
    assert started == []


STUB_WAYS = {1: ("wa", {}), 2: ("ae", {}), 3: ("ams", {"highway": "service"})}
VISITS = [
    (BLOCK, block(), [(-100, 0), (150, 0), (500, 0), (200, 0), (-200, 0)]),
    (STUB, STUB_WAYS, [(-200, 0), (0, 100), (200, 0)]),
    (CROSS, CROSS_WAYS, [(-200, 0), (-100, 0), (0, 200)]),
]


@pytest.mark.parametrize("seed", [None, 0, 1])
@pytest.mark.parametrize("nodes, ways, visits", VISITS)
def test_track_can_be_driven_again(use_map, monkeypatch, nodes, ways, visits, seed):
    graph = use_map(nodes, ways)
    now = None if seed is None else random_timetable(graph, seed)
    monkeypatch.setattr(service.traffic, "_current", now)
    visits = [at(*spot) for spot in visits]
    plain, out = route(*visits, heading=90), tracked(*visits, heading=90)
    assert out.model_dump(exclude={"track"}) == plain.model_dump()
    assert out.track.map_version == graph.map_version
    assert [(leg.to, leg.lat, leg.lng) for leg in out.track.legs] == [
        (f"p{i}", *spot) for i, spot in enumerate(visits[1:])]
    for leg, driven in zip(out.legs, out.track.legs, strict=True):
        path = remake_path(graph, driven.states, driven.begin, driven.finish, now)
        assert path.meters == pytest.approx(leg.distance_meters, abs=1)
        assert path.seconds == pytest.approx(leg.duration_seconds, abs=1)


def test_track_remembers_the_restriction_on_the_way(use_map):
    graph = use_map(VIA, VIA_WAYS, restrictions=[("no_left_turn", 1, [2], 5)])
    [first, _] = tracked(at(-100, 0), at(50, 0), at(100, 200), heading=90).track.legs
    assert first.states[-1] >= len(graph.edges)


def test_no_track_without_a_route(use_map, monkeypatch):
    use_map(BLOCK, block())
    out = tracked(at(-100, 0), BUSAN)
    assert (out.status, out.track) == ("NO_ROUTE", None)
    monkeypatch.setattr(service, "TIME_LIMIT_SECONDS", -1)
    out = tracked(at(-100, 0), at(500, 0))
    assert (out.status, out.track) == ("TIMEOUT", None)


def test_map_version_follows_the_turns(build, tmp_path):
    free = build(VIA, VIA_WAYS)
    limited = build(VIA, VIA_WAYS, restrictions=[("no_left_turn", 1, [2], 5)])
    corner = build(VIA, VIA_WAYS, restrictions=[("no_right_turn", 1, "a", 4)])
    assert free.version == limited.version == corner.version
    assert len({free.map_version, limited.map_version, corner.map_version}) == 3
    again = load_graph(str(tmp_path / "roads.graph"))
    assert again.map_version == load_graph(str(tmp_path / "roads.osm")).map_version
    assert again.map_version == corner.map_version
    state = max(limited.turns)
    for change in ({"turns": {**limited.turns, state: []}}, {"uturns": {(0, 1)}},
                   {"turn_states": [0, *limited.turn_states[1:]]}):
        assert replace(limited, **change).map_version != limited.map_version
    shuffled = replace(limited, turns=dict(reversed(limited.turns.items())))
    assert shuffled.map_version == limited.map_version


LONG_WAY = {"w": (-2000, 0), "a": (0, 0), "b": (2000, 0), "e": (6000, 0),
            "c": (0, 500), "d": (2000, 500)}
LONG_WAYS = {1: ("wa", {"name": "앞길"}), 2: ("ab", {"name": "막히는 길"}),
             3: ("be", {"name": "뒷길"}), 4: ("acdb", {"name": "돌아가는 길"})}


def eastbound(graph, way_id):
    return next(e for e in graph.edges
                if e.way_id == way_id and e.points[0][1] < e.points[-1][1])


def slowed(graph, way_id, seconds):
    edge = eastbound(graph, way_id)
    return timetable(graph, {edge.id: [(0, 1, edge.meters * 3.6 / seconds)]})


def slower_than_the_detour(graph, seconds):
    return slowed(graph, 2, eastbound(graph, 4).seconds + seconds)


def left_in(track, count=None):
    legs = track.legs if count is None else track.legs[-count:]
    return [RoutePoint(point_id=leg.to, lat=leg.lat, lng=leg.lng) for leg in legs]


def compare(track, along, goals=None, jam=None):
    return asyncio.run(service.find_faster_route(goals or left_in(track), track, along, jam))


@pytest.fixture
def ride(use_map, monkeypatch):
    graph = use_map(LONG_WAY, LONG_WAYS)
    monkeypatch.setattr(service.traffic, "_current", None)
    track = tracked(at(-1900, 0), at(3000, 0), at(5000, 0), heading=90).track

    def _ride(now):
        monkeypatch.setattr(service.traffic, "_current", now)
        return graph, track
    return _ride


@pytest.mark.parametrize("seconds, status, saved", [(179, "SAME", None), (180, "FASTER", 180)])
def test_faster_only_from_three_minutes(ride, seconds, status, saved):
    graph, track = ride(None)
    ride(slower_than_the_detour(graph, seconds))
    out = compare(track, 500)
    assert (out.status, out.saved_seconds) == (status, saved)
    assert (out.route is None) == (status == "SAME")
    assert out.traffic_at == "2026-12-27T12:35:00Z"
    first, second = out.current_legs
    assert (first.from_, first.to, second.from_, second.to) == ("start", "p0", "p0", "p1")
    assert (first.distance_meters, second.distance_meters) == (4400, 2000)
    ahead = eastbound(graph, 4).seconds + seconds + 1400 / (24 / 3.6) + 1000 / (24 / 3.6)
    assert first.duration_seconds == pytest.approx(ahead, abs=1)


def test_same_when_nothing_is_jammed(ride):
    graph, track = ride(None)
    assert compare(track, 500).model_dump() == {
        "status": "NO_TRAFFIC", "saved_seconds": None, "current_legs": [], "route": None,
        "traffic_at": None}
    ride(timetable(graph, {}))
    assert compare(track, 500).status == "SAME"
    ride(slowed(graph, 1, 9000))
    assert compare(track, 500).status == "SAME"


@pytest.mark.parametrize("left, status", [(400, "FASTER"), (301, "FASTER"), (200, "SAME")])
def test_no_offer_when_the_ways_part_too_soon(ride, left, status):
    graph, track = ride(None)
    ride(slower_than_the_detour(graph, 600))
    assert compare(track, 1900 - left).status == status


def test_no_offer_near_the_next_stop(ride):
    graph, track = ride(None)
    ride(slowed(graph, 3, 90000))
    assert compare(track, 4900 - 299).status == "SAME"


def drive(graph, track, now):
    return [remake_path(graph, leg.states, leg.begin, leg.finish, now) for leg in track.legs]


@pytest.mark.parametrize("along", [0, 333, 1500])
def test_faster_route_starts_here_and_counts_every_road_once(ride, along):
    graph, track = ride(None)
    now = slower_than_the_detour(graph, 400)
    ride(now)
    out = compare(track, along)
    new = out.route
    assert (out.status, new.status, new.traffic_at) == ("FASTER", "OK", out.traffic_at)
    paths = drive(graph, new.track, now)
    assert way_ids(graph, paths[0]) == [1, 4, 3]
    assert len(set(paths[0].edge_ids)) == len(paths[0].edge_ids)
    assert new.distance_meters == pytest.approx(sum(p.meters for p in paths), abs=1)
    assert new.duration_seconds == pytest.approx(sum(p.seconds for p in paths), abs=1)
    before = sum(leg.duration_seconds for leg in out.current_legs)
    assert before - new.duration_seconds == pytest.approx(out.saved_seconds, abs=2)
    assert (new.polyline[0].lat, new.polyline[0].lng) == pytest.approx(at(-1900 + along, 0))
    line = [(p.lat, p.lng) for p in new.polyline]
    assert sum(map(distance_meters, line, line[1:])) == pytest.approx(new.distance_meters, abs=1)
    assert guides(new) == [("turn", "left", "돌아가는 길", 1900 - along),
                           ("turn", "left", "뒷길", 1900 - along + 3000)]
    assert [(m.point_id, m.along_meters) for m in new.maneuvers if m.type == "arrive"] == [
        ("p0", 1900 - along + 4000), ("p1", 1900 - along + 6000)]
    for later in 0, 700, 1900 - along + 3500:
        assert compare(new.track, later).status == "SAME"
    assert compare(new.track, 1900 - along + 4100, left_in(new.track, 1)).status == "SAME"


def test_both_times_come_from_one_snapshot(ride, monkeypatch):
    graph, track = ride(None)
    now = slower_than_the_detour(graph, 400)
    ride(now)
    expected = compare(track, 500)
    reads = []

    def current():
        reads.append(1)
        return now if len(reads) == 1 else slowed(graph, 4, 99999)
    monkeypatch.setattr(service.traffic, "current", current)
    assert compare(track, 500) == expected
    assert reads == [1]


FAR_VIA = {"w": (-1000, 0), "a": (0, 0), "b": (1000, 0), "e": (2000, 0), "s": (0, -3000),
           "n": (1000, 300), "k": (2000, 300), "t": (1000, -3000)}


def test_banned_turn_is_remembered_in_the_middle_of_the_road(use_map, monkeypatch):
    graph = use_map(FAR_VIA, VIA_WAYS, restrictions=[("no_left_turn", 1, [2], 5)])
    track = tracked(at(-900, 0), at(1000, 200), heading=90).track
    assert way_ids(graph, drive(graph, track, None)[0]) == [1, 2, 3, 6, 5]
    now = slowed(graph, 3, 9000)
    monkeypatch.setattr(service.traffic, "_current", now)
    out = compare(track, 1100)
    assert out.status == "FASTER"
    assert way_ids(graph, drive(graph, out.route.track, now)[0]) == [2, 7, 5]
    assert compare(out.route.track, 0).status == "SAME"


LONG_STUB = {"w": (-900, 0), "a": (0, 0), "e": (900, 0), "m": (0, 1010), "s": (0, 1030)}


def test_uturn_at_the_stop_is_a_good_track(use_map, monkeypatch):
    graph = use_map(LONG_STUB, STUB_WAYS)
    monkeypatch.setattr(service.traffic, "_current", timetable(graph, {}))
    first = tracked(at(-800, 0), at(0, 1000), at(800, 0), heading=90)
    [one, two] = first.track.legs
    assert (two.begin, one.states[-1] == two.states[0]) == (1 - one.finish, False)
    assert compare(first.track, 100).status == "SAME"
    assert compare(first.track, 1900, left_in(first.track, 1)).status == "SAME"
    beside = changed(first.track, 1, begin=two.begin + .01)
    assert compare(beside, 1900, left_in(first.track, 1)).status == "STALE"


@pytest.mark.parametrize("stops", [[(1700, 0)], [(1800, 90), (1700, 0)]])
def test_the_uturn_at_the_stop_stays_in_the_faster_route(use_map, monkeypatch, stops):
    nodes = {**LONG_STUB, "c": (0, -400), "d": (900, -400), "f": (1800, 0), "g": (1800, 100)}
    graph = use_map(nodes, {**STUB_WAYS, 4: ("acde", {}), 5: ("ef", {}),
                            6: ("fg", {"highway": "service"})})
    track = tracked(at(-800, 0), at(0, 1000), *[at(*stop) for stop in stops], heading=90).track
    monkeypatch.setattr(service.traffic, "_current", slowed(graph, 2, 9000))
    goals = left_in(track, len(stops))
    waiting, left = compare(track, 1800, goals), compare(track, 1900, goals)
    assert (waiting.status, left.status) == ("FASTER", "FASTER")
    first = waiting.route.maneuvers[0]
    assert (first.modifier, first.along_meters) == ("uturn", 0)
    turns = [sum(m.modifier == "uturn" for m in out.route.maneuvers) for out in (waiting, left)]
    assert turns == [len(stops), len(stops) - 1]
    assert compare(waiting.route.track, 0).status == "SAME"
    monkeypatch.setattr(service.traffic, "_current", slowed(graph, 4, 9000))
    again, gone = (compare(waiting.route.track, along) for along in (0, 100))
    assert (again.status, gone.status) == ("FASTER", "FASTER")
    turns = [sum(m.modifier == "uturn" for m in out.route.maneuvers) for out in (again, gone)]
    assert turns == [len(stops), len(stops) - 1]


def test_never_turns_back_where_the_ways_part(use_map, monkeypatch):
    graph = use_map(LONG_STUB, STUB_WAYS)
    monkeypatch.setattr(service.traffic, "_current", timetable(graph, {}))
    out = tracked(at(0, 100), at(800, 0), heading=0)
    assert out.distance_meters == 930 + 1030 + 800
    assert compare(out.track, 0).status == "SAME"


def test_track_goes_on_after_a_stop(ride):
    graph, track = ride(None)
    ride(timetable(graph, {}))
    last = left_in(track, 1)
    assert [compare(track, along, last).status for along in (4889, 4891, 4900, 6900, 6902)] == [
        "STALE", "SAME", "SAME", "SAME", "STALE"]
    assert [compare(track, along).status for along in (-11, -9, 4900, 4902)] == [
        "STALE", "SAME", "SAME", "STALE"]
    [only] = compare(track, 5000, last).current_legs
    assert (only.from_, only.to, only.distance_meters) == ("start", "p1", 1900)


def changed(track, number, **values):
    legs = [leg.model_copy(update=values) if i == number else leg
            for i, leg in enumerate(track.legs)]
    return track.model_copy(update={"legs": legs})


@pytest.mark.parametrize("spoil", [
    lambda t: t.model_copy(update={"map_version": "x"}),
    lambda t: t.model_copy(update={"legs": []}),
    lambda t: changed(t, 0, states=[]),
    lambda t: changed(t, 1, states=[]),
    lambda t: changed(t, 0, states=[10**30, *t.legs[0].states[1:]]),
    lambda t: changed(t, 0, states=[*t.legs[0].states[:-1], 9999]),
    lambda t: changed(t, 0, states=[*t.legs[0].states[:-1], -1]),
    lambda t: changed(t, 0, states=[s - 10 for s in t.legs[0].states]),
    lambda t: changed(t, 0, states=[t.legs[0].states[0], t.legs[0].states[-1]]),
    lambda t: changed(t, 0, states=t.legs[0].states[:-1]),
    lambda t: changed(t, 0, states=[t.legs[0].states[0], t.legs[0].states[0]]),
    lambda t: changed(t, 0, begin=-.1),
    lambda t: changed(t, 0, begin=1.1),
    lambda t: changed(t, 0, finish=1.1),
    lambda t: changed(t, 0, finish=.9),
    lambda t: changed(changed(t, 0, finish=.9), 1, begin=.9),
    lambda t: changed(t, 1, begin=.9),
    lambda t: changed(t, 1, begin=1 - t.legs[1].begin),
    lambda t: changed(t, 1, finish=0),
    lambda t: changed(t, 1, finish=t.legs[1].finish + .001),
    lambda t: changed(t, 1, states=[*t.legs[1].states, *t.legs[1].states]),
    lambda t: changed(t, 1, to="p9"),
    lambda t: changed(t, 1, lat=t.legs[1].lat + 1e-6),
    lambda t: t.model_copy(update={"legs": t.legs[1:]}),
    lambda t: t.model_copy(update={"legs": t.legs[::-1]}),
])
def test_stale_track(ride, spoil):
    graph, track = ride(None)
    ride(timetable(graph, {}))
    assert compare(track, 500).status == "SAME"
    assert compare(spoil(track), 500, left_in(track)).model_dump() == {
        "status": "STALE", "saved_seconds": None, "current_legs": [], "route": None,
        "traffic_at": None}


def test_stale_when_a_finished_leg_goes_backwards(use_map, monkeypatch):
    graph = use_map(LONG_WAY, LONG_WAYS)
    monkeypatch.setattr(service.traffic, "_current", timetable(graph, {}))
    track = tracked(at(-1900, 0), at(-1000, 0), at(5000, 0), heading=90).track
    assert len(track.legs[0].states) == 1
    last = left_in(track, 1)
    assert compare(track, 1000, last).status == "SAME"
    assert compare(changed(track, 0, begin=.9), 0, last).status == "STALE"


def test_stale_when_a_turn_is_banned(use_map, monkeypatch):
    here, there = at(-100, 0), at(100, 200)
    free = use_map(VIA, VIA_WAYS)
    track = tracked(here, there, heading=90).track
    assert way_ids(free, drive(free, track, None)[0]) == [1, 2, 5]
    service._load.cache_clear()
    graph = use_map(VIA, VIA_WAYS, restrictions=[("no_left_turn", 1, [2], 5)])
    monkeypatch.setattr(service.traffic, "_current", timetable(graph, {}))
    good = tracked(here, there, heading=90).track
    assert compare(good, 0).status == "SAME"
    one, two, five = track.legs[0].states
    watched = good.legs[0].states[1]
    assert watched != two
    for states in [one, two, five], [one, watched, five]:
        assert compare(changed(good, 0, states=states), 0).status == "STALE"


def test_stale_when_a_stop_is_dropped_from_the_middle(ride):
    graph, track = ride(None)
    ride(timetable(graph, {}))
    three = tracked(at(-1900, 0), at(-500, 0), at(3000, 0), at(5000, 0), heading=90).track
    a, b, c = left_in(three)
    assert compare(three, 0).status == "SAME"
    assert compare(three, 0, [a, c]).status == compare(three, 0, [c, b]).status == "STALE"


@pytest.mark.parametrize("name", ["is_drivable", "ends_near", "remake_path"])
def test_slow_comparison_times_out(ride, monkeypatch, name):
    graph, track = ride(None)
    ride(slower_than_the_detour(graph, 400))
    monkeypatch.setattr(service, "TIME_LIMIT_SECONDS", .3)
    real = getattr(service, name)
    monkeypatch.setattr(service, name, lambda *args: time.sleep(.4) or real(*args))
    assert compare(track, 500).status == "TIMEOUT"


def test_comparison_times_out_behind_other_routes(ride, monkeypatch):
    graph, track = ride(None)
    ride(slower_than_the_detour(graph, 400))
    monkeypatch.setattr(service, "TIME_LIMIT_SECONDS", .2)
    gate = threading.Event()
    try:
        for _ in range(service.SHORT_AT_ONCE):
            service._short.submit(gate.wait, 5)
        assert compare(track, 500).status == "TIMEOUT"
    finally:
        gate.set()


def test_broken_comparison_is_an_error(ride, monkeypatch):
    graph, track = ride(None)
    ride(slower_than_the_detour(graph, 400))
    monkeypatch.setattr(service, "find_path", lambda *args, **kwargs: 1 / 0)
    assert compare(track, 500).status == "ERROR"


@pytest.mark.parametrize("seed", range(3))
def test_fresh_tracks_are_never_stale(build, use_map, monkeypatch, seed):
    graph = town(use_map)
    now = random_timetable(graph, seed)
    monkeypatch.setattr(service.traffic, "_current", now)
    pick = random.Random(seed)
    spots = [engine.cut(edge, pick.random(), 1)[0] for edge in graph.edges]
    compared = []
    for _ in range(60):
        track = tracked(*pick.sample(spots, pick.choice([2, 3, 4]))).track
        if not track:
            continue
        ends = [0.0]
        for path in drive(graph, track, now):
            ends.append(ends[-1] + path.meters)
        for done, (begin, end) in enumerate(zip(ends, ends[1:])):
            out = compare(track, pick.uniform(round(begin), max(begin, round(end))),
                          left_in(track, len(track.legs) - done))
            compared.append(out.status)
            if out.route:
                assert compare(out.route.track, 0).status in ("SAME", "FASTER")
    assert {"SAME"} <= set(compared) <= {"SAME", "FASTER"}
