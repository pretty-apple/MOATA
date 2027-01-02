"""길찾기가 읽는 도로망. 도로마다 객체를 두지 않고 숫자 배열에 담아 파일로 주고받는다."""
import hashlib
import json
import os
import sys
from array import array
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from itertools import accumulate
from uuid import uuid4

LatLng = tuple[float, float]

FILE_FORMAT = 1
NO_AREA = -1


@dataclass(frozen=True, slots=True)
class Edge:
    id: int
    way_id: int
    name: str
    start: int
    end: int
    points: tuple[LatLng, ...]
    meters: float
    seconds: float
    service_area: int | None  # 같은 구역인지 비교만 한다
    highway: str
    signal_seconds: float


@dataclass(frozen=True, slots=True)
class Edges(Sequence):
    """도로를 꺼낼 때만 Edge를 만든다. 많이 도는 곳은 배열을 바로 읽는다."""
    way_ids: array
    name_ids: array
    starts: array
    ends: array
    first_points: array  # i번 도로의 좌표는 first_points[i]부터 first_points[i + 1] 앞까지
    lats: array
    lngs: array
    meters: array
    seconds: array
    areas: array
    highway_ids: array
    signal_seconds: array
    names: list[str]
    highways: list[str]

    def __len__(self) -> int:
        return len(self.way_ids)

    def __getitem__(self, edge_id: int) -> Edge:
        i = range(len(self.way_ids))[edge_id]
        area = self.areas[i]
        return Edge(i, self.way_ids[i], self.names[self.name_ids[i]], self.starts[i],
                    self.ends[i], self.points(i), self.meters[i], self.seconds[i],
                    None if area == NO_AREA else area,
                    self.highways[self.highway_ids[i]], self.signal_seconds[i])

    def points(self, i: int) -> tuple[LatLng, ...]:
        first, stop = self.first_points[i], self.first_points[i + 1]
        return tuple(zip(self.lats[first:stop], self.lngs[first:stop]))


@dataclass(frozen=True, slots=True)
class Rows(Sequence):
    """길이가 다른 번호 목록들. i번 목록은 values의 first[i]부터 first[i + 1] 앞까지"""
    first: array
    values: array

    def __len__(self) -> int:
        return len(self.first) - 1

    def __getitem__(self, i: int) -> list[int]:
        i = range(len(self))[i]
        return self.values[self.first[i]:self.first[i + 1]].tolist()


@dataclass
class Graph:
    edges: Edges
    next_edges: Rows
    main: array  # 도로 번호 자리가 1이면 서로 오갈 수 있는 큰 도로망에 속한다
    leads_in: set[int]
    leads_out: set[int]
    cells: dict[tuple[int, int], array]
    turn_states: list[int]
    turns: dict[int, list[int]]
    uturns: set[tuple[int, int]]
    top_speed: float
    min_lng_scale: float
    version: str
    osm_sha256: str
    prev_states: Rows = field(init=False)  # 거꾸로 찾을 때 쓴다. 이 상태로 올 수 있는 앞 상태들
    map_version: str = field(init=False)

    def __post_init__(self):
        self.prev_states = _prev_states(self)
        self.map_version = _map_version(self)


def pack_edges(edges: list[Edge]) -> Edges:
    names: dict[str, int] = {}
    highways: dict[str, int] = {}
    areas: dict[int | None, int] = {None: NO_AREA}
    return Edges(
        way_ids=array("q", (e.way_id for e in edges)),
        name_ids=array("i", (names.setdefault(e.name, len(names)) for e in edges)),
        starts=array("q", (e.start for e in edges)),
        ends=array("q", (e.end for e in edges)),
        first_points=_firsts(len(e.points) for e in edges),
        lats=array("d", (lat for e in edges for lat, _ in e.points)),
        lngs=array("d", (lng for e in edges for _, lng in e.points)),
        meters=array("d", (e.meters for e in edges)),
        seconds=array("d", (e.seconds for e in edges)),
        # 원래 구역 번호는 64비트를 넘을 수 있어 작은 번호로 바꾼다
        areas=array("i", (areas.setdefault(e.service_area, len(areas) - 1) for e in edges)),
        highway_ids=array("B", (highways.setdefault(e.highway, len(highways))
                                for e in edges)),
        signal_seconds=array("i", (e.signal_seconds for e in edges)),
        names=list(names), highways=list(highways))


