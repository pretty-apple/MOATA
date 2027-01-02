import asyncio
import logging
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import cache

from core.http import utc_z
from navigation import traffic
from navigation.engine import (
    Path, RoadEnd, check_deadline, drive_along, ends_near, find_path, find_paths_to,
    is_drivable, remake_path, road_end, turns_back)
from navigation.graph import (
    EAST, NORTH, SOUTH, WEST, Graph, LatLng, distance_meters, load_graph)
from navigation.guidance import make_maneuvers
from navigation.schemas import (
    Coordinate, FasterRouteOut, Leg, Maneuver, PickupEta, PickupEtasIn, PickupEtasOut, RouteIn,
    RouteOut, RoutePoint, Status, Track, TrackedRoute, TrackLeg)

log = logging.getLogger("uvicorn.error")

TIME_LIMIT_SECONDS = 3  # 기다린 시간도 포함한다
LONG_METERS = 12_000
MANY_WAYPOINTS = 10
SHORT_AT_ONCE = 2

SAVED_SECONDS = 180
SPLIT_METERS = 300
BACK_METERS = 10

Jam = tuple[str, float]

# 긴 탐색은 하나에 약 50MiB를 쓰고, 함께 돌려도 빨라지지 않아 한 번에 하나만 계산한다.
# 짧은 탐색은 그 뒤에서 기다리지 않게 따로 둔다
_long = ThreadPoolExecutor(1, "nav-long")
_short = ThreadPoolExecutor(SHORT_AT_ONCE, "nav-short")

_load_lock = threading.Lock()


@cache
def _load(path: str) -> Graph:
    return load_graph(path)


def _graph() -> Graph:
    with _load_lock:
        return _load(os.environ["NAV_GRAPH_FILE"])


async def prepare() -> None:
    path = os.environ.get("NAV_GRAPH_FILE")
    if not path:
        log.warning("NAV_GRAPH_FILE이 없어 길찾기를 쓸 수 없음")
        return
    try:
        graph = await asyncio.to_thread(_graph)
    except Exception:
        log.exception("도로 파일을 읽지 못함")
        return
    traffic.start(graph, path)


def _traffic_for(graph: Graph) -> traffic.Traffic | None:
    now = traffic.current()
    return now if now and now.graph_version == graph.version else None


def _where(point: Coordinate) -> LatLng:
    return point.lat, point.lng


def _in_region(point: Coordinate) -> bool:
    return SOUTH <= point.lat <= NORTH and WEST <= point.lng <= EAST


async def congested(road_name: str, kmh: float) -> traffic.Traffic:
    def make() -> traffic.Traffic:
        graph = _graph()
        return traffic.with_congestion(graph, _traffic_for(graph), road_name, kmh)

    return await asyncio.to_thread(make)


async def _run(pool: ThreadPoolExecutor, deadline: float, work, *args):
    """제한 시간까지 시작하지 못하면 TimeoutError. 시작한 계산은 스스로 제한을 지켜 곧 끝난다"""
    job = pool.submit(work, *args)
    waiting = asyncio.wrap_future(job)
    try:
        await asyncio.wait([waiting], timeout=deadline - time.monotonic())
        if job.cancel():  # 시작하지 않은 것만 취소된다
            raise TimeoutError
        return await waiting
    finally:
        waiting.cancel()


def _is_long(req: RouteIn) -> bool:
    if len(req.waypoints) > MANY_WAYPOINTS:  # 거리를 재느라 다른 요청을 막지 않는다
        return True
    stops = list(map(_where, _stops(req)))
    return sum(map(distance_meters, stops, stops[1:])) >= LONG_METERS


async def calculate_route(req: RouteIn, now: traffic.Traffic | None = None) -> RouteOut:
    return await _answer(RouteOut, _calculate_route, req, now)


async def calculate_tracked_route(req: RouteIn, jam: Jam | None = None) -> TrackedRoute:
    return await _answer(TrackedRoute, _calculate_tracked_route, req, jam)


async def _answer[T: RouteOut](kind: type[T], work, req: RouteIn, seen) -> T:
    deadline = time.monotonic() + TIME_LIMIT_SECONDS
    try:
        return await _run(_long if _is_long(req) else _short, deadline, work, req, seen, deadline)
    except TimeoutError:
        return kind(status="TIMEOUT")
    except Exception:
        log.exception("경로 계산 실패")
        return kind(status="ERROR")


def _stops(req: RouteIn) -> list[RoutePoint]:
    return [req.origin, *req.waypoints, req.destination]


def _calculate_route(req: RouteIn, now: traffic.Traffic | None, deadline: float) -> RouteOut:
    graph = _graph()
    now = now or _traffic_for(graph)
    paths = _find_paths(graph, req, now, deadline)
    return _make_route(graph, _stops(req), paths, now) if paths else RouteOut(status="NO_ROUTE")


