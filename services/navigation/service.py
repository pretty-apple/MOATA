import asyncio
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from functools import cache

from core.http import utc_z
from navigation import traffic
from navigation.engine import Path, RoadEnd, find_path, find_paths_to
from navigation.graph import (
    EAST, NORTH, SOUTH, WEST, Graph, LatLng, distance_meters, load_graph)
from navigation.guidance import make_maneuvers
from navigation.schemas import (
    Coordinate, Leg, Maneuver, PickupEta, PickupEtasIn, PickupEtasOut, RouteIn, RouteOut,
    RoutePoint, Status)

log = logging.getLogger("uvicorn.error")

TIME_LIMIT_SECONDS = 3  # 기다린 시간도 포함한다
LONG_METERS = 12_000
MANY_WAYPOINTS = 10
SHORT_AT_ONCE = 2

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
    deadline = time.monotonic() + TIME_LIMIT_SECONDS
    try:
        return await _run(_long if _is_long(req) else _short, deadline,
                          _calculate_route, req, now, deadline)
    except TimeoutError:
        return RouteOut(status="TIMEOUT")
    except Exception:
        log.exception("경로 계산 실패")
        return RouteOut(status="ERROR")


def _stops(req: RouteIn) -> list[RoutePoint]:
    return [req.origin, *req.waypoints, req.destination]


def _calculate_route(req: RouteIn, now: traffic.Traffic | None, deadline: float) -> RouteOut:
    graph = _graph()
    now = now or _traffic_for(graph)
    stops = _stops(req)
    if not all(map(_in_region, stops)):
        return RouteOut(status="NO_ROUTE")
    here: LatLng | RoadEnd = _where(req.origin)
    heading = req.origin.heading_degrees
    legs: list[Leg] = []
    line: list[LatLng] = []
    maneuvers: list[Maneuver] = []
    driven = 0.0
    for start, stop in zip(stops, stops[1:]):
        path = find_path(graph, here, _where(stop), heading, deadline, traffic=now)
        if path is None:
            return RouteOut(status="NO_ROUTE")
        legs.append(Leg(from_=start.point_id, to=stop.point_id,
                        distance_meters=round(path.meters),
                        duration_seconds=round(path.seconds)))
        maneuvers += make_maneuvers(graph, path, stop.point_id, driven)
        driven += path.meters
        for point in path.points:
            if not line or point != line[-1]:
                line.append(point)
        here, heading = path.end, None
    return RouteOut(
        status="OK",
        distance_meters=sum(leg.distance_meters for leg in legs),
        duration_seconds=sum(leg.duration_seconds for leg in legs),
        legs=legs,
        polyline=[Coordinate(lat=lat, lng=lng) for lat, lng in line],
        maneuvers=maneuvers,
        traffic_at=utc_z(now.observed_at) if now else None)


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
