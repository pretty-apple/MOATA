"""준비된 외부 동승 두 호출의 입력을 모아 pipeline.offer를 한 번 부른다. 워커와 라우터는 이 모듈을 부르지 않는다.

공급자(부르는 쪽이 주입한다. dispatch.solo_inputs와 같은 모양이고 None이면 그 원천이 없는 것이다. 제한 시간은 공급자가 지킨다)
  walks(출발지, [{pickup_point_id, lat, lng}]) -> [{pickup_point_id, status: OK|NO_ROUTE, walk_seconds, source: ROUTE|ESTIMATE}]
  legs([{from, to, origin, destination}], 출발 시각) -> planning.build_costs의 answers. 물은 방향마다 정확히 한 건
  cost_version() -> 지금 믿을 수 있는 비용 버전

사용 경계: 여기서 보는 것은 pipeline.offer를 부르기 직전까지다. 그 뒤 등록·견적·확보하는 사이에 바뀐 좌표, 끝난 비용 기한,
바뀐 비용 버전까지 막아 주지 않는다. 그 보장은 배차(B)의 저장 단계에 있어야 하므로, 합의되기 전에는 자동으로 부르지 않는다.
"""
import logging
from copy import deepcopy
from datetime import datetime

from dispatch import pipeline, planning, service, supply
from dispatch import repository as repo

log = logging.getLogger("uvicorn.error")

SECONDS = 5  # pipeline.offer의 기본 작업 시간. 비용 기한이 더 짧으면 그만큼 줄인다
LIMITS = ("gender_rule", "max_size", "walk_limit", "wait_limit", "detour_limit")
POLICY = ("zone_id", "stop_seconds", "cutoff_lead_seconds")


class _Stop(Exception):
    """제안하지 않는다. 값은 거절 사유다."""


async def offer_first(connect, job_id: str, call_ids: list[str], points: list[dict], *, walks, legs, cost_version, demo: bool = False) -> dict:
    """입력이 모두 확인됐을 때만 pipeline.offer의 결과를 그대로 준다. 아니면 아무것도 저장하지 않고 REJECTED다.

    points는 planning.pickup_places의 points다. 대표가 답하고 걸어올 시간을 두고 open을 준다. 지금 바로 탈 수 있게 주면
    승차 시각이 지금 + 도보라, 동의를 기다리는 사이 걸어서 닿을 수 없게 된다.
    demo가 True일 때만 ESTIMATE 도보를 받는다. 이미 등록한 job_id는 이어 가지 않는다.
    """
    call_ids = sorted(call_ids)  # 기다리는 사이 부른 쪽이 목록을 바꿔도 확인한 두 호출을 그대로 넘긴다
    try:
        places, costs, seconds = await _prepare(connect, job_id, call_ids, deepcopy(points), walks, legs, cost_version, demo is True)
    except _Stop as stop:
        return service.rejected(str(stop))
    return await pipeline.offer(connect, job_id, call_ids, places, costs, seconds)


async def _prepare(connect, job_id, call_ids, points, walks, legs, cost_version, demo) -> tuple[dict, dict, int]:
    """지도는 연결을 쥐지 않고 기다리고, 다 받은 뒤 다시 읽어 처음 읽은 것과 대조한다."""
    if len(call_ids) != 2 or call_ids[0] == call_ids[1]:
        raise _Stop("CALL_PAIR_REQUIRED")
    point_ids = [p.get("pickup_point_id") for p in points]
    before = await _read(connect, job_id, call_ids, point_ids)
    _check(before, points)
    walked = {}
    for call in before["calls"]:
        rows = await _ask("WALK", walks, _at(call), [{"pickup_point_id": z["pickup_point_id"], **_at(z)} for z in before["zones"]])
        walked |= {(call["call_id"], point): seconds for point, seconds in _walk_seconds(rows, point_ids, demo).items()}
    points = [p for p in points if all((i, p["pickup_point_id"]) in walked for i in call_ids)]
    shared = {x["pickup_point_id"] for found in _places(before, points, walked).values() for x in found}
    points = [p for p in points if p["pickup_point_id"] in shared]  # 다시 계산할 때 비용을 묻지 않은 지점이 끼지 않게 한다

    ids, stops = planning.dropoff_stops({p["participant_id"]: p["dropoff"] for p in before["people"]})
    if stops.keys() & set(point_ids):
        raise _Stop("POINT_ID_CONFLICT")
    spots = {z["pickup_point_id"]: _at(z) for z in before["zones"]} | {ids[p["participant_id"]]: _at(p) for p in before["people"]}
    queries = planning.leg_queries(shared, stops)
    answers = await _ask("COST", legs, [{"from": a, "to": b, "origin": spots[a], "destination": spots[b]} for a, b in queries], before["now"])
    current = await _ask("COST_VERSION", cost_version)

    after = await _read(connect, job_id, call_ids, point_ids)
    if {**before, "now": None} != {**after, "now": None}:
        raise _Stop("INPUT_CHANGED")
    costs, seconds = _costs(queries, answers, ids, after["now"], current)
    routed = {(leg["from"], leg["to"]) for leg in costs["route_costs"]}
    places = {i: [x for x in found if all((x["pickup_point_id"], stop) in routed for stop in stops)]
              for i, found in _places(after, points, walked).items()}
    if not all(places.values()):
        raise _Stop("NO_ROUTE")
    return places, costs, seconds