def _calculate_tracked_route(req: RouteIn, jam: Jam | None, deadline: float) -> TrackedRoute:
    graph = _graph()
    now = _traffic_with(graph, jam)
    paths = _find_paths(graph, req, now, deadline)
    if not paths:
        return TrackedRoute(status="NO_ROUTE")
    return _add_track(graph, _stops(req), paths, _make_route(graph, _stops(req), paths, now))


def _traffic_with(graph: Graph, jam: Jam | None) -> traffic.Traffic | None:
    now = _traffic_for(graph)
    return traffic.with_congestion(graph, now, *jam) if jam else now


def _find_paths(graph: Graph, req: RouteIn, now: traffic.Traffic | None,
                deadline: float, split: RoadEnd | None = None) -> list[Path] | None:
    stops = _stops(req)
    if not all(map(_in_region, stops)):
        return None
    here: LatLng | RoadEnd = split or _where(req.origin)
    heading, is_stop = req.origin.heading_degrees, split is None
    paths = []
    for stop in stops[1:]:
        path = find_path(graph, here, _where(stop), heading, deadline, traffic=now, is_stop=is_stop,
                         arrival_heading=stop.heading_degrees)
        if path is None:
            return None
        paths.append(path)
        here, heading, is_stop = path.end, None, True
    return paths


def _add_track(graph: Graph, stops: list[RoutePoint], paths: list[Path],
               route: RouteOut) -> TrackedRoute:
    legs = [TrackLeg(to=stop.point_id, lat=stop.lat, lng=stop.lng, begin=path.begin,
                     finish=path.end.fraction, states=path.states)
            for stop, path in zip(stops[1:], paths)]
    return TrackedRoute(**dict(route), track=Track(
        map_version=graph.map_version, legs=legs, turns_at_start=paths[0].turns_at_start))


def _make_legs(stops: list[RoutePoint], paths: list[Path]) -> list[Leg]:
    return [Leg(from_=start.point_id, to=stop.point_id, distance_meters=round(path.meters),
                duration_seconds=round(path.seconds))
            for start, stop, path in zip(stops, stops[1:], paths)]


def _make_route(graph: Graph, stops: list[RoutePoint], paths: list[Path],
                now: traffic.Traffic | None) -> RouteOut:
    legs = _make_legs(stops, paths)
    line: list[LatLng] = []
    maneuvers: list[Maneuver] = []
    driven = 0.0
    for stop, path in zip(stops[1:], paths):
        maneuvers += make_maneuvers(graph, path, stop.point_id, driven)
        driven += path.meters
        for point in path.points:
            if not line or point != line[-1]:
                line.append(point)
    return RouteOut(
        status="OK",
        distance_meters=sum(leg.distance_meters for leg in legs),
        duration_seconds=sum(leg.duration_seconds for leg in legs),
        legs=legs,
        polyline=[Coordinate(lat=lat, lng=lng) for lat, lng in line],
        maneuvers=maneuvers,
        traffic_at=utc_z(now.observed_at) if now else None)


@dataclass(frozen=True)
class Ride:
    graph: Graph
    req: RouteIn
    legs: list[TrackLeg]
    turns_at_start: bool


async def find_faster_route(goals: list[RoutePoint], track: Track, along_meters: float,
                            jam: Jam | None = None) -> FasterRouteOut:
    deadline = time.monotonic() + TIME_LIMIT_SECONDS
    try:
        ride = await _run(_short, deadline, _follow, goals, track, along_meters, deadline)
        if ride is None:
            return FasterRouteOut(status="STALE")
        return await _run(_long if _is_long(ride.req) else _short, deadline,
                          _compare, ride, jam, deadline)
    except TimeoutError:
        return FasterRouteOut(status="TIMEOUT")
    except Exception:
        log.exception("빠른 길 비교 실패")
        return FasterRouteOut(status="ERROR")


