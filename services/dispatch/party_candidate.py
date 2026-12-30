"""일행 전용 후보. 전원이 확인한 하차 순서를 그대로 두고 승차 지점·칸을 골라 확보에 넘길 후보를 만든다.

읽기 전용 계산이다. #297이 읽는 확정 경로와의 결합, 견적·확보는 아직 없다. 고르는 순서는 단독 후보(#274)와 같다.

saved_stops = route_plans.stops의 [{"sequence", "participant_ids"}], riders = {참여자: 하차지 ID}
legs = [{"from", "to", "status", "duration_seconds", "distance_m", "route_cost_version", "valid_until"}]
call = {"call_id", "version", "mode", "party_route_version", "ready_at", "wait_limit_at", "headcount", "taxi_type", "riders",
        "walk_limit_seconds": None | 초, "detour_limit_seconds": None | 초}
route = {"status", "route_version", "taxi_type", "confirmed_ids": [경로를 확인한 참여자], "stops": saved_stops}
pickups = [{"zone_id", "pickup_point_id", "walk_seconds", "stop_seconds", "cutoff_lead_seconds", "blocked", "bays"}]  # #272 모양
"""
import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from core.http import utc_z
from dispatch.rules import HOLD
from dispatch.solo_candidate import SECOND, InvalidInput, _ceil, _first_window

PARTY_TAXIS = ("MEDIUM", "LARGE")

MAX_RIDERS = 4


def fixed_route(saved_stops: Sequence[Mapping], riders: Mapping[str, str], pickup_point_id: str, pickup_at: datetime,
                legs: Sequence[Mapping], cost_version: str, detour_limit_seconds: int | None, now: datetime) -> dict | None:
    """견적에 넘길 route_plan. 길이 없거나 우회 한도를 넘으면 None, 근거가 빠지거나 어긋나면 InvalidInput."""
    try:
        return _build(saved_stops, riders, pickup_point_id, pickup_at, legs, cost_version, detour_limit_seconds, now)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError) as error:
        raise InvalidInput("MALFORMED") from error


def compose(call: Mapping, route: Mapping, pickups: Sequence[Mapping], legs: Sequence[Mapping], cost_version: str,
            now: datetime) -> tuple[dict, str] | None:
    """(후보, bay_id). 맞는 지점·칸·경로가 없으면 None, 미확인 경로나 어긋난 근거는 InvalidInput."""
    try:
        return _compose(call, route, pickups, legs, cost_version, now)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError) as error:
        raise InvalidInput("MALFORMED") from error


def _compose(call, route, pickups, legs, cost_version, now) -> tuple[dict, str] | None:
    riders, deadline = call["riders"], call["wait_limit_at"]
    _check(call["mode"] == "PARTY_ONLY" and call["taxi_type"] in PARTY_TAXIS, "PARTY_INELIGIBLE")
    _check(type(call["headcount"]) is int and call["headcount"] == len(riders), "RIDER_MISMATCH")
    _check(all(type(v) is int and v > 0 for v in (call["party_route_version"], route["route_version"])), "ROUTE_NOT_CONFIRMED")
    _check(all(call[name] is None or _is_count(call[name]) for name in ("walk_limit_seconds", "detour_limit_seconds")), "MALFORMED")
    _check(route["status"] == "CONFIRMED" and route["route_version"] == call["party_route_version"]
           and route["taxi_type"] == call["taxi_type"] and sorted(route["confirmed_ids"]) == sorted(riders), "ROUTE_NOT_CONFIRMED")
    _check(now < deadline, "WAIT_EXPIRED")
    _check(call["ready_at"] <= now, "NOT_READY")  # rules.is_ready와 같은 기준
    _check(bool(pickups), "PICKUP_MISSING")

    options, points = [], set()
    for pickup in pickups:
        point, walk = pickup["pickup_point_id"], pickup["walk_seconds"]
        _check(point not in points, "DUPLICATE_PICKUP")
        points.add(point)
        _check(all(map(_is_count, (walk, pickup["cutoff_lead_seconds"], pickup["stop_seconds"]))) and pickup["stop_seconds"] > 0, "MALFORMED")
        bays = [b["bay_id"] for b in pickup["bays"]]
        _check(len(set(bays)) == len(bays), "DUPLICATE_BAY")
        # 빈 칸이 없어 건너뛰기 전에 정차와 비용부터 본다. 잘못된 입력이 후보 없음으로 보이지 않게 한다
        if not fixed_route(route["stops"], riders, point, now, legs, cost_version, call["detour_limit_seconds"], now):
            continue
        if call["walk_limit_seconds"] is not None and walk > call["walk_limit_seconds"]:
            continue
        stop, lead = timedelta(seconds=pickup["stop_seconds"]), timedelta(seconds=pickup["cutoff_lead_seconds"])
        # 확보 마감(승차 - 여유)은 지금보다 뒤여야 한다
        earliest = max(_ceil(max(call["ready_at"], now + timedelta(seconds=walk) + HOLD)), (now + lead).replace(microsecond=0) + SECOND)
        for bay in pickup["bays"]:
            window = _first_window(bay, pickup["blocked"], earliest, deadline, stop)
            if not window:
                continue
            plan = fixed_route(route["stops"], riders, point, window[0], legs, cost_version, call["detour_limit_seconds"], now)
            if plan:
                driven = [sum(x[name] for x in plan["legs"]) for name in ("duration_seconds", "distance_m")]
                order = (window[0], walk, *driven, pickup["zone_id"], point, bay["bay_id"])
                options.append((order, window[1], plan))
    if not options:
        return None
    (pickup_at, walk, _, _, zone, point, bay_id), until, plan = min(options, key=lambda x: x[0])

    key = json.dumps([call["call_id"], call["version"], call["party_route_version"], cost_version, zone, point, bay_id, walk, plan],
                     ensure_ascii=False)
    name = hashlib.sha256(key.encode()).hexdigest()[:24]
    refs = [{"call_id": call["call_id"], "version": call["version"], "party_route_version": call["party_route_version"]}]
    return {"candidate_id": f"P-{name}", "route_plan_id": f"PR-{name}", "route_plan_version": 1, "calls": refs, "zone_id": zone,
            "pickup_point_id": point, "boarding_window": {"from": utc_z(pickup_at), "until": utc_z(until)},
            "seat_count": call["headcount"], "route_plan": plan}, bay_id