async def _read(connect, job_id: str, call_ids: list[str], point_ids: list[str]) -> dict:
    """한 시점의 스냅샷과, 그것을 다 읽은 뒤의 시각. 잠그지 않는다."""
    async with connect() as conn:
        async with conn.transaction():
            await conn.execute("set transaction isolation level repeatable read read only")
            job = await repo.row(conn, "select 1 as found from dispatch_jobs where job_id = %s", job_id)
            calls = await repo.rows(
                conn, "select c.call_id, c.party_id, c.status, c.mode, c.version, c.dispatch_generation, c.dispatch_job_id, c.active_proposal_id,"
                " c.scheduled_at, c.requested_at, c.wait_limit_at, c.policy_id, st_y(c.origin::geometry) as lat, st_x(c.origin::geometry) as lng,"
                " p.route_version, k.ready_at, to_jsonb(k) as conditions"
                " from calls c join parties p using (party_id) left join call_conditions k using (call_id) where c.call_id = any(%s) order by c.call_id",
                call_ids)
            people = await repo.rows(
                conn, "select party_id, participant_id, member_id, role, dropoff::text as dropoff, st_y(dropoff::geometry) as lat,"
                " st_x(dropoff::geometry) as lng from party_members where party_id = any(%s) and invite_status = 'ACCEPTED' order by participant_id",
                [c["party_id"] for c in calls])
            zones = await repo.rows(
                conn, "select zone_id, z.status, st_y(z.location::geometry) as lat, st_x(z.location::geometry) as lng, d.pickup_point_id, d.revision,"
                " d.stop_seconds, d.cutoff_lead_seconds from zones z join dispatch_pickup_policy d using (zone_id)"
                " where d.pickup_point_id = any(%s) order by d.pickup_point_id, zone_id", point_ids)
        now = await repo.clock(conn)  # 먼저 읽으면 조회하는 사이 끝난 비용을 유효하다고 본다. 시험 시계는 표라서 스냅샷 밖에서 읽어야 지금 값이다
    return {"now": now, "job": job, "calls": calls, "people": people, "zones": zones}


def _at(row: dict) -> dict:
    return {"lat": row["lat"], "lng": row["lng"]}


def _check(snap: dict, points: list[dict]) -> None:
    if snap["job"]:
        raise _Stop("JOB_ALREADY_REGISTERED")
    if len(snap["calls"]) != 2:
        raise _Stop("CALL_NOT_FOUND")
    for call in snap["calls"]:
        if (call["status"], call["mode"]) != ("REQUESTED", "EXTERNAL_POOL") or call["active_proposal_id"] or call["scheduled_at"]:
            raise _Stop("CALL_NOT_WAITING")
        conditions = call["conditions"] or {}
        if None in (call["wait_limit_at"], call["ready_at"], *(conditions.get(k) for k in LIMITS)):
            raise _Stop("MISSING_LIMIT")
        dropoffs = [p["dropoff"] for p in snap["people"] if p["party_id"] == call["party_id"]]
        if not dropoffs or None in dropoffs:
            raise _Stop("DROPOFF_MISSING")
    zones = {z["pickup_point_id"]: z for z in snap["zones"]}
    if not points or not len(zones) == len(snap["zones"]) == len(points):
        raise _Stop("POLICY_MISSING")
    for point in points:
        zone = zones[point["pickup_point_id"]]
        if zone["status"] != "OPEN":
            raise _Stop("PLACE_CLOSED")
        if any(point.get(k) != zone[k] for k in POLICY):
            raise _Stop("POLICY_CHANGED")


