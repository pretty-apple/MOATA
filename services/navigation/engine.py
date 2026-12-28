import heapq
import math
import time
from dataclasses import dataclass, replace

from navigation.graph import (
    METERS_PER_DEGREE, Edge, Graph, LatLng, cell_of, distance_meters, is_reverse)
from navigation.roads import NO_AREA
from navigation.traffic import Traffic

MAX_SNAP_METERS = 300
MAX_HEADING_SNAP_METERS = 50
SERVICE_ENTRY_PENALTY_SECONDS = 60
UTURN_PENALTY_SECONDS = 60


@dataclass(frozen=True)
class RoadEnd:
    edge_id: int
    fraction: float
    state: int


@dataclass(frozen=True)
class Path:
    meters: float
    seconds: float
    points: list[LatLng]
    edge_ids: list[int]
    end: RoadEnd
    turns_at_start: bool = False


def find_path(graph: Graph, origin: LatLng | RoadEnd, destination: LatLng,
              heading: int | None = None, deadline: float | None = None,
              use_astar: bool = True, traffic: Traffic | None = None) -> Path | None:
    starts, ends = _snap_both(graph, origin, destination, heading, deadline)
    if not starts or not ends:
        return None
    if isinstance(origin, RoadEnd):
        starts = {origin.state: origin.fraction}
    found = (_search(graph, starts, ends, None, deadline, use_astar, traffic)
             or _search(graph, starts, ends, SERVICE_ENTRY_PENALTY_SECONDS, deadline,
                        use_astar, traffic))
    if not found:
        return None
    path = None
    if isinstance(origin, RoadEnd):
        path = _turn_at_stop(graph, found, origin, ends, traffic)
    path = path or _make_path(graph, found, starts[found[0]], ends, traffic)
    _check_deadline(deadline)
    return path


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() > deadline:
        raise TimeoutError("길찾기 시간이 초과됐다")


def _seconds(graph: Graph, traffic: Traffic | None, edge_id: int, begin: float,
             finish: float) -> float:
    if traffic:
        return traffic.between(edge_id, begin, finish)
    return graph.edges.seconds[edge_id] * (finish - begin)


def _edge_of(graph: Graph, state: int) -> int:
    extra = state - len(graph.edges)
    return state if extra < 0 else graph.turn_states[extra]


def _snap_both(graph: Graph, origin: LatLng | RoadEnd, destination: LatLng,
               heading: int | None, deadline: float | None):
    def snap_origin(extra: set[int]) -> dict[int, float]:
        if isinstance(origin, RoadEnd):
            return {origin.edge_id: origin.fraction}
        return _snap(graph, origin, extra, heading, deadline)

    one_way_ends = graph.leads_in | graph.leads_out
    starts = snap_origin(one_way_ends)
    ends = _snap(graph, destination, one_way_ends, None, deadline)
    if _connects_outside_main(graph, starts, ends, deadline):
        return starts, ends
    return (snap_origin(graph.leads_in),
            _snap(graph, destination, graph.leads_out, None, deadline))


def _connects_outside_main(graph: Graph, starts: dict[int, float],
                           ends: dict[int, float], deadline: float | None) -> bool:
    if any(ends.get(edge_id, -1) >= fraction for edge_id, fraction in starts.items()):
        return True
    stack = [edge_id for edge_id in starts if not graph.main[edge_id]]
    seen: set[int] = set()
    while stack:
        _check_deadline(deadline)
        for next_id in graph.next_edges[stack.pop()]:
            if next_id in ends:
                return True
            if next_id not in seen and not graph.main[next_id]:
                seen.add(next_id)
                stack.append(next_id)
    return False


