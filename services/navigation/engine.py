import heapq
import math
import time
from array import array
from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace

from navigation.graph import (
    METERS_PER_DEGREE, Edge, Graph, LatLng, cell_of, distance_meters, is_reverse)
from navigation.roads import NO_AREA
from navigation.traffic import Traffic

MAX_SNAP_METERS = 300
MAX_HEADING_SNAP_METERS = 50
MAX_ARRIVAL_TURN_DEGREES = 60
SERVICE_ENTRY_PENALTY_SECONDS = 60
UTURN_PENALTY_SECONDS = 60
CHECK_EVERY = 1024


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
    states: list[int] = field(default_factory=list)
    begin: float = 0.0


def find_path(graph: Graph, origin: LatLng | RoadEnd, destination: LatLng,
              heading: int | None = None, deadline: float | None = None,
              use_astar: bool = True, traffic: Traffic | None = None,
              is_stop: bool = True, arrival_heading: int | None = None) -> Path | None:
    starts, ends = _snap_both(graph, origin, _snap_end(graph, destination, deadline, arrival_heading),
                              heading, deadline)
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
    if isinstance(origin, RoadEnd) and is_stop:
        path = _turn_at_stop(graph, found, origin, ends, traffic)
    path = path or _make_path(graph, found, starts[found[0]], ends, traffic)
    check_deadline(deadline)
    return path


def find_paths_to(graph: Graph, origins: Sequence[tuple[LatLng, int | None]],
                  destination: LatLng, deadline: float | None = None,
                  traffic: Traffic | None = None,
                  arrival_heading: int | None = None) -> Iterator[tuple[int, Path | None]]:
    """출발지마다 find_path를 부른 것과 같은 경로를, 도착지에서 거꾸로 한 번에 찾는다.

    (출발지 순서, 경로)를 찾는 대로 준다. 제한 시간이 지나면 TimeoutError
    arrival_heading을 주면 그 방향의 차로로 도착하는 경로만 찾는다. 길 건너편에는 닿아도 태울 수 없다
    """
    groups: list[tuple[dict[int, float], dict[int, dict[int, float]]]] = []
    both_ends = _snap_end(graph, destination, deadline, arrival_heading)
    for number, (origin, heading) in enumerate(origins):
        starts, ends = _snap_both(graph, origin, both_ends, heading, deadline)
        if not starts or not ends:
            yield number, None
            continue
        for known_ends, members in groups:
            if known_ends == ends:
                members[number] = starts
                break
        else:
            groups.append((ends, {number: starts}))

    def search(ends, waiting):
        for entry_penalty in None, SERVICE_ENTRY_PENALTY_SECONDS:
            if waiting:
                yield from _search_back(graph, waiting, ends, entry_penalty, deadline, traffic)

    # 덜 나아간 묶음부터 번갈아 찾는다. 한 묶음의 먼 기사가 다른 묶음의 가까운 기사를 막지 않는다
    searches = [(0.0, i, search(*group), *group) for i, group in enumerate(groups)]
    while searches:
        _, i, found, ends, waiting = searches[0]
        step = next(found, None)
        if step is None:
            heapq.heappop(searches)
            for number in waiting:
                yield number, None
            continue
        cost, number, states = step
        heapq.heapreplace(searches, (cost, i, found, ends, waiting))
        if states:
            start = waiting.pop(number)[states[0]]
            path = _make_path(graph, states, start, ends, traffic)
            check_deadline(deadline)
            yield number, path


def check_deadline(deadline: float | None) -> None:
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


def _snap_end(graph: Graph, destination: LatLng, deadline: float | None,
              arrival_heading: int | None = None) -> tuple[dict[int, float], dict[int, float]]:
    return (_snap(graph, destination, graph.leads_in | graph.leads_out, None, deadline, arrival_heading),
            _snap(graph, destination, graph.leads_out, None, deadline, arrival_heading))


def _snap_both(graph: Graph, origin: LatLng | RoadEnd,
               both_ends: tuple[dict[int, float], dict[int, float]],
               heading: int | None, deadline: float | None):
    def snap_origin(extra: set[int]) -> dict[int, float]:
        if isinstance(origin, RoadEnd):
            return {origin.edge_id: origin.fraction}
        return _snap(graph, origin, extra, heading, deadline)

    ends, main_ends = both_ends
    starts = snap_origin(graph.leads_in | graph.leads_out)
    if _connects_outside_main(graph, starts, ends, deadline):
        return starts, ends
    return snap_origin(graph.leads_in), main_ends