def pack_rows(rows: Sequence[Sequence[int]]) -> Rows:
    return Rows(_firsts(map(len, rows)), array("i", (value for row in rows for value in row)))


def _prev_states(graph: Graph) -> Rows:
    count = len(graph.edges)
    states = range(count + len(graph.turn_states))
    first, values, turns = graph.next_edges.first, graph.next_edges.values, graph.turns

    def following(state: int) -> Iterable[int]:
        special = turns.get(state)
        return values[first[state]:first[state + 1]] if special is None else special

    sizes = array("i", bytes(4 * len(states)))
    for state in states:
        for next_state in following(state):
            sizes[next_state] += 1
    firsts = _firsts(sizes)
    free, found = firsts[:], array("i", bytes(4 * firsts[-1]))
    for state in states:
        for next_state in following(state):
            found[free[next_state]] = state
            free[next_state] += 1
    return Rows(firsts, found)


def _map_version(graph: Graph) -> str:
    digest = hashlib.sha256(graph.version.encode())
    turns = sorted(graph.turns.items())
    for values in (graph.next_edges.first, graph.next_edges.values, graph.turn_states,
                   [value for state, onward in turns for value in (state, len(onward), *onward)],
                   [state for uturn in sorted(graph.uturns) for state in uturn]):
        digest.update(array("q", [len(values)]))
        digest.update(array("i", values))
    return digest.hexdigest()


def _firsts(sizes: Iterable[int]) -> array:
    return array("i", accumulate(sizes, initial=0))


_EDGE_ARRAYS = {"way_ids": "q", "name_ids": "i", "starts": "q", "ends": "q",
                "first_points": "i", "lats": "d", "lngs": "d", "meters": "d", "seconds": "d",
                "areas": "i", "highway_ids": "B", "signal_seconds": "i"}


def save_graph(graph: Graph, path: str) -> None:
    edges = graph.edges
    arrays = [*(getattr(edges, name) for name in _EDGE_ARRAYS),
              graph.next_edges.first, graph.next_edges.values, graph.main,
              *graph.cells.values()]
    head = {
        "format": FILE_FORMAT, "byteorder": sys.byteorder,
        "version": graph.version, "osm_sha256": graph.osm_sha256,
        "top_speed": graph.top_speed, "min_lng_scale": graph.min_lng_scale,
        "edges": len(edges), "points": len(edges.lats), "nexts": len(graph.next_edges.values),
        "names": edges.names, "highways": edges.highways,
        "leads_in": sorted(graph.leads_in), "leads_out": sorted(graph.leads_out),
        "cells": [[*cell, len(ids)] for cell, ids in graph.cells.items()],
        "turn_states": graph.turn_states, "turns": list(graph.turns.items()),
        "uturns": sorted(graph.uturns)}
    # 쓰다가 멈춰도 반쪽 파일이 남지 않게 다 쓴 뒤 이름을 바꾼다
    part = f"{path}.{uuid4().hex}.tmp"
    try:
        with open(part, "wb") as file:
            file.write(json.dumps(head).encode() + b"\n")
            for values in arrays:
                values.tofile(file)
        os.replace(part, path)
    except BaseException:
        if os.path.exists(part):
            os.remove(part)
        raise


def read_graph(path: str) -> Graph:
    with open(path, "rb") as file:
        head = json.loads(file.readline())
        if (head["format"], head["byteorder"]) != (FILE_FORMAT, sys.byteorder):
            raise ValueError("지도 파일 형식이 다름. tools.pack_graph로 다시 만들어야 함")

        def read(kind: str, size: int) -> array:
            values = array(kind)
            values.fromfile(file, size)
            return values

        count = head["edges"]
        sizes = {"first_points": count + 1, "lats": head["points"], "lngs": head["points"]}
        edges = Edges(**{name: read(kind, sizes.get(name, count))
                         for name, kind in _EDGE_ARRAYS.items()},
                      names=head["names"], highways=head["highways"])
        next_edges = Rows(read("i", count + 1), read("i", head["nexts"]))
        main = read("B", count)
        cells = {(row, col): read("i", size) for row, col, size in head["cells"]}
        if file.read(1):
            raise ValueError("지도 파일 끝에 모르는 내용이 있음")
    return Graph(edges, next_edges, main, set(head["leads_in"]), set(head["leads_out"]),
                 cells, head["turn_states"], dict(head["turns"]),
                 set(map(tuple, head["uturns"])), head["top_speed"], head["min_lng_scale"],
                 head["version"], head["osm_sha256"])
