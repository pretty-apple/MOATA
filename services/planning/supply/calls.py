"""실제 호출의 지금 상태를 다음 예측에 넘기고, 운행 전 약속이 막혔을 때의 재동의를 저장한다.

이미 배차된 승객과 확정된 동승을 예측이 다시 세지 않게 하는 자리다. 호출·제안·운행 표는 읽기만 한다.
"""
from collections.abc import Mapping
from datetime import datetime

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import repository as repo
from navigation.graph import distance_meters
from planning.contract import CALL_SOURCES, SLOT_COUNT, SLOT_SECONDS, PlanningError
from planning.spatial.consent import resolve
from planning.supply import controls

NEAR_METERS = 1_000  # 지점에서 이보다 먼 호출은 이 행사장의 수요가 아니다
CALLS = """
    select c.call_id, c.status, c.mode, coalesce(c.scheduled_at, k.ready_at) as ready_at, c.scheduled_at is not null as is_reserved, k.headcount,
           st_y(c.origin::geometry) as lat, st_x(c.origin::geometry) as lng, p.proposal_id, p.version as pool_version, p.status as proposal_status, s.candidate_id,
           h.candidate_id as hold, h.version, h.status as hold_status
      from calls c join call_conditions k using (call_id) left join proposals p on p.proposal_id = c.active_proposal_id
      left join dispatch_context x on x.proposal_id = p.proposal_id left join planning_sites s on s.zone_id = x.zone_id
      left join planning_call_holds h on h.call_id = c.call_id
     where c.status in ('REQUESTED', 'PROVISIONAL', 'CONFIRMED') and exists (select 1 from planning_sites n join zones z using (zone_id)
           where n.event_venue_id = %s and st_dwithin(z.location, c.origin, %s)) order by c.call_id"""
TRIPS = """
    select t.trip_id, s.driver_id, s.vehicle_id, t.shift_id, array(select call_id from trip_parties y where y.trip_id = t.trip_id and y.left_at is null
           order by call_id) as calls from trips t join shifts s using (shift_id) where t.status in ('ASSIGNED', 'IN_PROGRESS') order by t.trip_id"""


# 대체 지점이 달라지면 버전을 올린다. 승객이 본 적 없는 지점에 동의한 것으로 받지 않기 위해서다
ASK = """
    insert into planning_call_holds as h (call_id, candidate_id, alternative_id, version, status, control_version, updated_at)
    values (%s, %s, %s, %s, 'RECONSENT_REQUIRED', %s, %s)
    on conflict (call_id) do update set alternative_id = excluded.alternative_id, status = excluded.status, updated_at = excluded.updated_at,
           control_version = excluded.control_version, version = h.version + (h.status = 'RECONSENT_REQUIRED')::int
     where h.version = excluded.version and h.candidate_id = excluded.candidate_id and h.status <> 'PAUSED'
       and (h.status = 'HELD' or h.alternative_id is distinct from excluded.alternative_id)"""
RESTORE = """
    update planning_call_holds set status = 'HELD', alternative_id = null, version = version + 1, updated_at = %s
     where call_id = any(%s) and candidate_id = %s and status = 'RECONSENT_REQUIRED'"""


