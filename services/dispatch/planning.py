"""매칭 요청에 넣을 승차 후보와 경로 비용을 만든다. 받은 자료만 계산하고 조회·저장은 하지 않는다.

도보 시간, 가능한 시간, 통제, 칸의 빈 구간, 도로 비용은 부르는 쪽이 원천에서 가져온다. 없으면 지어내지 않고 보류한다.
"""
import math
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone

POLICY_KEYS = ("zone_id", "pickup_point_id", "stop_seconds", "cutoff_lead_seconds", "open", "blocked", "bays")
FOREVER = datetime.max.replace(tzinfo=timezone.utc)
SECOND = timedelta(seconds=1)


class MissingSource(ValueError):
    """도보 시간이나 지점 정책이 없다. 이 작업은 보류한다."""


class CostsUnavailable(ValueError):
    """비용이 빠졌거나 어긋났거나 만료됐다. 다시 조회한다."""


def _is_count(value) -> bool:
    return type(value) is int and value >= 0


def _ceil(at: datetime) -> datetime:
    return at if not at.microsecond else at.replace(microsecond=0) + SECOND


def _z(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def pickup_places(calls: list[Mapping], points: list[Mapping], walks: Mapping, now: datetime) -> dict[str, list[dict]]:
    """{호출: 승차 후보}. 승차 가능 구간은 가장 이른 것 하나만 준다.

    calls = [{call_id, ready_at, walk_limit_seconds}], walks = {(호출, 지점): 도보 초}
    points = [{zone_id, pickup_point_id, stop_seconds, cutoff_lead_seconds, open: [(시작, 끝)],
               blocked: [(시작, 끝 또는 None)], bays: [칸마다 빈 구간 [(시작, 끝)]]}]
    """
    for point in points:
        if not (all(k in point for k in POLICY_KEYS) and _is_count(point["stop_seconds"]) and point["stop_seconds"] > 0
                and _is_count(point["cutoff_lead_seconds"]) and all(isinstance(point[k], list) for k in ("open", "blocked", "bays"))):
            raise MissingSource("POLICY")
    found = {}
    for call in calls:
        found[call["call_id"]] = []
        for point in points:
            walk = walks.get((call["call_id"], point["pickup_point_id"]))
            if not _is_count(walk):
                raise MissingSource(f"WALK {call['call_id']} {point['pickup_point_id']}")
            if walk > call["walk_limit_seconds"]:
                continue
            # 걸어서 닿을 수 있고, 확보 마감(승차 - 여유)이 지금보다 뒤인 시각부터
            after_lead = (now + timedelta(seconds=point["cutoff_lead_seconds"])).replace(microsecond=0) + SECOND
            earliest = max(call["ready_at"], now + timedelta(seconds=walk), after_lead)
            if window := _first_window(point, earliest):
                found[call["call_id"]].append({"zone_id": point["zone_id"], "pickup_point_id": point["pickup_point_id"],
                                               "walk_seconds": walk, "boarding_window": {"from": _z(window[0]), "until": _z(window[1] + SECOND)}})  # 끝은 배타. 마지막 가능 초 다음
    return found


def _first_window(point: Mapping, earliest: datetime) -> tuple[datetime, datetime] | None:
    """승차를 시작할 수 있는 첫 구간의 (첫 초, 마지막 초). 정차가 끝날 때까지 통제가 없고 한 칸이 비어 있어야 한다."""
    stop = timedelta(seconds=point["stop_seconds"])
    clear = [(start, end) for start, end in point["open"]]
    for low, high in point["blocked"]:  # 통제 [low, high)에 정차가 걸치는 시작 시각 (low - stop, high)을 뺀다
        high = high or FOREVER
        clear = [piece for start, end in clear
                 for piece in ((start, min(end, low - stop)), (max(start, high), end)) if piece[0] <= piece[1]]
    pieces = []
    for start, end in clear:
        for free in point["bays"]:
            for free_from, free_until in free:
                low = _ceil(max(start, free_from, earliest))
                high = min(end, free_until - stop).replace(microsecond=0)
                if low <= high:
                    pieces.append((low, high))
    if not pieces:
        return None
    # 가장 이른 시작. 같은 시작이면 가장 오래 쓸 수 있는 칸
    return min(pieces, key=lambda p: (p[0], -p[1].timestamp()))


def split_by_stop(places: Mapping[str, list[dict]], points: list[Mapping]) -> dict[int, dict[str, list[dict]]]:
    """정차 시간이 다른 지점은 다른 작업으로 나눈다. {정차 초: {호출: 후보}}"""
    stops = {p["pickup_point_id"]: p["stop_seconds"] for p in points}
    return {seconds: {call: [x for x in found if stops[x["pickup_point_id"]] == seconds] for call, found in places.items()}
            for seconds in sorted({stops[x["pickup_point_id"]] for found in places.values() for x in found})}


def dropoff_stops(dropoffs: Mapping[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """({참여자: 하차지 ID}, {하차지 ID: 위치}). 같은 위치는 같은 ID를 쓴다."""
    ids = {location: f"STOP-{n}" for n, location in enumerate(sorted(set(dropoffs.values())), 1)}
    return {who: ids[location] for who, location in dropoffs.items()}, {stop: location for location, stop in ids.items()}


def solo_ways(start: str, stop: str, via_ids: Mapping[str, str] | None) -> list[tuple[str, str]]:
    """혼자 타는 호출이 이 승차 지점에서 하차지까지 지나는 구간. via_ids = {승차 지점: 그곳에서 온 경유지의 ID}"""
    return [(start, via_ids[start]), (via_ids[start], stop)] if via_ids else [(start, stop)]


def leg_queries(pickup_point_ids: Iterable[str], stop_ids: Iterable[str]) -> list[tuple[str, str]]:
    """승차 → 각 하차, 서로 다른 하차 사이 양방향. 한 방향 값을 거꾸로 쓰지 않는다."""
    stops = sorted(stop_ids)
    return [(p, s) for p in sorted(set(pickup_point_ids)) for s in stops] + [(a, b) for a in stops for b in stops if a != b]


def build_costs(queries: list[tuple[str, str]], answers: list[Mapping], dropoff_ids: Mapping[str, str], now: datetime) -> dict:
    """new_request의 costs. answers = [{from, to, status, duration_seconds, distance_m, route_cost_version, valid_until}]

    NO_ROUTE인 방향만 빠진다. 그 밖에 하나라도 모자라면 CostsUnavailable.
    """
    found: dict[tuple, list[Mapping]] = {}
    for answer in answers:
        found.setdefault((answer.get("from"), answer.get("to")), []).append(answer)
    versions, legs = set(), []
    for pair in queries:
        same = found.get(pair)
        if not same:
            raise CostsUnavailable("MISSING")
        if any(answer != same[0] for answer in same):
            raise CostsUnavailable("CONFLICT")
        for answer in same:  # 600 == 600.0이라 같은 답도 하나씩 본다
            _check_leg(answer, now)
        versions.add(same[0]["route_cost_version"])
        if same[0]["status"] == "OK":
            legs.append({"from": pair[0], "to": pair[1], "duration_seconds": same[0]["duration_seconds"],
                         "distance_m": same[0]["distance_m"]})
    if len(versions) != 1:
        raise CostsUnavailable("MIXED_VERSION")
    return {"route_cost_version": versions.pop(), "route_costs": legs, "dropoff_ids": dict(dropoff_ids)}


def _check_leg(answer: Mapping, now: datetime) -> None:
    if answer.get("status") not in ("OK", "NO_ROUTE"):
        raise CostsUnavailable("MISSING")
    version, valid_until = answer.get("route_cost_version"), answer.get("valid_until")
    if not (isinstance(version, str) and version.strip() and isinstance(valid_until, datetime) and valid_until.tzinfo
            and now < valid_until):
        raise CostsUnavailable("STALE")
    if answer["status"] == "OK" and not (_is_count(answer.get("duration_seconds")) and _is_count(answer.get("distance_m"))):
        raise CostsUnavailable("INVALID")