def _snap(graph: Graph, point: LatLng, extra: set[int], heading: int | None,
          deadline: float | None) -> dict[int, float]:
    _check_deadline(deadline)
    row, col = cell_of(point)
    nearby = {edge_id for r in (row - 1, row, row + 1) for c in (col - 1, col, col + 1)
              for edge_id in graph.cells.get((r, c), ())}
    found = []
    for edge_id in nearby:
        _check_deadline(deadline)
        if not graph.main[edge_id] and edge_id not in extra:
            continue
        meters, fraction, bearing = _project(graph.edges.points(edge_id), point)
        if meters <= MAX_SNAP_METERS:
            found.append((meters, edge_id, fraction, bearing))
    if heading is not None:
        found = [f for f in found
                 if f[0] <= MAX_HEADING_SNAP_METERS
                 and abs((f[3] - heading + 180) % 360 - 180) <= 90] or found
    if not found:
        return {}
    nearest = min(found)[0]
    return {edge_id: fraction for meters, edge_id, fraction, _ in found
            if meters <= nearest + 0.01}


def _project(points: tuple[LatLng, ...], point: LatLng) -> tuple[float, float, float]:
    lng_scale = METERS_PER_DEGREE * math.cos(math.radians(point[0]))
    local = [((lng - point[1]) * lng_scale, (lat - point[0]) * METERS_PER_DEGREE)
             for lat, lng in points]
    best = (math.inf, 0.0, 0.0)
    along = 0.0
    for (x, y), (x2, y2) in zip(local, local[1:]):
        dx, dy = x2 - x, y2 - y
        length = math.hypot(dx, dy)
        if length == 0:
            continue
        ratio = min(1.0, max(0.0, -(x * dx + y * dy) / length**2))
        meters = math.hypot(x + dx * ratio, y + dy * ratio)
        if meters < best[0]:
            best = meters, along + length * ratio, math.degrees(math.atan2(dx, dy))
        along += length
    return best[0], best[1] / along if along else 0.0, best[2]


def _search(graph: Graph, starts: dict[int, float], ends: dict[int, float],
            entry_penalty: float | None, deadline: float | None,
            use_astar: bool, traffic: Traffic | None) -> list[int] | None:
    edges, turns, uturns, turn_states = (
        graph.edges, graph.turns, graph.uturns, graph.turn_states)
    areas, lats, lngs, first_points = edges.areas, edges.lats, edges.lngs, edges.first_points
    first_next, next_ids = graph.next_edges.first, graph.next_edges.values
    road_seconds = traffic.seconds if traffic else edges.seconds
    count = len(edges)
    end_areas = {areas[i] for i in ends}
    best: dict[int, float] = {}
    came_from: dict[int, tuple[int, bool]] = {}
    done: set[int] = set()
    queue: list[tuple[float, int, int, bool, float]] = []
    ENTER, ARRIVE = 0, 1
    lat_seconds = METERS_PER_DEGREE / (traffic or graph).top_speed
    lng_seconds = lat_seconds * graph.min_lng_scale
    targets = [cut(edges[i], fraction, 1)[0] for i, fraction in ends.items()]

    def remaining(edge_id: int) -> float:
        if not use_astar:
            return 0.0
        last = first_points[edge_id + 1] - 1
        lat, lng = lats[last], lngs[last]
        return min([math.hypot((lat - a) * lat_seconds, (lng - b) * lng_seconds)
                    for a, b in targets])

    def leave(state: int, edge_id: int, cost: float, is_start: bool) -> None:
        area = areas[edge_id]
        special = turns.get(state)
        ahead = remaining(edge_id)
        if special is None:
            special = next_ids[first_next[edge_id]:first_next[edge_id + 1]]
        for next_state in special:
            next_id = next_state if next_state < count else turn_states[next_state - count]
            next_cost = cost
            if (state, next_state) in uturns:
                next_cost += UTURN_PENALTY_SECONDS
            next_area = areas[next_id]
            if next_area != NO_AREA and next_area != area:
                if entry_penalty is not None:
                    next_cost += entry_penalty
                elif next_area not in end_areas:
                    continue
            if next_cost < best.get(next_state, math.inf):
                best[next_state] = next_cost
                came_from[next_state] = state, is_start
                heapq.heappush(queue, (next_cost + ahead, ENTER, next_state, False,
                                       next_cost))

    for state, fraction in starts.items():
        edge_id = _edge_of(graph, state)
        if ends.get(edge_id, -1) >= fraction:
            cost = _seconds(graph, traffic, edge_id, fraction, ends[edge_id])
            heapq.heappush(queue, (cost, ARRIVE, state, True, cost))
        leave(state, edge_id, _seconds(graph, traffic, edge_id, fraction, 1), True)

    pops = 0
    while queue:
        if pops % 1024 == 0:
            _check_deadline(deadline)
        pops += 1
        _, kind, state, is_start, cost = heapq.heappop(queue)
        edge_id = _edge_of(graph, state)
        if kind == ARRIVE:
            route = [state]
            while not is_start:
                state, is_start = came_from[state]
                route.append(state)
            return route[::-1]
        if state in done:
            continue
        done.add(state)
        if edge_id in ends:
            arrival = cost + _seconds(graph, traffic, edge_id, 0, ends[edge_id])
            heapq.heappush(queue, (arrival, ARRIVE, state, False, arrival))
        leave(state, edge_id, cost + road_seconds[edge_id], False)
    return None


