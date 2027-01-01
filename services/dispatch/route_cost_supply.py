"""길찾기가 준 방향별 거리·시간을 확인해 #272의 legs(queries, now)로 내준다 (#288). DB를 읽거나 쓰지 않는다.

supply(queries, depart_at) -> [{from, to, origin, destination, depart_at, status: OK|NO_ROUTE|TIMEOUT|ERROR, distance_meters,
                                duration_seconds, route_cost_version, issued_at, valid_until}]
  queries는 planning.leg_queries로 만든 방향마다 {from, to, origin, destination}이고, 답은 물은 좌표와 출발 시각을 그대로 돌려준다.
cost_version() -> 지금 믿을 수 있는 비용 버전
clock() -> 믿을 수 있는 지금 시각(DB 시각). 답을 받은 뒤에 묻고, 이보다 뒤에 발급됐거나 이미 끝난 값은 버린다.

legs_source는 버전·발급 시각·유효기한을 공급자가 준 값으로만 확인한다. route_supply가 바꾼 길찾기 응답에는 이 값이 없어 그대로는 모두
차단된다. traffic_source가 B 내부의 발급자다. 한 교통 스냅샷으로 모든 방향을 계산하고, 계산을 마친 신뢰 시각을 발급 시각으로,
조회를 시작한 때부터 교통 갱신 한 주기와 호출 마감 중 이른 쪽을 유효기한으로 붙인다. traffic_at은 교통 기준 시각이라 쓰지 않는다.
NO_ROUTE는 확인한 답이라 그대로 넘기고, 믿을 수 없는 공급은 planning.CostsUnavailable로 올린다.
"""
import asyncio
import time
from collections.abc import Awaitable, Callable
from copy import deepcopy
from datetime import datetime, timedelta
from typing import NamedTuple

from dispatch import planning
from navigation import service as navigation
from navigation.schemas import RouteIn, RouteOut, RoutePoint
from navigation.traffic import UPDATE_SECONDS, Traffic


def legs_source(supply: Callable[..., Awaitable[list]] | None, cost_version: Callable[[], Awaitable[str | None]] | None,
                clock: Callable[[], Awaitable[datetime]] | None):
    """공급자가 하나라도 없으면 None. 수집은 이를 원천 없음으로 본다."""
    if supply is None or cost_version is None or clock is None:
        return None

    async def legs(queries: list[dict], depart_at: datetime) -> list[dict]:
        try:
            rows = await supply(deepcopy(queries), depart_at)
        except Exception as e:
            raise planning.CostsUnavailable("SUPPLY_FAILED") from e
        try:
            now = await clock()  # 출발 시각은 답을 받은 시각이 아니라 발급 상한으로 쓰지 않는다
        except Exception as e:
            raise planning.CostsUnavailable("CLOCK_UNKNOWN") from e
        if not _is_time(now):
            raise planning.CostsUnavailable("CLOCK_UNKNOWN")
        answers = _answers(queries, rows, depart_at, now)
        if not answers:
            return answers
        versions = {a["route_cost_version"] for a in answers}
        if len(versions) != 1:
            raise planning.CostsUnavailable("MIXED_VERSION")
        try:
            current = await cost_version()
        except Exception as e:
            raise planning.CostsUnavailable("VERSION_UNKNOWN") from e
        if not _is_text(current):
            raise planning.CostsUnavailable("VERSION_UNKNOWN")
        if versions != {current}:
            raise planning.CostsUnavailable("VERSION_MISMATCH")
        return answers

    return legs


def route_supply(calculate: Callable[[RouteIn], Awaitable[RouteOut]]) -> Callable[[list[dict], datetime], Awaitable[list[dict]]]:
    """calculate는 navigation.service.calculate_route처럼 한 구간을 계산한다. 지도를 읽은 프로세스에서 넘긴다.

    after = {point_id, lat, lng}가 있는 방향은 그곳에서 from을 거쳐 온 뒤의 구간이다. 따로 물으면 도착한 방향과 회전 제한이 사라지고
    그사이 바뀐 교통이 섞이므로, 한 번에 계산한 경로에서 앞 구간(after → from)과 이 구간을 함께 쓴다.
    """
    async def supply(queries: list[dict], depart_at: datetime) -> list[dict]:
        def ask(query: dict, *before: RoutePoint) -> Awaitable[RouteOut]:
            first, *rest = [*before, RoutePoint(point_id=query["from"], **query["origin"])]
            return calculate(RouteIn(depart_at=depart_at, origin=first, waypoints=rest,
                                     destination=RoutePoint(point_id=query["to"], **query["destination"])))

        rows, joined = [], {}
        for query in queries:
            if after := query.get("after"):
                found = await ask(query, RoutePoint(**after))
                for n, way in enumerate(((after["point_id"], query["from"]), (query["from"], query["to"]))):
                    joined[way] = found.model_copy(update={k: getattr(found.legs[n], k) for k in ("distance_meters", "duration_seconds")}) if found.status == "OK" else found
        for query in queries:
            found = joined.get((query["from"], query["to"])) or await ask(query)
            rows.append({**query, "depart_at": depart_at, "status": found.status, "distance_meters": found.distance_meters,
                         "duration_seconds": found.duration_seconds,
                         **{name: getattr(found, name, None) for name in ("route_cost_version", "issued_at", "valid_until")}})
        return rows

    return supply