async def read_ledger(conn: AsyncConnection, venue_id: str, start: datetime, centers: Mapping[str, tuple]) -> list[dict]:
    """예측 입력의 ledger. 계산 범위 뒤의 예약은 넣지 않고, 이미 준비된 호출은 첫 구간으로 센다. origin은 centers의 순번이다."""
    found = []
    for c in await repo.rows(conn, CALLS, venue_id, NEAR_METERS):
        slot = max(0, int((c["ready_at"] - start).total_seconds() // SLOT_SECONDS))
        origin = _nearest(c, centers)
        if slot >= SLOT_COUNT or origin is None:
            continue
        # 대표가 모두 동의해 기사를 찾는 제안만 확정된 약속으로 본다
        is_agreed = c["proposal_status"] == "DRIVER_PENDING"
        hold = c["hold"] or (c["candidate_id"] if is_agreed else None)
        # 답을 기다리는 동안에는 원래 약속이 살아 있다. 규격의 hold_state는 HELD와 PAUSED뿐이다
        state = "PAUSED" if c["hold_status"] == "PAUSED" else "HELD"
        is_kept = state == "HELD" and hold == c["candidate_id"]
        is_pool = c["mode"] == "EXTERNAL_POOL" and is_agreed and is_kept and hold is not None
        found.append({
            "call": c["call_id"], "origin": origin, "slot": slot, "size": c["headcount"], "hold": hold, "hold_state": state,
            "status": "ASSIGNED" if c["status"] == "CONFIRMED" else "RESERVED" if c["is_reserved"] else "WAITING",
            "pool": c["mode"] == "EXTERNAL_POOL", "version": c["version"] or 1, "pool_id": c["proposal_id"] if is_pool else None,
            "pool_version": c["pool_version"] or 1, "consent": is_pool, "route_ok": is_pool, "zone": hold if is_pool else None})
    return _split_broken_pools(found)


def _split_broken_pools(found: list[dict]) -> list[dict]:
    """한쪽만 남은 묶음은 푼다. 한 팀이 거절하면 나머지 팀도 다시 혼자 기다리는 호출이다."""
    pools: dict[str, list[dict]] = {}
    for c in found:
        if c["pool_id"]:
            pools.setdefault(c["pool_id"], []).append(c)
    for calls in pools.values():
        if len(calls) != 2 or calls[0]["slot"] != calls[1]["slot"]:
            for c in calls:
                c.update(pool_id=None, consent=False, route_ok=False, zone=None)
    return found


def _nearest(call: Mapping, centers: Mapping[str, tuple]) -> int | None:
    far = [distance_meters((call["lat"], call["lng"]), (lat, lng)) for lng, lat in centers.values()]
    return far.index(min(far)) if far and min(far) <= NEAR_METERS else None


async def read_assigned(conn: AsyncConnection) -> list[dict]:
    """운행이 확정된 차와 그 호출. 예측과 추천에서 함께 뺀다."""
    return await repo.rows(conn, TRIPS)


async def save_review(conn: AsyncConnection, doc: Mapping) -> int:
    """약속한 지점이 막힌 실제 호출에 물을 내용을 저장하고, 다시 태울 수 있게 된 약속은 되돌린다. 물은 호출 수를 준다.

    계산하는 동안 승객이 답해 버전이 바뀐 호출은 건드리지 않고 다음 계산에 맡긴다.
    """
    context, asked = doc["context"], 0
    async with conn.transaction():
        await controls.lock_venue(conn, context["venue_id"])
        now = await repo.clock(conn)
        for p in sorted(doc["review"], key=lambda p: p["id"]):
            if p["source"] in CALL_SOURCES and await _is_waiting(conn, p["id"]):
                asked += await repo.change(conn, ASK, p["id"], p["hold"], p["alternative"], p["version"], context["control_version"], now)
        for row in doc["rows"]:
            for site in row["selected"]:
                kept = [p["id"] for p in site["parties"] if p["source"] in CALL_SOURCES and p["hold"] == site["candidate_id"]]
                await conn.execute(RESTORE, (now, kept, site["candidate_id"]))
    return asked


async def _is_waiting(conn: AsyncConnection, call_id: str) -> bool:
    """운행 전 호출인지. 확정된 뒤의 승차장 변경은 dispatch.pickup_reconsent가 맡는다."""
    call = await repo.row(conn, "select status from calls where call_id = %s for share", call_id)
    return call is not None and call["status"] in ("REQUESTED", "PROVISIONAL")


async def answer(conn: AsyncConnection, call_id: str, version: int, decision: str) -> dict:
    """승객의 답을 저장하고 새 약속을 준다. 답하기 직전에 통제와 정차 칸을 다시 본다. 거절·만료는 PAUSED다.

    call_id가 답하는 승객의 호출인지는 부르는 쪽이 먼저 확인한다.
    """
    async with conn.transaction():
        place = await repo.row(conn, "select event_venue_id from planning_call_holds h join planning_places p"
                                     " on p.place_id = split_part(h.candidate_id, '@', 1) where h.call_id = %s", call_id)
        if not place:
            raise PlanningError("NOT_FOUND")
        await controls.lock_venue(conn, place["event_venue_id"])
        if not await _is_waiting(conn, call_id):
            raise PlanningError("CLOSED")
        h = await repo.row(conn, "select h.*, coalesce(c.scheduled_at, k.ready_at) as ready_at from planning_call_holds h join calls c using (call_id)"
                                 " join call_conditions k using (call_id) where call_id = %s for update of h", call_id)
        now = await repo.clock(conn)
        other = h["alternative_id"]
        is_open = other and await _is_open(conn, place["event_venue_id"], other, now, max(now, h["ready_at"]))
        after = resolve({"hold": h["candidate_id"], "version": h["version"], "state": h["status"], "alternative": other}, version, decision,
                        [other] if is_open else [])
        await conn.execute("update planning_call_holds set candidate_id = %s, alternative_id = %s, version = %s, status = %s, updated_at = %s"
                           " where call_id = %s", (after["hold"], after["alternative"], after["version"], after["state"], now, call_id))
    return {"call_id": call_id, **after}


async def _is_open(conn: AsyncConnection, venue_id: str, candidate_id: str, now: datetime, ready_at: datetime) -> bool:
    """승객이 탈 시각까지 그 지점을 쓸 수 있는지. 시험용 지점은 진행 중인 재생에서만 쓴다."""
    place = await repo.row(
        conn, "select p.zone_id, p.area_id from planning_places p join zones z using (zone_id) join dispatch_pickup_policy d using (zone_id)"
        " where p.place_id = split_part(%s, '@', 1) and p.event_venue_id = %s and p.policy_revision = d.revision and z.status = 'OPEN'"
        " and p.valid_from <= %s and (p.valid_to is null or p.valid_to > %s)"
        " and (p.permission = 'APPROVED' or p.permission = 'SIM_ONLY' and exists (select 1 from event_replays r"
        " where r.event_venue_id = p.event_venue_id and r.ended_at is null)) and exists (select 1 from bays b where b.zone_id = p.zone_id and b.status = 'OPEN')",
        candidate_id, venue_id, now, ready_at)
    if not place:
        return False
    blocks = await controls.read_blocks(conn, venue_id, now)
    return not controls.is_stopped({**place, "candidate_id": candidate_id, "slot": utc_z(ready_at)}, blocks, utc_z(now))
