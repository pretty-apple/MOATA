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
from navigation.engine import RoadEnd, find_path
from navigation.graph import (
    EAST, NORTH, SOUTH, WEST, Graph, LatLng, distance_meters, load_graph)
from navigation.guidance import make_maneuvers
from navigation.schemas import (
    Coordinate, Leg, Maneuver, PickupEta, PickupEtasIn, PickupEtasOut, RouteIn, RouteOut,
    RoutePoint)

log = logging.getLogger("uvicorn.error")

TIME_LIMIT_SECONDS = 3  # 기다린 시간도 포함한다
LONG_METERS = 12_000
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


async def calculate_route(req: RouteIn, now: traffic.Traffic | None = None) -> RouteOut:
    deadline = time.monotonic() + TIME_LIMIT_SECONDS
    stops = list(map(_where, _stops(req)))
    is_long = sum(map(distance_meters, stops, stops[1:])) >= LONG_METERS
    try:
        return await asyncio.get_running_loop().run_in_executor(
            _long if is_long else _short, _calculate_route, req, now, deadline)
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
    # 기사마다 탐색해 오래 걸리므로 긴 탐색과 같은 자리에서 계산한다
    return await asyncio.get_running_loop().run_in_executor(
        _long, _estimate_pickup_etas, req, time.monotonic() + TIME_LIMIT_SECONDS)


def _estimate_pickup_etas(req: PickupEtasIn, deadline: float) -> PickupEtasOut:
    results = [PickupEta(driver_id=c.driver_id, vehicle_id=c.vehicle_id,
                         pickup_point_id=req.pickup.pickup_point_id, status="ERROR")
               for c in req.candidates]
    try:
        graph = _graph()
    except Exception:
        log.exception("도로 파일을 읽지 못함")
        return PickupEtasOut(results=results)
    now = _traffic_for(graph)
    pickup = _where(req.pickup)
    nearest_first = sorted(range(len(results)), key=lambda i: distance_meters(
        _where(req.candidates[i]), pickup))
    for i in nearest_first:
        candidate, result = req.candidates[i], results[i]
        if not _in_region(candidate) or not _in_region(req.pickup):
            result.status = "NO_ROUTE"
            continue
        try:
            path = find_path(graph, _where(candidate), pickup,
                             candidate.heading_degrees, deadline, traffic=now)
            if path is None:
                result.status = "NO_ROUTE"
                continue
            seconds = round(path.seconds)
            eta = utc_z(req.depart_at + timedelta(seconds=seconds))
        except TimeoutError:
            result.status = "TIMEOUT"
            continue
        except Exception:
            log.exception("기사 도착 시간 계산 실패")
            continue
        result.status = "OK"
        result.distance_meters = round(path.meters)
        result.duration_seconds = seconds
        result.eta = eta
    return PickupEtasOut(results=results)
