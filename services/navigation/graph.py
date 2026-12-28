import hashlib
import logging
import math
import re
import xml.etree.ElementTree as ET
from array import array
from collections import Counter, defaultdict
from dataclasses import dataclass

from navigation.roads import Edge, Graph, LatLng, pack_edges, pack_rows, read_graph

log = logging.getLogger("uvicorn.error")

DEFAULT_SPEED_KMH = {
    "motorway": 80, "motorway_link": 80, "trunk": 60, "trunk_link": 60,
    "primary": 50, "primary_link": 50, "secondary": 50, "secondary_link": 50,
    "tertiary": 40, "tertiary_link": 40, "unclassified": 30, "residential": 30,
    "living_street": 15, "service": 15,
}
SPEED_RATIO = 0.8
MAX_SPEED_LIMIT_KMH = 110
SIGNAL_SECONDS = 2
UTURN_MAX_CROSSING_METERS = 60
UTURN_MIN_DEGREES = 150
STRAIGHT_MAX_DEGREES = 30
MAJOR_ROADS = {"motorway", "trunk", "primary", "secondary", "tertiary"}
METERS_PER_DEGREE = 111_195
CELL_LAT, CELL_LNG = 0.0028, 0.0035
SOUTH, NORTH = 37.42, 37.70
WEST, EAST = 126.76, 127.19


@dataclass(frozen=True, slots=True)
class Restriction:
    kind: str
    from_ways: set[int]
    via_nodes: list[int]
    via_ways: set[int]
    to_ways: set[int]


def distance_meters(a: LatLng, b: LatLng) -> float:
    lng_scale = math.cos(math.radians((a[0] + b[0]) / 2))
    return METERS_PER_DEGREE * math.hypot(b[0] - a[0], (b[1] - a[1]) * lng_scale)


def cell_of(point: LatLng) -> tuple[int, int]:
    return math.floor(point[0] / CELL_LAT), math.floor(point[1] / CELL_LNG)


def load_graph(path: str) -> Graph:
    """tools.pack_graph가 만든 파일이면 그대로 읽고, OSM 파일이면 도로망을 새로 만든다"""
    with open(path, "rb") as file:
        if file.read(1) == b"{":
            return read_graph(path)
    nodes, signals, ways, restrictions, osm_sha256 = _read_osm(path)
    edges, next_edges, reverse_of = _make_edges(nodes, signals, ways)
    banned = _apply_restrictions(edges, next_edges, reverse_of, restrictions)
    links = {way_id for way_id, _, tags in ways if tags["highway"].endswith("_link")}
    major = {way_id for way_id, _, tags in ways if tags["highway"] in MAJOR_ROADS}
    divided = {edge.id for edge in edges
               if edge.way_id in major and edge.id not in reverse_of}
    del reverse_of
    patterns = _uturn_patterns(edges, next_edges, divided, links)
    prev_edges: list[list[int]] = [[] for _ in edges]
    for edge_id, following in enumerate(next_edges):
        for next_id in following:
            prev_edges[next_id].append(edge_id)
    main = _largest_group(next_edges, prev_edges)
    leads_in = _reachable(main, prev_edges) - main
    leads_out = _reachable(main, next_edges) - main
    cells = _make_cells(edges, main | leads_in | leads_out)
    return Graph(pack_edges(edges), pack_rows(next_edges),
                 array("B", (i in main for i in range(len(edges)))), leads_in, leads_out,
                 {cell: array("i", ids) for cell, ids in cells.items()},
                 *_turn_states(len(edges), next_edges, patterns, banned),
                 max((e.meters / e.seconds for e in edges if e.seconds), default=1.0),
                 min((math.cos(math.radians(lat)) for lat, _ in nodes.values()),
                     default=1.0),
                 _version(edges), osm_sha256)


def _version(edges: list[Edge]) -> str:
    digest = hashlib.sha256()
    for edge in edges:
        digest.update(array("q", (edge.way_id, edge.start, edge.end, len(edge.points))))
        digest.update(array("d", (value for point in edge.points for value in point)))
    return digest.hexdigest()


