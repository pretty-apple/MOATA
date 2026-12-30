"""준비된 외부 동승 두 호출의 입력을 모아 pipeline.offer를 한 번 부른다. 운영 워커와 라우터는 이 모듈을 부르지 않는다.

공급자(부르는 쪽이 주입한다. dispatch.solo_inputs와 같은 모양이고 None이면 그 원천이 없는 것이다. 제한 시간은 공급자가 지킨다)
  walks(출발지, [{pickup_point_id, lat, lng}]) -> [{pickup_point_id, status: OK|NO_ROUTE, walk_seconds, source: ROUTE|ESTIMATE}]
  legs([{from, to, origin, destination}], 출발 시각) -> planning.build_costs의 answers. 물은 방향마다 정확히 한 건
  cost_version() -> 지금 믿을 수 있는 비용 버전

사용 경계: 여기서 보는 것은 pipeline.offer를 부르기 직전까지다. 그 뒤 등록·견적·확보하는 사이에 바뀐 좌표, 끝난 비용 기한,
바뀐 비용 버전까지 막아 주지 않는다. 그 보장은 배차(B)의 저장 단계에 있어야 하므로, 합의되기 전에는 자동으로 부르지 않는다.
offer_guarded는 검증용이다. 저장 단계가 쓰기 직전과 직후에 다시 볼 근거(Evidence)를 함께 넘기고, 보장은 그것을 받은 submit이 한다.
"""
import logging
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from typing import NamedTuple
from uuid import uuid4

from psycopg import AsyncConnection

from dispatch import pipeline, planning, service, supply
from dispatch import repository as repo

log = logging.getLogger("uvicorn.error")

SECONDS = 5  # pipeline.offer의 기본 작업 시간. 비용 기한이 더 짧으면 그만큼 줄인다
LIMITS = ("gender_rule", "max_size", "walk_limit", "wait_limit", "detour_limit")
POLICY = ("zone_id", "stop_seconds", "cutoff_lead_seconds")
GUARDED = "A290-"  # 이 이름으로 시작하는 작업은 근거 없이 저장하거나 이어 갈 수 없다


class _Stop(Exception):
    """제안하지 않는다. 값은 거절 사유다."""


class _Ready(NamedTuple):
    places: dict
    costs: dict
    seconds: int
    until: datetime  # 가장 먼저 끝나는 비용의 기한


@dataclass(frozen=True)
class Evidence:
    """계산 한 번의 근거. DB에 남기지 않으므로 프로세스가 끝나면 사라진다.

    basis는 계산을 시작하기 전에 읽은 원본이고 read(conn)은 같은 모양의 지금 값이다. 저장하는 쪽은 자기가 바꾼 칸만 옮겨 놓고 둘을 견준다.
    is_current는 cost.is_current에 이 계산의 버전과 기한을 묻는다. 배차 잠금 안에서 불리므로 밖을 조회하지 않는 것이어야 한다.
    저장하는 쪽의 한도가 비용 기한보다 이르면 before로 준다. 비용 기한을 늘리지는 못한다.
    """
    job_id: str
    call_ids: tuple[str, ...]
    route_cost_version: str
    cost_until: datetime  # 이 시각부터는 쓸 수 없다
    point_ids: tuple[str, ...]
    basis: dict = field(repr=False)
    check: Callable[[str, datetime], Awaitable[bool]] = field(repr=False)

    async def read(self, conn: AsyncConnection) -> dict:
        return await _read_basis(conn, list(self.call_ids), list(self.point_ids))

    async def is_current(self, before: datetime | None = None) -> bool:
        until = self.cost_until if before is None else min(before, self.cost_until)
        return await self.check(self.route_cost_version, until) is True