def _connects_outside_main(graph: Graph, starts: dict[int, float],
                           ends: dict[int, float], deadline: float | None) -> bool:
    if any(ends.get(edge_id, -1) >= fraction for edge_id, fraction in starts.items()):
        return True
    stack = [edge_id for edge_id in starts if not graph.main[edge_id]]
    seen: set[int] = set()
    while stack:
        check_deadline(deadline)
        for next_id in graph.next_edges[stack.pop()]:
            if next_id in ends:
                return True
            if next_id not in seen and not graph.main[next_id]:
                seen.add(next_id)
                stack.append(next_id)
    return False


def _snap(graph: Graph, point: LatLng, extra: set[int], heading: int | None,
          deadline: float | None, arrival_heading: int | None = None) -> dict[int, float]:
    check_deadline(deadline)
    row, col = cell_of(point)
    nearby = {edge_id for r in (row - 1, row, row + 1) for c in (col - 1, col, col + 1)
              for edge_id in graph.cells.get((r, c), ())}
    found = []
    for edge_id in nearby:
        check_deadline(deadline)
        if not graph.main[edge_id] and edge_id not in extra:
            continue
        meters, fraction, bearing = _project(graph.edges.points(edge_id), point)
        if meters <= MAX_SNAP_METERS:
            found.append((meters, edge_id, fraction, bearing))
    if heading is not None:
        found = [f for f in found
                 if f[0] <= MAX_HEADING_SNAP_METERS
                 and abs((f[3] - heading + 180) % 360 - 180) <= 90] or found
    if found and arrival_heading is not None:
        # 반대편 차로가 더 가까워도 맞는 차로를 남긴다. 멀리 있는 다른 길로 대신하지는 않는다
        # fraction이 0인 도로는 달리지 않고 끝나므로, 그 도로의 방향으로 들어왔다고 볼 수 없다
        limit = max(MAX_HEADING_SNAP_METERS, min(found)[0])
        found = [f for f in found if f[0] <= limit and f[2] > 0
                 and abs((f[3] - arrival_heading + 180) % 360 - 180) <= MAX_ARRIVAL_TURN_DEGREES]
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
    # 지도 끝까지 찾아도 메모리가 늘지 않게 딕셔너리 대신 배열에 적는다
    states = count + len(turn_states)
    best = array("d", [math.inf]) * states
    came_from = array("i", [0]) * states  # 앞 상태 * 2 + 출발 상태인지
    done = bytearray(states)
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
            if next_cost < best[next_state]:
                best[next_state] = next_cost
                came_from[next_state] = state * 2 + is_start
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
        if pops % CHECK_EVERY == 0:
            check_deadline(deadline)
        pops += 1
        _, kind, state, is_start, cost = heapq.heappop(queue)
        edge_id = _edge_of(graph, state)
        if kind == ARRIVE:
            route = [state]
            while not is_start:
                state, is_start = divmod(came_from[state], 2)
                route.append(state)
            return route[::-1]
        if done[state]:
            continue
        done[state] = True
        if edge_id in ends:
            arrival = cost + _seconds(graph, traffic, edge_id, 0, ends[edge_id])
            heapq.heappush(queue, (arrival, ARRIVE, state, False, arrival))
        leave(state, edge_id, cost + road_seconds[edge_id], False)
    return None