def _reachable(sources: set[int], neighbors: list[list[int]]) -> set[int]:
    seen = set(sources)
    stack = list(sources)
    while stack:
        for edge_id in neighbors[stack.pop()]:
            if edge_id not in seen:
                seen.add(edge_id)
                stack.append(edge_id)
    return seen


class _HashedFile:
    """읽은 내용 그대로의 해시를 남겨, 읽는 사이 파일이 바뀌어도 도로망과 해시가 어긋나지 않는다"""
    def __init__(self, file):
        self.file, self.sha256 = file, hashlib.sha256()

    def read(self, size: int = -1) -> bytes:
        data = self.file.read(size)
        self.sha256.update(data)
        return data


def _read_osm(path: str):
    with open(path, "rb") as file:
        hashed = _HashedFile(file)
        return *_parse_osm(hashed), hashed.sha256.hexdigest()


def _parse_osm(file):
    nodes: dict[int, LatLng] = {}
    signals: set[int] = set()
    ways: list[tuple[int, list[int], dict[str, str]]] = []
    restrictions: list[Restriction] = []
    unusable = 0
    events = ET.iterparse(file, events=("start", "end"))
    _, root = next(events)
    for event, item in events:
        if event == "start" or item.tag not in ("node", "way", "relation"):
            continue
        tags = {tag.get("k"): tag.get("v") for tag in item.iter("tag")}
        if item.tag == "node":
            node_id = int(item.get("id"))
            nodes[node_id] = (float(item.get("lat")), float(item.get("lon")))
            if tags.get("highway") == "traffic_signals":
                signals.add(node_id)
        elif item.tag == "way" and _is_drivable(tags):
            refs = [int(nd.get("ref")) for nd in item.iter("nd")]
            ways.append((int(item.get("id")), [n for n in refs if n in nodes], tags))
        elif item.tag == "relation":
            found = _read_restrictions(item, tags)
            restrictions += found
            unusable += not found
        root.clear()
    if unusable:
        log.warning("회전 제한 %d개는 from·via·to 정보가 없어 적용하지 못함", unusable)
    return nodes, signals, ways, restrictions


def _read_restrictions(item: ET.Element, tags: dict[str, str]) -> list[Restriction]:
    rules = " ".join((tags.get("restriction", ""), tags.get("restriction:conditional", "")))
    kinds = sorted(set(re.findall(r"\b(?:no|only)_\w+", rules)))
    members = defaultdict(list)
    for member in item.iter("member"):
        members[member.get("role"), member.get("type")].append(int(member.get("ref")))
    from_ways, to_ways = set(members["from", "way"]), set(members["to", "way"])
    via_nodes, via_ways = members["via", "node"], set(members["via", "way"])
    if not (from_ways and to_ways and (via_nodes or via_ways)):
        return []
    return [Restriction(kind, from_ways, via_nodes, via_ways, to_ways) for kind in kinds]


def _is_drivable(tags: dict[str, str]) -> bool:
    closed = {"no", "private"}
    return (tags.get("highway") in DEFAULT_SPEED_KMH
            and tags.get("access") not in closed
            and tags.get("motor_vehicle") not in closed)


def _directions(tags: dict[str, str]) -> tuple[bool, bool]:
    oneway = tags.get("oneway")
    if oneway == "-1":
        return False, True
    if oneway == "no":
        return True, True
    is_oneway = (oneway in ("yes", "true", "1") or tags["highway"] == "motorway"
                 or tags.get("junction") == "roundabout")
    return True, not is_oneway


def _speed_mps(tags: dict[str, str]) -> float:
    limit = tags.get("maxspeed", "")
    has_limit = limit.isdecimal() and 0 < int(limit) <= MAX_SPEED_LIMIT_KMH
    kmh = int(limit) if has_limit else DEFAULT_SPEED_KMH[tags["highway"]]
    return kmh * SPEED_RATIO / 3.6


