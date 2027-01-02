import asyncio
import csv
import hashlib
import io
import json
import logging
import os
import time
from array import array
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from types import MappingProxyType
from urllib.parse import quote
from uuid import uuid4

import httpx

from core import metrics
from navigation.graph import EAST, NORTH, SOUTH, WEST, Graph, cell_of

log = logging.getLogger("uvicorn.error")
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

ITS_URL = "https://openapi.its.go.kr:9443/newTrafficInfo"
SEOUL_URL = "http://openapi.seoul.go.kr:8088"
SEOUL_AREAS = ("잠실종합운동장", "잠실 관광특구", "올림픽공원", "잠실새내역", "잠실역")
KOREA = timezone(timedelta(hours=9))
UPDATE_SECONDS = 300
REQUEST_SECONDS = 30
SEOUL_SECONDS = 10
MAX_AGE = timedelta(minutes=15)
MAX_AHEAD = timedelta(minutes=5)
MIN_KMH, MAX_KMH = 0.1, 150
transport: httpx.AsyncBaseTransport | None = None

Matches = Mapping[int, tuple[tuple[str, float, float], ...]]


@dataclass(frozen=True)
class LinkSpeed:
    kmh: float
    observed_at: datetime


@dataclass(frozen=True)
class Traffic:
    id: str
    graph_version: str
    seconds: array  # 구간이 43만 개라 갱신마다 실수 객체로 두면 메모리가 조각난다
    pieces: Mapping[int, tuple[tuple[float, float, float], ...]]
    top_speed: float
    observed_at: datetime

    def between(self, edge_id: int, begin: float, finish: float) -> float:
        parts = self.pieces.get(edge_id)
        if parts is None:
            return self.seconds[edge_id] * (finish - begin)
        return sum(seconds * ((min(finish, f) - max(begin, b)) / (f - b))
                   for b, f, seconds in parts if max(begin, b) < min(finish, f))


_current: Traffic | None = None
_task: asyncio.Task | None = None


def current() -> Traffic | None:
    return _current


def _now() -> datetime:
    return datetime.now(timezone.utc)


def read_items(items: list, before: Mapping[str, LinkSpeed],
               now: datetime) -> dict[str, LinkSpeed]:
    newest: dict[str, tuple[datetime, set[float | None]]] = {}
    for item in items:
        try:
            link_id = item["linkId"]
            observed_at = datetime.strptime(item["createdDate"], "%Y%m%d%H%M%S").replace(
                tzinfo=KOREA).astimezone(timezone.utc)
        except (TypeError, KeyError, ValueError, OverflowError):
            continue
        if (not isinstance(link_id, str)
                or not now - MAX_AGE <= observed_at <= now + MAX_AHEAD):
            continue
        kmh = _read_speed(item.get("speed"))
        known = newest.get(link_id)
        if known is None or observed_at > known[0]:
            newest[link_id] = observed_at, {kmh}
        elif observed_at == known[0]:
            known[1].add(kmh)
    links = {link_id: speed for link_id, speed in before.items()
             if speed.observed_at >= now - MAX_AGE}
    for link_id, (observed_at, found) in newest.items():
        if link_id in links and links[link_id].observed_at > observed_at:
            continue
        links.pop(link_id, None)
        kmh = found.pop()
        if not found and kmh is not None:
            links[link_id] = LinkSpeed(kmh, observed_at)
    return links


def _read_speed(value) -> float | None:
    try:
        kmh = float(str(value))
    except ValueError:
        return None
    return kmh if MIN_KMH <= kmh <= MAX_KMH else None


