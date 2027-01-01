"""정차를 허용한 도로 구간 안에서 수요에 가까운 승차 지점을 고른다. 넘겨받은 값만 쓴다.

구간 위의 위치는 시작점부터의 거리(m)다. 차 bays대가 설 자리 전체가 금지 구간을 피해야 한다.
"""
import math
from collections.abc import Mapping
from itertools import pairwise

WALK_SPEED = 1.2
STEP_METERS = 5
# 수요가 조금 움직일 때마다 지점을 옮기면 이미 가고 있는 기사의 목적지가 사라진다. 이만큼 가까워질 때만 옮긴다
MOVE_METERS = 20
METERS_PER_DEGREE = 111_195
SHARED = ("approach", "side", "lane", "bays", "turn_sec", "waiting_space_people", "access_origin", "valid_from", "valid_to")


def candidate_id(road_id: str, offset: int) -> str:
    return f"{road_id}@{offset}"


def split_candidate_id(value: str) -> tuple[str, int] | None:
    """(도로 구간, 거리). 고정 승차장이면 None."""
    road_id, mark, offset = value.rpartition("@")
    return (road_id, int(offset)) if mark and offset.isascii() and offset.isdigit() else None


def is_permitted(site: Mapping) -> bool:
    return site["permission"] == "APPROVED"


def is_blocked(offset: float, half: float, blocked: list) -> bool:
    return any(offset - half < end and offset + half > start for start, end in blocked)


def point_at(line: list, ratio: float) -> list[float]:
    """꺾인 선에서 전체 길이의 ratio만큼 간 점. 선은 [경도, 위도]의 목록이다."""
    scale = math.cos(math.radians(line[0][1]))
    lengths = [math.hypot((b[0] - a[0]) * scale, b[1] - a[1]) * METERS_PER_DEGREE for a, b in pairwise(line)]
    left = sum(lengths) * ratio
    for (a, b), length in zip(pairwise(line), lengths, strict=True):
        if length and left <= length:
            return [round(x + (y - x) * left / length, 7) for x, y in zip(a, b, strict=True)]
        left -= length
    return [round(x, 7) for x in line[-1]]


def is_allowed(segment: Mapping, offset: int) -> bool:
    """offset을 가운데로 차 bays대가 설 수 있는지. 새로 고를 때와 이미 추천하거나 약속한 자리를 다시 볼 때 같은 기준을 쓴다."""
    half = segment["bay_m"] * segment["bays"] / 2
    edge = half + segment["margin_m"]
    return offset % STEP_METERS == 0 and edge <= offset <= segment["length_m"] - edge and not is_blocked(offset, half, segment["blocked_m"])


def points_at(segment: Mapping, offset: int) -> tuple[list[float], list[float]]:
    """(차가 서는 점, 승객이 기다리는 점). DB에서 읽은 구간은 미터 좌표로 미리 잰 점을 쓴다."""
    if "points" in segment:
        return segment["points"][offset // STEP_METERS]
    ratio = offset / segment["length_m"]
    return point_at(segment["curb_lonlat"], ratio), point_at(segment["sidewalk_lonlat"], ratio)


def locate(segment: Mapping, demand: Mapping[str, int], previous: int | None = None, pinned: int | None = None) -> dict | None:
    """demand = {출발 격자: 팀 수}. 수요가 적거나 설 자리가 없으면 None. pinned는 이미 약속했거나 기사가 가고 있어 옮기지 않을 자리다."""
    access, walk = segment["access_m"], segment["walk_to_access_s"]
    reachable = {origin: teams for origin, teams in demand.items() if access.get(origin) is not None and walk.get(origin) is not None}
    teams = sum(reachable.values())
    is_pinned = pinned is not None and is_allowed(segment, pinned)
    if not is_pinned and (not teams or teams < segment["min_teams"]):
        return None
    center = pinned if is_pinned else sum(n * access[origin] for origin, n in reachable.items()) / teams
    half = segment["bay_m"] * segment["bays"] / 2
    allowed = [m for m in range(0, math.floor(segment["length_m"]) + 1, STEP_METERS) if is_allowed(segment, m)]
    if not allowed:
        return None
    offset = min(allowed, key=lambda m: (abs(m - center), m))
    if not is_pinned and previous in allowed and abs(previous - center) - abs(offset - center) < MOVE_METERS:
        offset = previous
    driver_point, passenger_point = points_at(segment, offset)
    return {
        "candidate_id": candidate_id(segment["road_id"], offset), "zone_id": segment["zone_id"], "road_id": segment["road_id"],
        "offset_m": offset, "span_m": [offset - half, offset + half],
        "driver_point": driver_point, "passenger_point": passenger_point,
        "walk_sec": {origin: math.ceil(walk[origin] + abs(access[origin] - offset) / WALK_SPEED) for origin in walk if access.get(origin) is not None},
        "route_anchor": segment.get("route_anchor"), "policy_revision": segment["revision"], "permission": segment["permission"], "closed": False,
        **{k: segment[k] for k in SHARED},
        **{k: segment[k] for k in ("dispatch_zone_id", "heading", "cutoff_lead_seconds", "bays_by_slot", "blocked_windows") if k in segment}}


def generate(forecast: Mapping, geo: Mapping, previous: Mapping[str, int] | None = None, pinned: Mapping[str, int] | None = None) -> list[dict]:
    """구간 전체를 승인받은 도로만 쓴다."""
    demand: dict[str, int] = {}
    for row in forecast["rows"]:
        demand[row["origin"]] = demand.get(row["origin"], 0) + len(row["parties"])
    found = (locate(s, demand, (previous or {}).get(s["road_id"]), (pinned or {}).get(s["road_id"])) for s in geo.get("curbs", []) if is_permitted(s))
    return [site for site in found if site]