def _make_edges(nodes, signals, ways):
    uses = Counter(n for _, refs, _ in ways for n in refs)
    for _, refs, _ in ways:
        uses.update(refs[:1] + refs[-1:])
    area_of = _service_areas(ways)

    edges: list[Edge] = []
    reverse_of: dict[int, int] = {}
    leaving: dict[int, list[int]] = defaultdict(list)

    def add(way_id, tags, refs) -> int:
        points = tuple(nodes[n] for n in refs)
        meters = sum(map(distance_meters, points, points[1:]))
        seconds = meters / _speed_mps(tags)
        signal_seconds = SIGNAL_SECONDS * sum(n in signals for n in refs[1:])
        seconds += signal_seconds
        area = area_of(refs) if tags["highway"] == "service" else None
        edges.append(Edge(len(edges), way_id, tags.get("name", ""), refs[0], refs[-1],
                          points, meters, seconds, area,
                          tags["highway"], signal_seconds))
        leaving[refs[0]].append(edges[-1].id)
        return edges[-1].id

    for way_id, refs, tags in ways:
        forward, backward = _directions(tags)
        first = 0
        for last in range(1, len(refs)):
            if uses[refs[last]] == 1:
                continue
            piece = refs[first:last + 1]
            first = last
            ids = [add(way_id, tags, piece)] if forward else []
            if backward:
                ids.append(add(way_id, tags, piece[::-1]))
            if len(ids) == 2:
                reverse_of[ids[0]], reverse_of[ids[1]] = ids[1], ids[0]

    next_edges = []
    for edge in edges:
        back = reverse_of.get(edge.id)
        onward = [i for i in leaving[edge.end] if i != back]
        next_edges.append(onward or ([] if back is None else [back]))
    return edges, next_edges, reverse_of


def _apply_restrictions(edges, next_edges, reverse_of,
                        restrictions) -> set[tuple[int, ...]]:
    used = set().union(*(r.from_ways | r.to_ways for r in restrictions))
    edges_of = defaultdict(list)
    for edge in edges:
        if edge.way_id in used:
            edges_of[edge.way_id].append(edge.id)

    at_nodes = []
    for rule in restrictions:
        trails = set()
        for start in (i for way_id in rule.from_ways for i in edges_of[way_id]):
            for way_id in rule.to_ways:
                trails |= {(start, i) for i in edges_of[way_id]
                           if edges[start].end in rule.via_nodes
                           and edges[i].start == edges[start].end
                           and _turn_fits(edges, reverse_of, rule, start, i)}
        if rule.kind == "only_u_turn":
            for start, back in trails:
                if back not in next_edges[start]:
                    next_edges[start].append(back)
        at_nodes.append((rule, trails))
    banned = set().union(*(_banned_trails(next_edges, rule, trails)
                           for rule, trails in at_nodes))
    for before, after in banned:
        if after in next_edges[before]:
            next_edges[before].remove(after)

    across = set()
    for rule in restrictions:
        if not rule.via_ways:
            continue
        trails = set()
        stack = [(i,) for way_id in rule.from_ways for i in edges_of[way_id]]
        while stack:
            trail = stack.pop()
            following = next_edges[trail[-1]]
            if {edges[i].way_id for i in trail[1:]} == rule.via_ways:
                trails |= {(*trail, i) for i in following
                           if edges[i].way_id in rule.to_ways}
            stack += [(*trail, i) for i in following
                      if edges[i].way_id in rule.via_ways and i not in trail]
        across |= _banned_trails(next_edges, rule, trails)
    return across


def _turn_fits(edges, reverse_of, rule, start, after) -> bool:
    return (not rule.kind.endswith("_u_turn") or after == reverse_of.get(start)
            or edges[after].way_id != edges[start].way_id)


def _banned_trails(next_edges, rule, trails) -> set[tuple[int, ...]]:
    if rule.kind.startswith("no_"):
        return trails
    allowed = defaultdict(set)
    for trail in trails:
        for size in range(1, len(trail)):
            allowed[trail[:size]].add(trail[size])
    return {(*before, i) for before, onward in allowed.items()
            for i in next_edges[before[-1]] if i not in onward}