async def offer_guarded(connect, call_ids: list[str], points: list[dict], *, walks, cost, submit, demo: bool = False) -> dict:
    """입력과 근거를 모아 submit(job_id, 호출, places, costs, seconds, evidence=)을 한 번 부르고 그 결과를 그대로 준다.

    cost는 legs, cost_version, is_current를 가진 것(dispatch.route_cost_supply.traffic_source)이다. 부를 때마다 새 job_id로 처음부터 계산한다.
    submit을 부르기 전에 멈추면 아무것도 저장하지 않고 REJECTED다. points와 demo는 offer_first와 같다.
    """
    job_id, call_ids, points = f"{GUARDED}{uuid4()}", sorted(call_ids), deepcopy(points)
    legs, cost_version, check = (getattr(cost, name, None) for name in ("legs", "cost_version", "is_current"))
    try:
        if submit is None:
            raise _Stop("SUBMIT_MISSING")
        if check is None:
            raise _Stop("COST_CHECK_MISSING")
        point_ids = [p.get("pickup_point_id") for p in points]
        # 원본과 계산 입력을 한 스냅샷에서 읽는다. 따로 읽으면 그 사이 바뀐 값으로 계산하고, 저장 전에 되돌아온 원본과는 맞아 버린다
        async with connect() as conn:
            async with conn.transaction():
                await conn.execute("set transaction isolation level repeatable read read only")
                basis = await _read_basis(conn, call_ids, point_ids)
                before = await _load(conn, job_id, call_ids, point_ids)
            before["now"] = await repo.clock(conn)
        ready = await _prepare(connect, job_id, call_ids, points, walks, legs, cost_version, demo is True, before)
        used = {x["pickup_point_id"] for found in ready.places.values() for x in found}
        basis["zones"] = [z for z in basis["zones"] if z["pickup_point_id"] in used]
        evidence = Evidence(job_id, tuple(call_ids), ready.costs["route_cost_version"], ready.until, tuple(sorted(used)), basis, check)
        if not await _ask("COST_CHECK", evidence.is_current):
            raise _Stop("COST_STALE")
    except _Stop as stop:
        return service.rejected(str(stop))
    return await submit(job_id, call_ids, ready.places, ready.costs, ready.seconds, evidence=evidence)


async def _read_basis(conn: AsyncConnection, call_ids: list[str], point_ids: list[str]) -> dict:
    """두 호출과 일행, 승차 지점의 원본. 잠그지 않는다. 알림의 차례인 state_version은 조건이 아니라 넣지 않는다."""
    return {
        "calls": await repo.rows(
            conn, "select c.call_id, c.party_id, c.status, c.mode, c.version, c.dispatch_generation, c.dispatch_job_id, c.active_proposal_id,"
            " c.scheduled_at, c.requested_at, c.wait_limit_at, c.policy_id, c.agreed_cap, c.origin::text as origin, c.via::text as via,"
            " p.party_status, p.mode as party_mode, p.route_version, to_jsonb(k) as conditions"
            " from calls c join parties p using (party_id) left join call_conditions k using (call_id) where c.call_id = any(%s) order by c.call_id",
            call_ids),
        "people": await repo.rows(
            conn, "select m.party_id, m.participant_id, m.member_id, m.role, m.invite_seq, m.pool_consent_at, m.dropoff::text as dropoff,"
            " u.status, u.phone_verified, u.gender from party_members m join members u using (member_id)"
            " where m.party_id in (select party_id from calls where call_id = any(%s)) and m.invite_status = 'ACCEPTED' order by m.participant_id",
            call_ids),
        "zones": await repo.rows(
            conn, "select z.zone_id, z.status, z.location::text as location, d.pickup_point_id, d.revision, d.stop_seconds, d.cutoff_lead_seconds"
            " from zones z join dispatch_pickup_policy d using (zone_id) where d.pickup_point_id = any(%s) order by d.pickup_point_id, z.zone_id",
            point_ids)}


async def offer_first(connect, job_id: str, call_ids: list[str], points: list[dict], *, walks, legs, cost_version, demo: bool = False) -> dict:
    """입력이 모두 확인됐을 때만 pipeline.offer의 결과를 그대로 준다. 아니면 아무것도 저장하지 않고 REJECTED다.

    points는 planning.pickup_places의 points다. 대표가 답하고 걸어올 시간을 두고 open을 준다. 지금 바로 탈 수 있게 주면
    승차 시각이 지금 + 도보라, 동의를 기다리는 사이 걸어서 닿을 수 없게 된다.
    demo가 True일 때만 ESTIMATE 도보를 받는다. 이미 등록한 job_id는 이어 가지 않는다.
    """
    call_ids = sorted(call_ids)  # 기다리는 사이 부른 쪽이 목록을 바꿔도 확인한 두 호출을 그대로 넘긴다
    try:
        ready = await _prepare(connect, job_id, call_ids, deepcopy(points), walks, legs, cost_version, demo is True)
    except _Stop as stop:
        return service.rejected(str(stop))
    return await pipeline.offer(connect, job_id, call_ids, ready.places, ready.costs, ready.seconds)