def make_traffic(graph: Graph, matches: Matches,
                 links: Mapping[str, LinkSpeed]) -> Traffic | None:
    edges = graph.edges
    seconds = edges.seconds[:]
    pieces = {}
    slowness: dict[int, float] = {}
    top_speed, observed_at = 0.0, None
    for edge_id, matched in matches.items():
        edge = graph.edges[edge_id]
        parts, done = [], 0.0
        for link_id, begin, finish in matched:
            link = links.get(link_id)
            if link is None:
                continue
            if begin > done:
                parts.append((done, begin, edge.seconds * (begin - done)))
            parts.append((begin, finish, edge.meters * (finish - begin) * 3.6 / link.kmh))
            done = finish
            if observed_at is None or link.observed_at > observed_at:
                observed_at = link.observed_at
        if not parts or not edge.seconds:
            continue
        if done < 1:
            parts.append((done, 1.0, edge.seconds * (1 - done)))
        seconds[edge_id] = sum(part[2] for part in parts)
        slowness[edge_id] = seconds[edge_id] / edge.seconds
        if len(parts) > 1:
            pieces[edge_id] = tuple(parts)
            top_speed = max(top_speed, *(edge.meters * (f - b) / s for b, f, s in parts))
    if observed_at is None:
        return None
    around = _slowness_around(graph, slowness)
    for i, meters in enumerate(edges.meters):
        if i not in slowness:
            first, size = edges.first_points[i], edges.first_points[i + 1] - edges.first_points[i]
            a, b = first + (size - 1) // 2, first + size // 2
            seconds[i] *= around(cell_of(((edges.lats[a] + edges.lats[b]) / 2,
                                          (edges.lngs[a] + edges.lngs[b]) / 2)))
        if seconds[i]:
            top_speed = max(top_speed, meters / seconds[i])
    return Traffic(uuid4().hex, graph.version, seconds, MappingProxyType(pieces),
                   top_speed, observed_at)


def with_congestion(graph: Graph, base: Traffic | None, road_name: str,
                    kmh: float) -> Traffic:
    edges = graph.edges
    name_id = edges.names.index(road_name) if road_name and road_name in edges.names else None
    jammed = {i: edges.meters[i] * 3.6 / kmh for i, name in enumerate(edges.name_ids)
              if name == name_id}
    if not jammed:
        raise ValueError("그 이름의 도로가 없음")
    base = base or Traffic("", graph.version, edges.seconds,
                           MappingProxyType({}), graph.top_speed, _now())
    seconds = base.seconds[:]
    for edge_id, value in jammed.items():
        seconds[edge_id] = value
    return replace(base, id=uuid4().hex, seconds=seconds,
                   pieces=MappingProxyType({edge_id: parts for edge_id, parts
                                            in base.pieces.items() if edge_id not in jammed}),
                   top_speed=max(base.top_speed, kmh / 3.6))


def _slowness_around(graph: Graph, slowness: Mapping[int, float]):
    by_cell = {cell: [i for i in ids if i in slowness]
               for cell, ids in graph.cells.items()}
    known: dict[tuple[int, int], float] = {}

    def around(cell: tuple[int, int]) -> float:
        if cell not in known:
            row, col = cell
            near = {i for r in (row - 1, row, row + 1) for c in (col - 1, col, col + 1)
                    for i in by_cell.get((r, c), ())}
            known[cell] = max(1.0, median(slowness[i] for i in near)) if near else 1.0
        return known[cell]

    return around


def read_matches(graph: Graph, map_path: str) -> Matches:
    folder = Path(map_path).parent
    info = json.loads((folder / "traffic_links.json").read_text(encoding="utf-8"))
    data = (folder / "traffic_links.csv").read_bytes()
    if info["graph_version"] != graph.version:
        raise ValueError("graph_version이 다름")
    if info["links_sha256"] != hashlib.sha256(data).hexdigest():
        raise ValueError("links_sha256이 다름")
    if info["osm_sha256"] != graph.osm_sha256:
        raise ValueError("osm_sha256이 다름")
    rows = csv.reader(io.StringIO(data.decode("utf-8")))
    if next(rows, None) != ["edge_id", "link_id", "begin", "finish"]:
        raise ValueError("칸 이름이 다름")
    matches = defaultdict(list)
    for edge_text, link_id, begin_text, finish_text in rows:
        edge_id, begin, finish = int(edge_text), float(begin_text), float(finish_text)
        done = matches[edge_id][-1][2] if edge_id in matches else 0.0
        if (not 0 <= edge_id < len(graph.edges) or not link_id
                or not done <= begin < finish <= 1):
            raise ValueError("도로 번호나 비율이 잘못됨")
        matches[edge_id].append((link_id, begin, finish))
    if not matches:
        raise ValueError("짝지은 도로가 없음")
    return {edge_id: tuple(found) for edge_id, found in matches.items()}


def start(graph: Graph, map_path: str) -> None:
    global _task
    if os.environ.get("NAV_TRAFFIC") != "1":
        return
    key = os.environ.get("ITS_API_KEY")
    if not key:
        log.warning("ITS_API_KEY가 없어 고정 속도로 길을 찾음")
        return
    _task = asyncio.create_task(_run(graph, map_path, key))