def _uturn_patterns(edges, next_edges, divided, links) -> set[tuple[int, ...]]:
    patterns = set()
    for start in divided:
        stack = [((start,), 0.0)]
        while stack:
            trail, crossed = stack.pop()
            for next_id in next_edges[trail[-1]]:
                road = edges[next_id]
                if next_id in divided:
                    turn = _turn_degrees(edges[start], road)
                    if turn >= UTURN_MIN_DEGREES:
                        crossing = trail[1:]
                        uses_link = crossing and all(edges[i].way_id in links
                                                     for i in crossing)
                        is_bend = all(edges[i].way_id == road.way_id for i in trail)
                        if not uses_link and not is_bend:
                            patterns.add((*trail, next_id))
                        continue
                    if turn < STRAIGHT_MAX_DEGREES:
                        continue
                if (crossed + road.meters <= UTURN_MAX_CROSSING_METERS
                        and next_id not in trail):
                    stack.append(((*trail, next_id), crossed + road.meters))
    return patterns


def is_reverse(before: Edge, after: Edge) -> bool:
    return after.points == before.points[::-1]


def _turn_degrees(before: Edge, after: Edge) -> float:
    turn = bearing(*after.points[:2]) - bearing(*before.points[-2:])
    return abs((turn + 180) % 360 - 180)


def bearing(a: LatLng, b: LatLng) -> float:
    lng_scale = math.cos(math.radians(a[0]))
    return math.degrees(math.atan2((b[1] - a[1]) * lng_scale, b[0] - a[0]))


def _turn_states(edge_count, next_edges, patterns, banned):
    watched = patterns | banned
    trails = sorted({p[:size] for p in watched for size in range(2, len(p))})
    state_of = {trail: edge_count + i for i, trail in enumerate(trails)}
    turns: dict[int, list[int]] = {}
    uturns: set[tuple[int, int]] = set()
    for trail in {p[:1] for p in watched} | state_of.keys():
        state = state_of.get(trail, trail[0])
        turns[state] = []
        for next_id in next_edges[trail[-1]]:
            suffixes = [(*trail[i:], next_id) for i in range(len(trail))]
            if any(s in banned for s in suffixes):
                continue
            next_state = next((state_of[s] for s in suffixes if s in state_of), next_id)
            turns[state].append(next_state)
            if any(s in patterns for s in suffixes):
                uturns.add((state, next_state))
    return [trail[-1] for trail in trails], turns, uturns


def _service_areas(ways):
    road_nodes = {n for _, refs, tags in ways if tags["highway"] != "service"
                  for n in refs}
    parent: dict[int, int] = {}

    def find(node: int) -> int:
        while parent.setdefault(node, node) != node:
            parent[node] = node = parent[parent[node]]
        return node

    for _, refs, tags in ways:
        if tags["highway"] == "service":
            for a, b in zip(refs, refs[1:]):
                if a not in road_nodes and b not in road_nodes:
                    parent[find(a)] = find(b)

    def area_of(refs: list[int]) -> int:
        inside = [n for n in refs if n not in road_nodes]
        return find(inside[0]) if inside else -min(refs) * 2**34 - max(refs)

    return area_of


def _largest_group(next_edges, prev_edges) -> set[int]:
    finished: list[int] = []
    seen = bytearray(len(next_edges))
    for root in range(len(next_edges)):
        if seen[root]:
            continue
        seen[root] = 1
        stack = [(root, iter(next_edges[root]))]
        while stack:
            edge_id, following = stack[-1]
            for next_id in following:
                if not seen[next_id]:
                    seen[next_id] = 1
                    stack.append((next_id, iter(next_edges[next_id])))
                    break
            else:
                finished.append(edge_id)
                stack.pop()

    largest: list[int] = []
    seen = bytearray(len(next_edges))
    for root in reversed(finished):
        if seen[root]:
            continue
        seen[root] = 1
        group = [root]
        for edge_id in group:
            for prev_id in prev_edges[edge_id]:
                if not seen[prev_id]:
                    seen[prev_id] = 1
                    group.append(prev_id)
        if len(group) > len(largest):
            largest = group
    return set(largest)


def _make_cells(edges, edge_ids) -> dict[tuple[int, int], list[int]]:
    cells = defaultdict(set)
    for edge_id in edge_ids:
        points = edges[edge_id].points
        for a, b in zip(points, points[1:]):
            (row1, col1), (row2, col2) = cell_of(a), cell_of(b)
            for row in range(min(row1, row2), max(row1, row2) + 1):
                for col in range(min(col1, col2), max(col1, col2) + 1):
                    cells[row, col].add(edge_id)
    return {cell: sorted(ids) for cell, ids in cells.items()}