async def _prepare(connect, job_id, call_ids, points, walks, legs, cost_version, demo, before: dict | None = None) -> _Ready:
    """지도는 연결을 쥐지 않고 기다리고, 다 받은 뒤 다시 읽어 처음 읽은 것과 대조한다. before를 주면 그것이 처음 읽은 것이다."""
    if len(call_ids) != 2 or call_ids[0] == call_ids[1]:
        raise _Stop("CALL_PAIR_REQUIRED")
    point_ids = [p.get("pickup_point_id") for p in points]
    if before is None:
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
    current, eta_version = await _ask("COST_VERSION", cost_version), await _eta_version()

    after = await _read(connect, job_id, call_ids, point_ids)
    if {**before, "now": None} != {**after, "now": None}:
        raise _Stop("INPUT_CHANGED")
    costs, seconds, until = _costs(queries, answers, ids, after["now"], current, eta_version)
    routed = {(leg["from"], leg["to"]) for leg in costs["route_costs"]}
    places = {i: [x for x in found if all((x["pickup_point_id"], stop) in routed for stop in stops)]
              for i, found in _places(after, points, walked).items()}
    if not all(places.values()):
        raise _Stop("NO_ROUTE")
    return _Ready(places, costs, seconds, until)


async def _eta_version() -> str | None:
    """도착 시각이 쓰는 비용 버전. #387부터는 값 대신 지금 값을 읽는 함수일 수 있다. 연결되지 않았거나 읽지 못하면 None."""
    if supply.source is None:
        return None
    version = supply.source[1]
    if callable(version):
        try:
            version = await version()
        except Exception as e:
            log.warning("도착 시각의 비용 버전을 읽지 못함: %s", type(e).__name__)
            return None
    return version if isinstance(version, str) and version.strip() else None


async def _read(connect, job_id: str, call_ids: list[str], point_ids: list[str]) -> dict:
    """한 시점의 스냅샷과, 그것을 다 읽은 뒤의 시각. 잠그지 않는다."""
    async with connect() as conn:
        async with conn.transaction():
            await conn.execute("set transaction isolation level repeatable read read only")
            snap = await _load(conn, job_id, call_ids, point_ids)
        now = await repo.clock(conn)  # 먼저 읽으면 조회하는 사이 끝난 비용을 유효하다고 본다. 시험 시계는 표라서 스냅샷 밖에서 읽어야 지금 값이다
    return {**snap, "now": now}


async def _load(conn: AsyncConnection, job_id: str, call_ids: list[str], point_ids: list[str]) -> dict:
    """계산에 쓰는 입력. 한 시점의 것이 되도록 부르는 쪽이 REPEATABLE READ 트랜잭션을 연다."""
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
    return {"job": job, "calls": calls, "people": people, "zones": zones}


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


def _costs(queries: list[tuple], answers, ids: dict[str, str], now: datetime, current, eta_version: str | None) -> tuple[dict, int, datetime]:
    """(pipeline.offer의 costs, 작업에 줄 초, 비용의 기한). 가장 먼저 끝나는 답의 기한을 따른다."""
    if not _is_answered(answers, lambda a: (a.get("from"), a.get("to")), queries):
        raise _Stop("COST_MISMATCH")
    try:
        costs = planning.build_costs(queries, answers, ids, now)
    except planning.CostsUnavailable as e:
        raise _Stop(f"COST_{e}") from e
    if not (isinstance(current, str) and current.strip()):
        raise _Stop("COST_VERSION_UNKNOWN")
    # 도착 시각의 버전이 다르면 pipeline.offer는 작업을 등록한 뒤에야 버린다
    if eta_version is None:
        raise _Stop("ROUTE_COST_UNKNOWN")
    if not costs["route_cost_version"] == current == eta_version:
        raise _Stop("COST_VERSION_MISMATCH")
    until = min(a["valid_until"] for a in answers)
    left = int((until - now).total_seconds())
    if left < 1:  # 작업 마감은 초 단위라 1초도 남지 않은 비용으로는 시작하지 않는다
        raise _Stop("COST_STALE")
    return costs, min(SECONDS, left), until