def _follow(goals: list[RoutePoint], track: Track, along_meters: float,
            deadline: float) -> Ride | None:
    graph, legs, done = _graph(), track.legs, len(track.legs) - len(goals)
    if track.map_version != graph.map_version or done < 0:
        return None
    if ([(leg.to, *_where(leg)) for leg in legs[done:]]
            != [(goal.point_id, *_where(goal)) for goal in goals]):
        return None
    start, end, is_turned = 0.0, None, track.turns_at_start and done == 0
    for number, leg in enumerate(legs):
        if not is_drivable(graph, leg.states, leg.begin, leg.finish, deadline):
            return None
        if end and (end.state, end.fraction) != (leg.states[0], leg.begin):
            if not turns_back(graph, end, leg.states[0], leg.begin):
                return None
            is_turned = is_turned or number == done
        end = road_end(graph, leg.states[-1], leg.finish)
        if number < done:
            start += drive_along(graph, leg.states, leg.begin, leg.finish)[2]
        elif not ends_near(graph, end, _where(leg), deadline):
            return None
    leg = legs[done]
    length = drive_along(graph, leg.states, leg.begin, leg.finish)[2]
    if not start - BACK_METERS <= along_meters <= math.ceil(start + length):
        return None
    index, fraction, driven = drive_along(graph, leg.states, leg.begin, leg.finish,
                                          max(0.0, along_meters - start))
    states = leg.states[index:]
    lat, lng = remake_path(graph, states[:1], fraction, fraction, None).points[0]
    req = RouteIn(depart_at=datetime.now(timezone.utc),
                  origin=RoutePoint(point_id="start", lat=lat, lng=lng),
                  waypoints=goals[:-1], destination=goals[-1])
    here = leg.model_copy(update={"begin": fraction, "states": states})
    return Ride(graph, req, [here, *legs[done + 1:]], is_turned and driven < 1)


def _compare(ride: Ride, jam: Jam | None, deadline: float) -> FasterRouteOut:
    graph, stops = ride.graph, _stops(ride.req)
    now = _traffic_with(graph, jam)
    if now is None:
        return FasterRouteOut(status="NO_TRAFFIC")
    paths = []
    for leg in ride.legs:
        paths.append(remake_path(graph, leg.states, leg.begin, leg.finish, now))
        check_deadline(deadline)
    same = FasterRouteOut(status="SAME", current_legs=_make_legs(stops, paths),
                          traffic_at=utc_z(now.observed_at))
    first = ride.legs[0]
    index, fraction, driven = drive_along(graph, first.states, first.begin, first.finish,
                                          SPLIT_METERS)
    if driven < SPLIT_METERS:
        return same
    found = _find_paths(graph, ride.req, now, deadline,
                        road_end(graph, first.states[index], fraction))
    if not found:
        return same
    joined = remake_path(graph, [*first.states[:index], *found[0].states], first.begin,
                         found[0].end.fraction, now)
    found[0] = replace(joined, turns_at_start=ride.turns_at_start)
    saved = math.floor(sum(p.seconds for p in paths) - sum(p.seconds for p in found) + 1e-6)
    if saved < SAVED_SECONDS:
        return same
    route = _add_track(graph, stops, found, _make_route(graph, stops, found, now))
    check_deadline(deadline)
    return same.model_copy(update={"status": "FASTER", "saved_seconds": saved, "route": route})


async def estimate_pickup_etas(req: PickupEtasIn) -> PickupEtasOut:
    # 넓게 탐색해 메모리와 시간을 많이 쓰므로 긴 탐색과 같은 자리에서 계산한다
    deadline = time.monotonic() + TIME_LIMIT_SECONDS
    try:
        return await _run(_long, deadline, _estimate_pickup_etas, req, deadline)
    except TimeoutError:
        return PickupEtasOut(results=_etas(req, "TIMEOUT"))


def _etas(req: PickupEtasIn, status: Status) -> list[PickupEta]:
    return [PickupEta(driver_id=c.driver_id, vehicle_id=c.vehicle_id,
                      pickup_point_id=req.pickup.pickup_point_id, status=status)
            for c in req.candidates]


def _estimate_pickup_etas(req: PickupEtasIn, deadline: float) -> PickupEtasOut:
    results = _etas(req, "ERROR")
    try:
        graph = _graph()
    except Exception:
        log.exception("도로 파일을 읽지 못함")
        return PickupEtasOut(results=results)
    asked = []
    for candidate, result in zip(req.candidates, results):
        if _in_region(candidate) and _in_region(req.pickup):
            asked.append((candidate, result))
        else:
            result.status = "NO_ROUTE"
    left = dict(enumerate(asked))
    try:
        for number, path in find_paths_to(
                graph, [(_where(c), c.heading_degrees) for c, _ in asked],
                _where(req.pickup), deadline, _traffic_for(graph), req.pickup.heading_degrees):
            _, result = left.pop(number)
            if path is None:
                result.status = "NO_ROUTE"
            else:
                _fill_eta(result, req, path)
    except TimeoutError:
        for _, result in left.values():
            result.status = "TIMEOUT"
    except Exception:
        log.exception("기사 도착 시간 계산 실패")
    return PickupEtasOut(results=results)


def _fill_eta(result: PickupEta, req: PickupEtasIn, path: Path) -> None:
    seconds = round(path.seconds)
    try:
        result.eta = utc_z(req.depart_at + timedelta(seconds=seconds))
    except OverflowError:
        log.exception("기사 도착 시각이 날짜 범위를 넘음")
        return
    result.status = "OK"
    result.distance_meters = round(path.meters)
    result.duration_seconds = seconds