class TrafficSource(NamedTuple):
    legs: Callable[[list[dict], datetime], Awaitable[list[dict]]] | None
    cost_version: Callable[[], Awaitable[str | None]]
    is_current: Callable[[str, datetime], Awaitable[bool]]  # 저장 직전에 legs가 준 버전과 가장 이른 유효기한으로 묻는다


async def current_traffic() -> Traffic | None:
    """이 프로세스가 지금 길찾기에 쓰는 교통. 도로망 버전이 다르거나 교통이 없으면 None."""
    graph = await asyncio.to_thread(navigation._graph)
    return navigation._traffic_for(graph)


def traffic_source(clock: Callable[[], Awaitable[datetime]], wait_limit_at: datetime, *, current=current_traffic,
                   calculate=navigation.calculate_route) -> TrafficSource:
    """버전은 도로망 버전과 교통 스냅샷 ID다. 스냅샷 ID는 프로세스마다 새로 만들어 다른 프로세스의 비용은 버전이 어긋나 버려진다."""
    async def cost_version() -> str | None:
        return _version(await current())

    async def supply(queries: list[dict], depart_at: datetime) -> list[dict]:
        started = await clock()
        valid_until = min(started + timedelta(seconds=UPDATE_SECONDS), wait_limit_at)
        snapshot = await current()
        version = _version(snapshot)
        if version is None or started >= valid_until:
            raise planning.CostsUnavailable("STALE")
        rows = await route_supply(lambda req: calculate(req, snapshot))(queries, depart_at)
        if await cost_version() != version:  # 계산 중에 교체되거나 사라졌다
            raise planning.CostsUnavailable("VERSION_MISMATCH")
        issued_at = await clock()
        return [{**row, "route_cost_version": version, "issued_at": issued_at, "valid_until": valid_until} for row in rows]

    async def is_current(version: str, valid_until: datetime) -> bool:
        try:
            mark = time.monotonic()
            now = await clock()
            is_same = await cost_version() == version  # 시계를 기다리는 사이의 교체도 보도록 스냅샷을 마지막에 본다
            # 버전을 기다리는 사이의 만료는 흐른 시간을 더해 본다. 시각을 다시 물으면 그 대기 중의 교체를 놓친다
            return is_same and now + timedelta(seconds=time.monotonic() - mark) < valid_until
        except Exception:
            return False

    return TrafficSource(legs_source(supply, cost_version, clock), cost_version, is_current)


def _version(snapshot: Traffic | None) -> str | None:
    if snapshot is None or not (_is_text(snapshot.id) and _is_text(snapshot.graph_version)):
        return None
    return f"{snapshot.graph_version}:{snapshot.id}"


def _answers(queries: list[dict], rows, depart_at: datetime, now: datetime) -> list[dict]:
    """물은 방향마다 정확히 한 건. 물은 순서로 build_costs의 answers를 만든다."""
    if not (isinstance(rows, list) and all(isinstance(r, dict) for r in rows)):
        raise planning.CostsUnavailable("INVALID")
    asked = {(q["from"], q["to"]): q for q in queries}
    found: dict[tuple, dict] = {}
    for row in rows:
        way = row.get("from"), row.get("to")
        if not all(isinstance(i, str) for i in way) or way not in asked:
            raise planning.CostsUnavailable("UNASKED")
        if way in found:
            raise planning.CostsUnavailable("DUPLICATE")
        found[way] = row
    if len(found) != len(asked):
        raise planning.CostsUnavailable("MISSING")
    return [_answer(q, found[way], depart_at, now) for way, q in asked.items()]


def _answer(query: dict, row: dict, depart_at: datetime, now: datetime) -> dict:
    if (row.get("origin"), row.get("destination"), row.get("depart_at")) != (query["origin"], query["destination"], depart_at):
        raise planning.CostsUnavailable("MISMATCH")
    status, version = row.get("status"), row.get("route_cost_version")
    if status in ("TIMEOUT", "ERROR"):
        raise planning.CostsUnavailable("SUPPLY_FAILED")
    distance, duration = row.get("distance_meters"), row.get("duration_seconds")
    if status not in ("OK", "NO_ROUTE") or not _is_text(version) or (
            status == "OK" and not all(type(n) is int and n >= 0 for n in (distance, duration))):
        raise planning.CostsUnavailable("INVALID")
    issued, until = row.get("issued_at"), row.get("valid_until")
    if not (_is_time(issued) and _is_time(until) and issued <= now < until and issued < until):
        raise planning.CostsUnavailable("STALE")
    return {"from": query["from"], "to": query["to"], "status": status, "distance_m": distance, "duration_seconds": duration,
            "route_cost_version": version, "valid_until": until}


def _is_time(value) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def _is_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())
