import asyncio
import gzip
import heapq
import json
import logging
import math
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import cache
from pathlib import Path

log = logging.getLogger("uvicorn.error")

MAP_FILE = Path(__file__).with_name("walk_jamsil.json.gz")
SCALE = 10 ** 7
SOUTH, NORTH = 37.49, 37.54
WEST, EAST = 127.04, 127.15
WALK_SPEED, STAIRS_SPEED = 1.2, 0.6
STAIRS, CROSSING = 1, 2
SAME_PLACE_METERS = 10
SNAP_METERS = 150
METERS_PER_DEGREE = 111_195
LNG_SCALE = math.cos(math.radians((SOUTH + NORTH) / 2))

type Point = tuple[float, float]

_pool = ThreadPoolExecutor(2, "nav-walk")
_load_lock = threading.Lock()


@dataclass(frozen=True, slots=True)
class Edge:
    a: int
    b: int
    seconds: float
    is_crossing: bool


@dataclass(frozen=True, slots=True)
class WalkMap:
    points: list[Point]
    edges: list[Edge]
    links: dict[int, list[tuple[int, float]]]
    crossings: set[tuple[int, int]]
    cells: dict[tuple[int, int], list[int]]


@dataclass(frozen=True, slots=True)
class Spot:
    meters: float
    number: int
    ratio: float
    point: Point


def meters(a: Point, b: Point) -> float:
    lng_scale = math.cos(math.radians((a[0] + b[0]) / 2))
    return METERS_PER_DEGREE * math.hypot(b[0] - a[0], math.remainder(b[1] - a[1], 360) * lng_scale)


def _flat(point: Point) -> Point:
    return point[0] * METERS_PER_DEGREE, point[1] * METERS_PER_DEGREE * LNG_SCALE


def _cell(x: float, y: float) -> tuple[int, int]:
    return math.floor(x / SNAP_METERS), math.floor(y / SNAP_METERS)


@cache
def _read(path: Path) -> WalkMap:
    with gzip.open(path) as file:
        made = json.loads(file.read())
    points = [(lat / SCALE, lng / SCALE) for lat, lng in made["points"]]
    edges, links, crossings, cells = [], defaultdict(list), set(), defaultdict(list)
    for number, (a, b, mark) in enumerate(made["edges"]):
        seconds = meters(points[a], points[b]) / (STAIRS_SPEED if mark & STAIRS else WALK_SPEED)
        edges.append(Edge(a, b, seconds, bool(mark & CROSSING)))
        if mark & CROSSING:
            crossings |= {(a, b), (b, a)}
        links[a].append((b, seconds))
        links[b].append((a, seconds))
        (ax, ay), (bx, by) = _flat(points[a]), _flat(points[b])
        low, high = _cell(min(ax, bx), min(ay, by)), _cell(max(ax, bx), max(ay, by))
        for x in range(low[0], high[0] + 1):
            for y in range(low[1], high[1] + 1):
                cells[x, y].append(number)
    return WalkMap(points, edges, dict(links), crossings, dict(cells))


def _map() -> WalkMap:
    with _load_lock:
        return _read(MAP_FILE)


def _snap(walk_map: WalkMap, place: Point) -> Spot | None:
    x, y = _flat(place)
    row, column = _cell(x, y)
    numbers = {n for i in (-1, 0, 1) for j in (-1, 0, 1) for n in walk_map.cells.get((row + i, column + j), ())}
    best = None
    for number in sorted(numbers):
        edge = walk_map.edges[number]
        a, b = walk_map.points[edge.a], walk_map.points[edge.b]
        (ax, ay), (bx, by) = _flat(a), _flat(b)
        dx, dy = bx - ax, by - ay
        square = dx * dx + dy * dy
        ratio = min(1, max(0, ((x - ax) * dx + (y - ay) * dy) / square)) if square else 0
        off = math.hypot(ax + ratio * dx - x, ay + ratio * dy - y)
        if off <= SNAP_METERS and (best is None or off < best.meters):
            best = Spot(off, number, ratio, (a[0] + ratio * (b[0] - a[0]), a[1] + ratio * (b[1] - a[1])))
    return best


