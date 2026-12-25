import asyncio
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from navigation import service
from navigation.engine import find_path
from navigation.schemas import PickupEtasIn, RouteIn
from test_nav_engine import (
    AROUND, BLOCK, CROSS, CROSS_WAYS, DIVIDED, at, block, build, divided)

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


def route(origin, *stops, heading=None):
    names = [f"p{i}" for i in range(len(stops))]
    *waypoints, destination = [point(n, s) for n, s in zip(names, stops)]
    body = RouteIn(depart_at=DEPART, origin=point("start", origin, heading_degrees=heading),
                   waypoints=waypoints, destination=destination)
    return asyncio.run(service.calculate_route(body))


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
    assert out.maneuvers == []


def test_waypoint_keeps_restriction(use_map):
    use_map(CROSS, CROSS_WAYS, restrictions=[("no_left_turn", 1, "o", 2)])
    direct = route(at(-200, 0), at(0, 200), heading=90)
    stopped = route(at(-200, 0), at(-100, 0), at(0, 200), heading=90)
    assert stopped.distance_meters == direct.distance_meters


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
    monkeypatch.setattr(service, "find_path", lambda *args, **kwargs: slow)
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


def test_one_driver_error_keeps_the_rest(use_map, monkeypatch):
    use_map(BLOCK, block())
    broken = at(100, 0)

    def fail_one(graph, origin, *args, **kwargs):
        if origin == broken:
            raise RuntimeError("고장")
        return find_path(graph, origin, *args, **kwargs)

    monkeypatch.setattr(service, "find_path", fail_one)
    results = etas(at(500, 0), (broken, None), (at(-100, 0), None))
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
    now = [0.0]

    def two_seconds_each(*args, **kwargs):
        now[0] += 2
        return find_path(*args, **kwargs)

    monkeypatch.setattr(service.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(service, "find_path", two_seconds_each)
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
