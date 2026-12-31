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


def is_permitted(site: Mapping, mode: str) -> bool:
    return site["permission"] == "APPROVED" or mode == "REPLAY" and site["permission"] == "SIM_ONLY"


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


def locate(segment: Mapping, demand: Mapping[str, int], previous: int | None = None) -> dict | None:
    """demand = {출발 격자: 팀 수}. 수요가 적거나 설 자리가 없으면 None."""
    access, walk = segment["access_m"], segment["walk_to_access_s"]
    reachable = {origin: teams for origin, teams in demand.items() if access.get(origin) is not None and walk.get(origin) is not None}
    teams = sum(reachable.values())
    if not teams or teams < segment["min_teams"]:
        return None
    center = sum(n * access[origin] for origin, n in reachable.items()) / teams
    half = segment["bay_m"] * segment["bays"] / 2
    edge = half + segment["margin_m"]
    allowed = [m for m in range(math.ceil(edge), math.floor(segment["length_m"] - edge) + 1)
               if m % STEP_METERS == 0 and not is_blocked(m, half, segment["blocked_m"])]
    if not allowed:
        return None
    offset = min(allowed, key=lambda m: (abs(m - center), m))
    if previous in allowed and abs(previous - center) - abs(offset - center) < MOVE_METERS:
        offset = previous
    ratio = offset / segment["length_m"]
    return {
        "candidate_id": candidate_id(segment["road_id"], offset), "zone_id": segment["zone_id"], "road_id": segment["road_id"],
        "offset_m": offset, "span_m": [offset - half, offset + half],
        "driver_point": point_at(segment["curb_lonlat"], ratio), "passenger_point": point_at(segment["sidewalk_lonlat"], ratio),
        "walk_sec": {origin: math.ceil(walk[origin] + abs(access[origin] - offset) / WALK_SPEED) for origin in reachable},
        "route_anchor": segment.get("route_anchor"), "policy_revision": segment["revision"], "permission": segment["permission"], "closed": False,
        **{k: segment[k] for k in SHARED},
        **{k: segment[k] for k in ("dispatch_zone_id", "heading", "cutoff_lead_seconds", "bays_by_slot", "blocked_windows") if k in segment}}


def generate(forecast: Mapping, geo: Mapping, previous: Mapping[str, int] | None = None) -> list[dict]:
    """구간 전체를 승인받은 도로만 쓴다. 시험 도로(SIM_ONLY)는 재생에서만 함께 쓴다."""
    demand: dict[str, int] = {}
    for row in forecast["rows"]:
        demand[row["origin"]] = demand.get(row["origin"], 0) + len(row["parties"])
    found = (locate(s, demand, (previous or {}).get(s["road_id"])) for s in geo.get("curbs", []) if is_permitted(s, forecast["context"]["mode"]))
    return [site for site in found if site]