def _turn_at_stop(graph: Graph, states: list[int], origin: RoadEnd,
                  ends: dict[int, float], traffic: Traffic | None) -> Path | None:
    edges = [graph.edges[_edge_of(graph, state)] for state in states]
    for size in range(1, len(edges) // 2 + 1):
        there, back = edges[:size], edges[size:size * 2]
        if any(edge.service_area is None for edge in there):
            return None
        if all(map(is_reverse, there, reversed(back))):
            break
    else:
        return None
    start = 1 - origin.fraction
    rest = states[size * 2 - 1:]
    if len(rest) == 1 and ends[_edge_of(graph, rest[0])] < start:
        return None
    path = _make_path(graph, rest, start, ends, traffic)
    here = cut(there[0], origin.fraction, 1)[0]
    return replace(path, points=[here, *path.points[1:]], turns_at_start=True)


def _make_path(graph: Graph, states: list[int], start: float,
               ends: dict[int, float], traffic: Traffic | None) -> Path:
    edge_ids = [_edge_of(graph, state) for state in states]
    end = ends[edge_ids[-1]]
    meters = seconds = 0.0
    points: list[LatLng] = []
    last = len(edge_ids) - 1
    for i, edge_id in enumerate(edge_ids):
        edge = graph.edges[edge_id]
        begin = start if i == 0 else 0.0
        finish = end if i == last else 1.0
        meters += edge.meters * (finish - begin)
        seconds += _seconds(graph, traffic, edge_id, begin, finish)
        piece = cut(edge, begin, finish)
        points += piece[1:] if points and points[-1] == piece[0] else piece
    return Path(meters, seconds, points, edge_ids,
                RoadEnd(edge_ids[-1], end, states[-1]))


def cut(edge: Edge, begin: float, finish: float) -> list[LatLng]:
    if begin == 0 and finish == 1:
        return list(edge.points)
    marks = [0.0]
    for a, b in zip(edge.points, edge.points[1:]):
        marks.append(marks[-1] + distance_meters(a, b))
    low, high = begin * marks[-1], finish * marks[-1]

    def point_at(mark: float) -> LatLng:
        for i in range(1, len(marks)):
            if mark <= marks[i] and marks[i] > marks[i - 1]:
                ratio = (mark - marks[i - 1]) / (marks[i] - marks[i - 1])
                a, b = edge.points[i - 1], edge.points[i]
                return a[0] + (b[0] - a[0]) * ratio, a[1] + (b[1] - a[1]) * ratio
        return edge.points[-1]

    inside = [p for p, m in zip(edge.points, marks) if low < m < high]
    return [point_at(low), *inside, point_at(high)]
