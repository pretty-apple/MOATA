"""길찾기가 준 방향별 거리·시간을 확인해 #272의 legs(queries, now)로 내준다 (#288). DB를 읽거나 쓰지 않는다.

supply(queries, depart_at) -> [{from, to, origin, destination, depart_at, status: OK|NO_ROUTE|TIMEOUT|ERROR, distance_meters,
                                duration_seconds, route_cost_version, issued_at, valid_until}]
  queries는 planning.leg_queries로 만든 방향마다 {from, to, origin, destination}이고, 답은 물은 좌표와 출발 시각을 그대로 돌려준다.
cost_version() -> 지금 믿을 수 있는 비용 버전
clock() -> 믿을 수 있는 지금 시각(DB 시각). 답을 받은 뒤에 묻고, 이보다 뒤에 발급됐거나 이미 끝난 값은 버린다.

버전·발급 시각·유효기한은 공급자가 발급한 값만 쓰고 여기서 만들지 않는다. route_supply는 길찾기의 실제 응답을 supply로 바꾸는데,
지금 RouteOut에는 이 값이 없어 모두 차단된다. traffic_at은 교통 기준 시각이라 발급 시각으로 쓰지 않는다.
NO_ROUTE는 확인한 답이라 그대로 넘기고, 믿을 수 없는 공급은 planning.CostsUnavailable로 올린다.
"""
from collections.abc import Awaitable, Callable
from copy import deepcopy
from datetime import datetime

from dispatch import planning
from navigation.schemas import RouteIn, RouteOut, RoutePoint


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
    """calculate는 navigation.service.calculate_route처럼 한 구간을 계산한다. 지도를 읽은 프로세스에서 넘긴다."""
    async def supply(queries: list[dict], depart_at: datetime) -> list[dict]:
        rows = []
        for query in queries:
            found = await calculate(RouteIn(depart_at=depart_at, origin=RoutePoint(point_id=query["from"], **query["origin"]),
                                            destination=RoutePoint(point_id=query["to"], **query["destination"])))
            rows.append({**query, "depart_at": depart_at, "status": found.status, "distance_meters": found.distance_meters,
                         "duration_seconds": found.duration_seconds,
                         **{name: getattr(found, name, None) for name in ("route_cost_version", "issued_at", "valid_until")}})
        return rows

    return supply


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
