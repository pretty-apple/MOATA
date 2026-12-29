"""일반 즉시 단독 호출의 경유지 한 곳 (#370). 승차 → 경유 → 하차 순서와 구간 비용을 만든다. 읽기·저장·기사 요청은 하지 않는다.

call = {"call_id", "status", "mode", "scheduled_at", "version", "route_version", "dispatch_generation", "taxi_type", "wait_limit_at",
        "rep_id", "via": {"lat", "lng"} | None, "dropoff": {"lat", "lng"}}
pickups = [{"pickup_point_id", "lat", "lng"}], answers는 #288 경로 비용 답 그대로다.
경유지는 사람이 내리지 않으므로 stops(하차)에 넣지 않고 legs의 두 구간으로만 남긴다. 두 구간이 다 있어야 하며 하나라도 없으면 직행으로 바꾸지 않는다.
stops의 종류, 기사 내비 목적지, dispatch.assigned에 경유를 드러내는 것은 계약 승인 뒤의 일이다.
"""
from collections.abc import Mapping
from datetime import datetime, timedelta

from core.http import utc_z
from dispatch import planning, rules

VIA, DROPOFF = "VIA", "STOP-1"  # 단독의 하차지는 하나다


def queries(call: Mapping, pickups: list[Mapping]) -> list[dict]:
    starts = {p["pickup_point_id"]: {"lat": p["lat"], "lng": p["lng"]} for p in pickups}
    return [{"from": point, "to": VIA, "origin": at, "destination": call["via"]} for point, at in sorted(starts.items())] + [
        {"from": VIA, "to": DROPOFF, "origin": call["via"], "destination": call["dropoff"]}]


def route(call: Mapping, pickups: list[Mapping], answers, cost_version: str, now: datetime) -> dict:
    """READY면 {outcome, routes: {지점: [구간, 구간]}, basis}. 그 밖에는 {outcome: EXCLUDED|HOLD|EMPTY, reason}."""
    if reason := _excluded(call):
        return {"outcome": "EXCLUDED", "reason": reason}
    pairs = [(q["from"], q["to"]) for q in queries(call, pickups)]
    if not (isinstance(answers, list) and all(isinstance(a, dict) for a in answers)):
        return _hold("COST_INVALID")
    try:
        costs = planning.build_costs(pairs, answers, {}, now)
    except planning.CostsUnavailable as e:
        return _hold(f"COST_{e}")
    except TypeError:
        return _hold("COST_INVALID")
    if costs["route_cost_version"] != cost_version:
        return _hold("COST_VERSION_MISMATCH")
    legs = {(x["from"], x["to"]): x for x in costs["route_costs"]}
    last = legs.get((VIA, DROPOFF))
    routes = {point: [legs[point, to], last] for point, to in pairs if to == VIA and (point, to) in legs and last}
    if not routes:
        return {"outcome": "EMPTY", "reason": "NO_ROUTE"}
    until = min(a["valid_until"] for a in answers if (a.get("from"), a.get("to")) in pairs)
    return {"outcome": "READY", "routes": routes, "basis": _basis(call) | {"route_cost_version": cost_version, "valid_until": until}}


def plan(call: Mapping, found: Mapping, pickup_point_id: str, pickup_at: datetime) -> dict:
    """route가 READY로 준 지점의 경로 계획."""
    rider, legs = call["rep_id"], found["routes"][pickup_point_id]
    total = sum(leg["duration_seconds"] for leg in legs)
    return {"pickup_at": utc_z(pickup_at),
            "stops": [{"sequence": 1, "stop_id": DROPOFF, "alight": [rider], "eta": utc_z(pickup_at + timedelta(seconds=total))}],
            "passenger_times": [{"participant_id": rider, "solo_seconds": total, "pooled_seconds": total, "detour_seconds": 0}],
            "legs": [{**leg, "on_board": [rider]} for leg in legs]}


def stale(basis: Mapping, call: Mapping, cost_version: str, now: datetime) -> str | None:
    """route의 결과를 쓰기 직전 다시 본다. call은 지금 값이다."""
    current = _basis(call)
    if any(current[name] != basis[name] for name in ("call_id", "status", "version", "route_version", "dispatch_generation")):
        return "CALL_CHANGED"
    if (current["via"], current["dropoff"]) != (basis["via"], basis["dropoff"]):
        return "ROUTE_CHANGED"
    if _excluded(call):  # 버전이 그대로여도 방식·차종·예약이 어긋난 호출에는 쓰지 않는다
        return "CALL_CHANGED"
    if cost_version != basis["route_cost_version"]:
        return "COST_VERSION_MISMATCH"
    if now >= call["wait_limit_at"]:
        return "WAIT_EXPIRED"
    return "COST_STALE" if now >= basis["valid_until"] else None


def _excluded(call: Mapping) -> str | None:
    if call["mode"] != "SOLO":
        return "NOT_SOLO"
    if call["scheduled_at"]:
        return "RESERVATION"
    if call["status"] != "REQUESTED":
        return "NOT_REQUESTED"
    if call["taxi_type"] != rules.TAXI_TYPE:
        return "UNSUPPORTED_VEHICLE"
    return None if call["via"] else "NO_WAYPOINT"


def _basis(call: Mapping) -> dict:
    """좌표는 값으로 굳힌다. 같은 사전을 들고 있으면 제자리 변경을 못 본다."""
    return {name: call[name] for name in ("call_id", "status", "version", "route_version", "dispatch_generation")} | {
        name: call[name] and (call[name]["lat"], call[name]["lng"]) for name in ("via", "dropoff")}


def _hold(reason: str) -> dict:
    return {"outcome": "HOLD", "reason": reason}
