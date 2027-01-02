"""즉시 단독 호출의 후보와 승차 칸 (#274). 모아 둔 입력(solo_inputs.collect의 결과)에서 하나를 고른다. 저장하지 않는다.

None은 확인해 보니 태울 수 있는 곳이 없다는 뜻이다. 근거가 모자라거나 등록한 작업과 다르면 InvalidInput을 올려 견적과 확보 전에 멈춘다.
shortcut: 일행 참여자는 대표만 저장되므로 2~4명은 후보까지만 만든다. 확보는 rules.check_group이 거절하며 참여자 저장이 정해지면 풀린다.
shortcut: 비용 유효기한은 후보를 고를 때만 본다. 확보 시점에 다시 보려면 견적·확보 연결(#277)에서 다시 모아 만든다.
"""
import hashlib
import json
from collections.abc import Callable, Mapping
from copy import deepcopy
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import planning, quoting, rules
from dispatch import repository as repo

SECOND = timedelta(seconds=1)
TAXI_TYPES = (rules.TAXI_TYPE, "DELUXE")
ORIGINAL = "select c.mode, c.via is not null as goes_via, k.taxi_type from calls c join call_conditions k using (call_id) where c.call_id = %s"


class InvalidInput(Exception):
    """후보 없음과 구분한다. 부르는 쪽은 입력을 다시 모아야 한다."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def builder(found: Mapping) -> Callable:
    """quoting.hold_single에 넘길 build_alone(conn, job_id). 작업, 호출 세대, 호출의 방식·차종, 지금 시각만 읽는다."""
    found = deepcopy(dict(found))

    async def build_alone(conn: AsyncConnection, job_id: str) -> tuple[dict, str] | None:
        async with conn.transaction():
            job = await repo.row(conn, "select request_body from dispatch_jobs where job_id = %s", job_id)
            call = await repo.row(conn, "select dispatch_job_id, dispatch_generation from calls where call_id = %s", found.get("call_id"))
            original = await repo.row(conn, ORIGINAL, found.get("call_id"))
            now = await repo.clock(conn)
        if not job or not call or call["dispatch_job_id"] != job_id or job["request_body"].get("job_id") != job_id:
            raise InvalidInput("JOB_MISMATCH")
        # 호출에 저장된 차종이 모은 입력과 다르거나 없으면 다른 차종으로 대신하지 않는다
        if found.get("outcome") == "READY" and (not original or (original["mode"], original["taxi_type"]) != ("SOLO", found.get("taxi_type"))):
            raise InvalidInput("CALL_CHANGED")
        if found.get("outcome") == "READY" and bool(original.get("goes_via")) != ("via_ids" in found):
            raise InvalidInput("ROUTE_CHANGED")
        return choose(found, job["request_body"], call["dispatch_generation"], now)
    return build_alone


def choose(found: Mapping, request: Mapping, generation: int, now: datetime) -> tuple[dict, str] | None:
    """request = 등록한 작업의 요청, generation = 호출의 지금 배차 세대. (후보, 칸 ID) 또는 None."""
    try:
        return _choose(found, request, generation, now)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError) as e:
        raise InvalidInput("MALFORMED") from e


def _check(is_right: bool, reason: str) -> None:
    if not is_right:
        raise InvalidInput(reason)


def _count(value, low: int = 0) -> int:
    _check(type(value) is int and value >= low, "BAD_NUMBER")
    return value


def _time(value: str) -> datetime:
    at = datetime.fromisoformat(value)
    _check(at.utcoffset() == timedelta(0), "NOT_UTC")
    return at


def _ceil(at: datetime) -> datetime:
    return at if not at.microsecond else at.replace(microsecond=0) + SECOND


def _choose(found: Mapping, request: Mapping, generation: int, now: datetime) -> tuple[dict, str] | None:
    call, = request["calls"]
    _check(isinstance(request["job_id"], str) and bool(request["job_id"].strip()), "JOB_MISMATCH")
    _check(found["call_id"] == call["call_id"], "CALL_CHANGED")
    if found["outcome"] == "EMPTY":
        return None
    _check(found["outcome"] == "READY", "NOT_READY_INPUT")
    rep, wait_limit = _check_basis(found, request, call, generation, now)
    stop_id, via_ids = found["dropoff_ids"][rep], found.get("via_ids")
    legs = _legs(found, request, now)
    registered = _registered_pickups(call)
    ready_at = _time(found["ready_at"])

    _check(bool(found["pickups"]), "PICKUP_MISSING")  # 곳이 없으면 EMPTY로 온다. READY인데 비었으면 누락이다
    options, points = [], set()
    for pickup in found["pickups"]:
        point, walk = pickup["pickup_point_id"], _count(pickup["walk_seconds"])
        stop = timedelta(seconds=_count(pickup["stop_seconds"], 1))
        lead = timedelta(seconds=_count(pickup["cutoff_lead_seconds"]))
        _check(point not in points, "DUPLICATE_PICKUP")
        points.add(point)
        _check(registered.get(point) == (pickup["zone_id"], walk), "PICKUP_CHANGED")
        ways = planning.solo_ways(point, stop_id, via_ids)
        _check(all(way in legs for way in ways), "COST_MISSING")
        path = [legs[way] for way in ways]
        bays = [b["bay_id"] for b in pickup["bays"]]
        _check(len(set(bays)) == len(bays), "DUPLICATE_BAY")
        if any(leg["status"] != "OK" for leg in path):
            continue
        # 확보 마감(승차 - 여유)은 지금보다 뒤여야 한다
        earliest = max(_ceil(max(ready_at, now + timedelta(seconds=walk) + rules.HOLD)), (now + lead).replace(microsecond=0) + SECOND)
        for bay in pickup["bays"]:
            if window := _first_window(bay, pickup["blocked"], earliest, wait_limit, stop):
                order = (window[0], walk, *(sum(leg[k] for leg in path) for k in ("duration_seconds", "distance_m")), pickup["zone_id"], point, bay["bay_id"])
                options.append((order, window[1], path))
    if not options:
        return None
    (pickup_at, walk, duration, distance, zone, point, bay_id), until, path = min(options, key=lambda option: option[0])
    route = [{k: leg[k] for k in ("from", "to", "duration_seconds", "distance_m")} | {"on_board": [rep]} for leg in path]

    refs = [{"call_id": call["call_id"], "version": call["version"], "party_route_version": call["party_route_version"]}]
    key = json.dumps([request["job_id"], found["expected"], found["route_cost_version"], zone, point, bay_id, utc_z(pickup_at),
                      stop_id, duration, distance, walk, *(route if via_ids else ())], ensure_ascii=False)
    name = hashlib.sha256(key.encode()).hexdigest()[:24]
    plan = {"pickup_at": utc_z(pickup_at),
            "stops": [{"sequence": 1, "stop_id": stop_id, "alight": [rep], "eta": utc_z(pickup_at + timedelta(seconds=duration))}],
            "passenger_times": [{"participant_id": rep, "solo_seconds": duration, "pooled_seconds": duration, "detour_seconds": 0}],
            "legs": route}
    candidate = {"candidate_id": f"S-{name}", "route_plan_id": f"SR-{name}", "route_plan_version": 1, "calls": refs, "zone_id": zone,
                 "pickup_point_id": point, "boarding_window": {"from": utc_z(pickup_at), "until": utc_z(until)},
                 "seat_count": found["headcount"], "route_plan": plan}
    return candidate, bay_id


def _check_basis(found: Mapping, request: Mapping, call: Mapping, generation: int, now: datetime) -> tuple[str, datetime]:
    """등록한 작업과 같은 근거인지. (대표, 최초 대기 마감)."""
    party, = request["party_snapshots"]
    rider, = party["participants"]
    rep, headcount = found["rep_id"], _count(found["headcount"], 1)
    version, route_version, was = found["expected"]
    _check((version, route_version) == (call["version"], call["party_route_version"]) and generation == was + 1, "CALL_CHANGED")
    _check(party["mode"] == "SOLO" and party["taxi_type"] == found["taxi_type"] in TAXI_TYPES, "NOT_SOLO")
    _check(headcount <= quoting.SEATS and headcount == party["headcount"], "PARTY_CHANGED")
    _check((found["party_id"], rep, rep) == (party["party_id"], party["rep_id"], rider["participant_id"]), "PARTY_CHANGED")
    _check(found["dropoff_ids"] == {rep: rider["dropoff_id"]}, "ROUTE_CHANGED")
    _check(bool(found["route_cost_version"]) and found["route_cost_version"] == request["route_cost_version"], "COST_VERSION_MISMATCH")
    wait_limit = _time(found["wait_limit_at"])
    _check(wait_limit == _time(call["wait_limit_at"]), "LIMIT_CHANGED")
    _check(_time(found["ready_at"]) <= now, "NOT_READY")
    _check(now < wait_limit and now < _time(request["deadline"]), "EXPIRED")
    _check(now < _time(found["valid_until"]), "COST_STALE")
    return rep, wait_limit


def _registered_pickups(call: Mapping) -> dict[str, tuple[str, int]]:
    """{지점: (구역, 보행 초)}. 확보는 지점 ID로 등록한 보행 초를 읽으므로 같은 지점이 두 번 있으면 받지 않는다."""
    registered: dict[str, tuple[str, int]] = {}
    for spot in call["pickup_candidates"]:
        point = spot["pickup_point_id"]
        _check(point not in registered, "DUPLICATE_PICKUP")
        registered[point] = spot["zone_id"], _count(spot["walk_seconds"])
    return registered


def _costs(rows: list) -> dict[tuple[str, str], tuple[int, int]]:
    """{(출발, 도착): (초, m)}. 같은 방향에 다른 값은 받지 않는다."""
    costs: dict[tuple[str, str], tuple[int, int]] = {}
    for row in rows:
        value = _count(row["duration_seconds"]), _count(row["distance_m"])
        _check(costs.setdefault((row["from"], row["to"]), value) == value, "COST_CONFLICT")
    return costs


def _legs(found: Mapping, request: Mapping, now: datetime) -> dict[tuple[str, str], Mapping]:
    """{(출발, 도착): 구간}. NO_ROUTE도 버전과 기한을 본다. OK 구간, 입력의 비용, 등록한 비용이 서로 같아야 한다."""
    legs: dict[tuple[str, str], Mapping] = {}
    ok, untils = {}, []
    for leg in found["route_legs"]:
        way = leg["from"], leg["to"]
        _check(legs.setdefault(way, leg) == leg, "COST_CONFLICT")
        _check(leg["status"] in ("OK", "NO_ROUTE"), "BAD_COST")
        _check(leg["route_cost_version"] == found["route_cost_version"], "COST_VERSION_MISMATCH")
        untils.append(_time(leg["valid_until"]))
        _check(now < untils[-1], "COST_STALE")
        if leg["status"] == "OK":
            ok[way] = _count(leg["duration_seconds"]), _count(leg["distance_m"])
    _check(bool(untils) and _time(found["valid_until"]) == min(untils), "COST_STALE")
    costs = _costs(found["route_costs"])
    _check(costs == ok, "COST_CONFLICT")
    if "route_costs" in request:
        registered = _costs(request["route_costs"])
        _check(all(registered.get(way) == value for way, value in costs.items()), "COST_CHANGED")
    return legs


def _first_window(bay: Mapping, blocked: list, earliest: datetime, wait_limit: datetime, stop: timedelta) -> tuple[datetime, datetime] | None:
    """이 칸에서 가장 이른 [승차 시각, 그 시각을 고를 수 있는 끝). 정차 [p, p + stop)가 빈 구간 안이고 차단·정리 대기와 겹치지 않아야 한다."""
    taken = sorted(((_time(s["from"]), s["until"] and _time(s["until"])) for s in [*blocked, *bay["cleanup_pending"]]), key=lambda s: s[0])
    found = []
    for free in bay["free"]:
        for window in bay["boarding_windows"]:
            at = max(earliest, _ceil(_time(window["from"])), _ceil(_time(free["from"])))
            end = min(_time(window["until"]), wait_limit, _time(free["until"]) - stop + SECOND)
            for low, high in taken:  # 시작이 이른 것부터라 한 번 밀린 시각은 앞의 것과 다시 겹치지 않는다
                if low < at + stop and (high is None or high > at):
                    at = end if high is None else _ceil(high)
                elif low >= at + stop:
                    end = min(end, low - stop + SECOND)
                    break
            if at < end:
                found.append((at, end))
    return min(found, default=None)