def _search_back(graph: Graph, starts_of: dict[int, dict[int, float]], ends: dict[int, float],
                 entry_penalty: float | None, deadline: float | None,
                 traffic: Traffic | None) -> Iterator[tuple[float, int, list[int]]]:
    """_search와 같은 규칙으로 도착지에서 거꾸로 넓혀 가며, 가까운 출발지부터 길을 준다.

    (나아간 시간, 출발지 순서, 길). 중간중간 길 없이 나아간 시간만 준다
    """
    areas, uturns, turn_states = graph.edges.areas, graph.uturns, graph.turn_states
    first_prev, prev_states = graph.prev_states.first, graph.prev_states.values
    road_seconds = traffic.seconds if traffic else graph.edges.seconds
    count = len(graph.edges)
    end_areas = {areas[i] for i in ends}
    END = -1
    states = count + len(turn_states)
    best = array("d", [math.inf]) * states  # 상태에 들어선 때부터 도착까지
    onward = array("i", [END]) * states
    done = bytearray(states)
    left = set(starts_of)
    starting = defaultdict(list)
    ENTER, START = 0, 1
    queue: list[tuple[float, int, int, int, int]] = []
    for number, starts in starts_of.items():
        for state, fraction in starts.items():
            starting[state].append((number, _seconds(graph, traffic, state, fraction, 1)))
            if ends.get(state, -1) >= fraction:
                cost = _seconds(graph, traffic, state, fraction, ends[state])
                queue.append((cost, START, number, state, END))
    for state in [*ends, *(count + i for i, edge_id in enumerate(turn_states)
                           if edge_id in ends)]:
        edge_id = _edge_of(graph, state)
        best[state] = _seconds(graph, traffic, edge_id, 0, ends[edge_id])
        queue.append((best[state], ENTER, state, state, END))
    heapq.heapify(queue)

    pops = 0
    while queue and left:
        if pops % CHECK_EVERY == 0:
            check_deadline(deadline)
            yield queue[0][0], -1, []
        pops += 1
        cost, kind, state, start, after = heapq.heappop(queue)
        if kind == START:
            if state in left:
                left.remove(state)
                route = [start]
                while after != END:
                    route.append(after)
                    after = onward[after]
                yield cost, state, route
            continue
        if done[state]:
            continue
        done[state] = True
        area = areas[state if state < count else turn_states[state - count]]
        for before in prev_states[first_prev[state]:first_prev[state + 1]]:
            edge_id = before if before < count else turn_states[before - count]
            next_cost = cost
            if (before, state) in uturns:
                next_cost += UTURN_PENALTY_SECONDS
            if area != NO_AREA and area != areas[edge_id]:
                if entry_penalty is not None:
                    next_cost += entry_penalty
                elif area not in end_areas:
                    continue
            if before in starting:
                for number, seconds in starting[before]:
                    heapq.heappush(queue, (next_cost + seconds, START, number, before, state))
            next_cost += road_seconds[edge_id]
            if next_cost < best[before]:
                best[before] = next_cost
                onward[before] = state
                heapq.heappush(queue, (next_cost, ENTER, before, before, END))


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
                RoadEnd(edge_ids[-1], end, states[-1]), states=states, begin=start)


def remake_path(graph: Graph, states: list[int], begin: float, finish: float,
                traffic: Traffic | None) -> Path:
    return _make_path(graph, states, begin, {_edge_of(graph, states[-1]): finish}, traffic)


def is_drivable(graph: Graph, states: list[int], begin: float, finish: float,
                deadline: float | None) -> bool:
    count = len(graph.edges) + len(graph.turn_states)
    if not states or not (0 <= begin <= 1 and 0 <= finish <= 1):
        return False
    if len(states) == 1 and finish < begin:
        return False
    for i, state in enumerate(states):
        if i % CHECK_EVERY == 0:
            check_deadline(deadline)
        if not 0 <= state < count or i and state not in _next_states(graph, states[i - 1]):
            return False
    return True


def _next_states(graph: Graph, state: int) -> list[int]:
    special = graph.turns.get(state)
    return graph.next_edges[_edge_of(graph, state)] if special is None else special


def turns_back(graph: Graph, end: RoadEnd, state: int, begin: float) -> bool:
    before, after = graph.edges[end.edge_id], graph.edges[_edge_of(graph, state)]
    return (before.service_area is not None and is_reverse(before, after)
            and begin == 1 - end.fraction)


def ends_near(graph: Graph, end: RoadEnd, stop: LatLng, deadline: float | None) -> bool:
    return any(math.isclose(ends.get(end.edge_id, -1), end.fraction, abs_tol=1e-9)
               for ends in _snap_end(graph, stop, deadline))


def road_end(graph: Graph, state: int, fraction: float) -> RoadEnd:
    return RoadEnd(_edge_of(graph, state), fraction, state)


def drive_along(graph: Graph, states: list[int], begin: float, finish: float,
                meters: float = math.inf) -> tuple[int, float, float]:
    driven, last = 0.0, len(states) - 1
    for i, state in enumerate(states):
        whole = graph.edges.meters[_edge_of(graph, state)]
        until = finish if i == last else 1.0
        length = whole * (until - begin)
        if driven + length >= meters:
            return i, begin + (meters - driven) / whole if whole else begin, meters
        driven += length
        if i < last:
            begin = 0.0
    return last, finish, driven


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