async def _ask(kind: str, provide, *given):
    if provide is None:
        raise _Stop(f"{kind}_MISSING")
    try:
        return deepcopy(await provide(*given))  # 다음 조회를 기다리는 사이 공급자가 답을 고쳐도 받은 값으로 판단한다
    except Exception as e:  # 외부 조회가 어떤 이유로 실패하든 제안만 하지 않는다. 오류의 글에는 좌표가 섞일 수 있어 종류만 남긴다
        log.warning("첫 제안의 입력을 조회하지 못함: %s %s", kind, type(e).__name__)
        raise _Stop(f"{kind}_FAILED") from e


def _is_answered(rows, key, asked: list) -> bool:
    """물은 것마다 답이 정확히 한 건인지. asked에는 겹치는 것이 없다."""
    if not (isinstance(rows, list) and all(isinstance(r, dict) for r in rows)):
        return False
    found = [key(r) for r in rows]
    return len(found) == len(asked) and all(item in found for item in asked)


def _walk_seconds(rows, point_ids: list[str], demo: bool) -> dict[str, int]:
    """{걸어갈 수 있는 지점: 초}. 빠진 답을 0초나 어림값으로 채우지 않는다."""
    if not _is_answered(rows, lambda r: r.get("pickup_point_id"), point_ids):
        raise _Stop("WALK_MISMATCH")
    found = {}
    for row in rows:
        status, seconds, source = (row.get(k) for k in ("status", "walk_seconds", "source"))
        if status == "NO_ROUTE":
            continue
        if status != "OK" or type(seconds) is not int or seconds < 0 or source not in ("ROUTE", "ESTIMATE"):
            raise _Stop("WALK_INVALID")
        if source == "ESTIMATE" and not demo:
            raise _Stop("WALK_ESTIMATE_NOT_ALLOWED")
        found[row["pickup_point_id"]] = seconds
    return found


def _places(snap: dict, points: list[dict], walked: dict) -> dict[str, list[dict]]:
    """두 호출이 같은 시각에 탈 수 있는 지점만 남긴 승차 후보."""
    calls = [{"call_id": c["call_id"], "ready_at": c["ready_at"], "walk_limit_seconds": c["conditions"]["walk_limit"] * 60} for c in snap["calls"]]
    try:
        found = planning.pickup_places(calls, points, walked, snap["now"])
    except planning.MissingSource as e:
        raise _Stop("POLICY_MISSING") from e
    windows = {}
    for x in (x for rows in found.values() for x in rows):
        windows.setdefault(x["pickup_point_id"], []).append(x["boarding_window"])
    # until은 배타라 경계만 닿으면 함께 탈 수 없다. 시각은 모두 같은 UTC 초 단위 글이라 그대로 견준다
    common = {point for point, seen in windows.items()
              if len(seen) == len(found) and max(s["from"] for s in seen) < min(s["until"] for s in seen)}
    if not common:
        raise _Stop("NO_COMMON_POINT")
    places = {i: [x for x in rows if x["pickup_point_id"] in common] for i, rows in found.items()}
    if len(planning.split_by_stop(places, points)) != 1:  # 정차 시간이 다른 지점은 한 작업에 넣지 않는다
        raise _Stop("STOP_SECONDS_MIXED")
    return places


def _costs(queries: list[tuple], answers, ids: dict[str, str], now: datetime, current) -> tuple[dict, int]:
    """(pipeline.offer의 costs, 작업에 줄 초). 가장 먼저 끝나는 답의 기한을 따른다."""
    if not _is_answered(answers, lambda a: (a.get("from"), a.get("to")), queries):
        raise _Stop("COST_MISMATCH")
    try:
        costs = planning.build_costs(queries, answers, ids, now)
    except planning.CostsUnavailable as e:
        raise _Stop(f"COST_{e}") from e
    if not (isinstance(current, str) and current.strip()):
        raise _Stop("COST_VERSION_UNKNOWN")
    # 도착 시각의 버전이 다르면 pipeline.offer는 작업을 등록한 뒤에야 버린다
    if supply.source is None:
        raise _Stop("ROUTE_COST_UNKNOWN")
    if not costs["route_cost_version"] == current == supply.source[1]:
        raise _Stop("COST_VERSION_MISMATCH")
    left = int((min(a["valid_until"] for a in answers) - now).total_seconds())
    if left < 1:  # 작업 마감은 초 단위라 1초도 남지 않은 비용으로는 시작하지 않는다
        raise _Stop("COST_STALE")
    return costs, min(SECONDS, left)