async def stop() -> None:
    global _task, _current
    task, _task = _task, None
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    _current = None


# shortcut: 서버마다 ITS를 따로 부른다, 서버가 여러 대면 한 곳에서 받아 나눠 쓴다
async def _run(graph: Graph, map_path: str, key: str) -> None:
    global _current
    try:
        matches = await asyncio.to_thread(read_matches, graph, map_path)
    except Exception as error:
        log.warning("교통 짝짓기 파일을 쓸 수 없어 고정 속도로 길을 찾음: %s",
                    error if type(error) is ValueError else type(error).__name__)
        return
    links: dict[str, LinkSpeed] = {}
    while True:
        due = time.monotonic() + UPDATE_SECONDS
        items = []
        try:
            items = await _fetch(key)
            links = await asyncio.to_thread(read_items, items, links, _now())
            if not await asyncio.to_thread(read_items, items, {}, _now()):
                raise LookupError("쓸 수 있는 속도가 없음")
        except Exception as error:
            _warn("교통 정보를 받지 못함", error)
            items = await _fetch_seoul()
        try:
            while True:
                links = await asyncio.to_thread(read_items, items, links, _now())
                _current = await asyncio.to_thread(make_traffic, graph, matches, links)
                metrics.traffic_links.set(len(links) if _current else 0)
                oldest = min((link.observed_at for link in links.values()), default=None)
                if oldest is None:
                    break
                expires = (oldest + MAX_AGE - _now()).total_seconds() + 0.1
                if time.monotonic() + expires >= due:
                    break
                items = []
                await asyncio.sleep(expires)
        except Exception as error:
            _current = None
            metrics.traffic_links.set(0)
            _warn("교통 시간표를 만들지 못해 고정 속도로 길을 찾음", error)
        await asyncio.sleep(due - time.monotonic())


def _warn(what: str, error: Exception) -> None:
    status = (error.response.status_code if isinstance(error, httpx.HTTPStatusError)
              else "")
    log.warning("%s: %s %s", what, type(error).__name__, status)


async def _fetch(key: str) -> list:
    async with (asyncio.timeout(REQUEST_SECONDS),
                httpx.AsyncClient(timeout=REQUEST_SECONDS, transport=transport) as client):
        response = await client.get(ITS_URL, params={
            "apiKey": key, "type": "all", "getType": "json",
            "minX": WEST, "maxX": EAST, "minY": SOUTH, "maxY": NORTH})
        response.raise_for_status()
        return await asyncio.to_thread(_items, response.content)


async def _fetch_seoul() -> list:
    key = os.environ.get("SEOUL_API_KEY")
    if not key:
        return []
    async with httpx.AsyncClient(timeout=SEOUL_SECONDS, transport=transport) as client:
        found = await asyncio.gather(*(_fetch_area(client, key, area) for area in SEOUL_AREAS),
                                     return_exceptions=True)
    items = {}
    for area, answer in zip(SEOUL_AREAS, found, strict=True):
        if isinstance(answer, Exception):
            _warn(f"서울시 교통 정보를 받지 못함 ({area})", answer)
            continue
        for item in answer:
            if isinstance(item["linkId"], str):
                items.setdefault(item["linkId"], item)
    return list(items.values())


async def _fetch_area(client: httpx.AsyncClient, key: str, area: str) -> list:
    async with asyncio.timeout(SEOUL_SECONDS):
        response = await client.get(f"{SEOUL_URL}/{key}/json/citydata/1/5/{quote(area, safe='')}")
    response.raise_for_status()
    road = response.json()["CITYDATA"]["ROAD_TRAFFIC_STTS"]
    at = datetime.strptime(road["AVG_ROAD_DATA"]["ROAD_TRAFFIC_TIME"], "%Y-%m-%d %H:%M")
    return [{"linkId": link["LINK_ID"], "speed": link["SPD"],
             "createdDate": at.strftime("%Y%m%d%H%M%S")} for link in road["ROAD_TRAFFIC_STTS"]]


def _items(content: bytes) -> list:
    items = json.loads(content)["body"]["items"]
    if not isinstance(items, list) or not items:
        raise LookupError("교통 정보가 없음")
    return items