def _build(saved_stops, riders, point, pickup_at, legs, cost_version, limit, now) -> dict | None:
    _check(now.utcoffset() is not None and pickup_at.utcoffset() is not None, "MALFORMED")
    _check(limit is None or _is_count(limit), "MALFORMED")
    _check(all(_is_count(s["sequence"]) for s in saved_stops), "BAD_ORDER")  # True는 1과 같아 따로 거른다
    ordered = sorted(saved_stops, key=lambda s: s["sequence"])
    _check([s["sequence"] for s in ordered] == list(range(1, len(ordered) + 1)), "BAD_ORDER")
    dropped = [i for s in ordered for i in s["participant_ids"]]
    _check(1 <= len(riders) <= MAX_RIDERS and sorted(dropped) == sorted(riders), "RIDER_MISMATCH")
    stop_ids = []
    for stop in ordered:
        same = {riders[i] for i in stop["participant_ids"]}
        _check(len(same) == 1, "RIDER_MISMATCH")
        stop_ids.append(same.pop())
    _check(len(set(stop_ids)) == len(stop_ids), "RIDER_MISMATCH")  # 같은 목적지는 확인한 한 정차에서 함께 내린다

    costs: dict[tuple[str, str], list[Mapping]] = {}
    for leg in legs:
        same = costs.setdefault((leg["from"], leg["to"]), [])
        _check(not same or same[0] == leg, "COST_CONFLICT")
        same.append(leg)
    direct = [_cost(costs, (point, stop_id), cost_version, now) for stop_id in stop_ids]
    path = [_cost(costs, way, cost_version, now) for way in zip([point, *stop_ids], stop_ids)]
    if None in direct or None in path:
        return None

    stops, ridden, times, aboard, elapsed, start = [], [], [], sorted(riders), 0, point
    for stop, stop_id, (duration, distance), (solo, _) in zip(ordered, stop_ids, path, direct):
        alight, elapsed = sorted(stop["participant_ids"]), elapsed + duration
        ridden.append({"from": start, "to": stop_id, "duration_seconds": duration, "distance_m": distance, "on_board": aboard})
        stops.append({"sequence": stop["sequence"], "stop_id": stop_id, "alight": alight, "eta": utc_z(pickup_at + timedelta(seconds=elapsed))})
        times += [{"participant_id": i, "solo_seconds": solo, "pooled_seconds": elapsed, "detour_seconds": max(0, elapsed - solo)} for i in alight]
        aboard, start = [i for i in aboard if i not in alight], stop_id
    if limit is not None and any(x["detour_seconds"] > limit for x in times):
        return None
    return {"pickup_at": utc_z(pickup_at), "stops": stops, "passenger_times": sorted(times, key=lambda x: x["participant_id"]), "legs": ridden}


def _cost(costs: Mapping, way: tuple[str, str], cost_version: str, now: datetime) -> tuple[int, int] | None:
    """쓰는 방향의 (초, m). NO_ROUTE면 None. 버전과 기한은 NO_ROUTE도 본다.

    300 == 300.0이라 같은 방향의 줄을 하나씩 본다. 그러지 않으면 입력 순서에 따라 결과가 달라진다.
    """
    _check(way in costs, "COST_MISSING")
    return [_leg_cost(leg, cost_version, now) for leg in costs[way]][0]


def _leg_cost(leg: Mapping, cost_version: str, now: datetime) -> tuple[int, int] | None:
    _check(bool(cost_version) and leg["route_cost_version"] == cost_version, "COST_VERSION_MISMATCH")
    _check(now < leg["valid_until"], "COST_STALE")
    _check(leg["status"] in ("OK", "NO_ROUTE"), "BAD_COST")
    if leg["status"] == "NO_ROUTE":
        return None
    _check(_is_count(leg["duration_seconds"]) and _is_count(leg["distance_m"]), "BAD_COST")
    return leg["duration_seconds"], leg["distance_m"]


def _is_count(value) -> bool:
    return type(value) is int and value >= 0


def _check(is_ok: bool, reason: str) -> None:
    if not is_ok:
        raise InvalidInput(reason)