def _fastest(walk_map: WalkMap, start: Spot, end: Spot) -> tuple[float, list[Point], list[bool]] | None:
    first, last = walk_map.edges[start.number], walk_map.edges[end.number]
    if start.number == end.number:
        return abs(start.ratio - end.ratio) * first.seconds, [start.point, end.point], [first.is_crossing]
    finish = {last.a: end.ratio * last.seconds, last.b: (1 - end.ratio) * last.seconds}
    best = {first.a: start.ratio * first.seconds, first.b: (1 - start.ratio) * first.seconds}
    came: dict[int, int] = {}
    waiting = [(seconds, node) for node, seconds in best.items()]
    heapq.heapify(waiting)
    total, final = math.inf, None
    while waiting:
        seconds, node = heapq.heappop(waiting)
        if seconds >= total:
            break
        if seconds > best[node]:
            continue
        if node in finish and seconds + finish[node] < total:
            total, final = seconds + finish[node], node
        for other, more in walk_map.links[node]:
            if seconds + more < best.get(other, math.inf):
                best[other] = seconds + more
                came[other] = node
                heapq.heappush(waiting, (seconds + more, other))
    if final is None:
        return None
    nodes = [final]
    while nodes[-1] in came:
        nodes.append(came[nodes[-1]])
    nodes.reverse()
    return (total, [start.point, *(walk_map.points[node] for node in nodes), end.point],
            [first.is_crossing, *(pair in walk_map.crossings for pair in zip(nodes, nodes[1:])), last.is_crossing])


def _first_crossing(points: list[Point], are_crossings: list[bool]) -> dict | None:
    walked = 0.0
    for a, b, is_crossing in zip(points, points[1:], are_crossings):
        place = _rounded(a)
        if is_crossing and place != _rounded(b):
            return {**place, "meters": round(walked)}
        walked += meters(a, b)
    return None


def _rounded(point: Point) -> dict:
    return {"lat": round(point[0], 7), "lng": round(point[1], 7)}


def _find(here: Point, pickup: Point) -> dict:
    walk_map = _map()
    start, end = _snap(walk_map, here), _snap(walk_map, pickup)
    found = _fastest(walk_map, start, end) if start and end else None
    if not found:
        return {"status": "NO_ROUTE", "walk_seconds": None, "polyline": None}
    seconds, points, are_crossings = found
    line = []
    for point in map(_rounded, points):
        if not line or point != line[-1]:
            line.append(point)
    if len(line) == 1:
        line.append(dict(line[0]))
    return _ok(seconds + (start.meters + end.meters) / WALK_SPEED, line, _first_crossing(points, are_crossings))


def _ok(seconds: float, line: list[dict], crossing: dict | None = None) -> dict:
    return {"status": "OK", "walk_seconds": round(seconds), "polyline": line, "crossing": crossing}


def _place(value: dict) -> Point:
    lat, lng = (value.get("lat"), value.get("lng")) if isinstance(value, dict) else (None, None)
    for number, limit in (lat, 90), (lng, 180):
        if type(number) not in (int, float) or not -limit <= number <= limit:
            raise ValueError("좌표가 없거나 올바르지 않음")
    return lat, lng


def _in_area(place: Point) -> bool:
    return SOUTH <= place[0] <= NORTH and WEST <= place[1] <= EAST


async def find_walk_route(here: dict, pickup: dict) -> dict | None:
    start, end = _place(here), _place(pickup)
    straight = meters(start, end)
    if straight <= SAME_PLACE_METERS:
        return _ok(straight / WALK_SPEED, [{"lat": lat, "lng": lng} for lat, lng in (start, end)])
    if not (_in_area(start) and _in_area(end)):
        log.warning("도보 지도 범위 밖이라 경로를 찾지 않음")
        return None
    try:
        return await asyncio.get_running_loop().run_in_executor(_pool, _find, start, end)
    except Exception as e:
        log.warning("도보 경로를 계산하지 못함: %s", type(e).__name__)
        return None
