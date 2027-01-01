"""실제 호출의 지금 상태를 다음 예측에 넘기고, 운행 전 약속이 막혔을 때의 재동의를 저장한다.

이미 배차된 승객과 확정된 동승을 예측이 다시 세지 않게 하는 자리다. 호출·제안·운행 표는 읽기만 한다.
"""
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import repository as repo
from navigation.graph import distance_meters
from planning.contract import CALL_SOURCES, DEFAULTS, SLOT_COUNT, SLOT_SECONDS, WAITING_PER_CAR, PlanningError, parse, slot_starts
from planning.spatial import site_map
from planning.spatial.consent import resolve
from planning.supply import controls, places

NEAR_METERS = 1_000  # 지점에서 이보다 먼 호출은 이 행사장의 수요가 아니다
# 행사장이 가까이 있어도 호출은 가장 가까운 지점의 행사장 하나에만 속한다. 두 곳이 함께 세면 차를 두 번 부른다
CALLS = """
    select c.call_id, c.status, c.mode, coalesce(c.scheduled_at, k.ready_at) as ready_at, c.scheduled_at is not null as is_reserved, k.headcount,
           st_y(c.origin::geometry) as lat, st_x(c.origin::geometry) as lng, p.proposal_id, p.version as pool_version,
           p.status = 'DRIVER_PENDING' and p.expires_at > clock_timestamp() as is_agreed, s.place_id as site_id,
           h.candidate_id as hold, h.version, h.status as hold_status
      from calls c join call_conditions k using (call_id) left join proposals p on p.proposal_id = c.active_proposal_id
      left join dispatch_context x on x.proposal_id = p.proposal_id
      left join planning_places s on s.zone_id = x.zone_id and s.kind = 'SITE' and s.event_venue_id = %(venue)s
      left join planning_call_holds h on h.call_id = c.call_id and h.event_venue_id = %(venue)s
      cross join lateral (
        select n.event_venue_id, st_distance(coalesce(u.curb_line, z.location), c.origin) as meters
          from planning_places n join zones z using (zone_id) left join planning_curbs u using (place_id)
         where st_dwithin(coalesce(u.curb_line, z.location), c.origin, %(near)s) order by 2, 1 limit 1) n
     where c.status in ('REQUESTED', 'PROVISIONAL', 'CONFIRMED') and n.event_venue_id = %(venue)s order by c.call_id"""
TRIPS = """
    select t.trip_id, s.driver_id, s.vehicle_id, t.shift_id, array(select call_id from trip_parties y where y.trip_id = t.trip_id and y.left_at is null
           order by call_id) as calls
      from trips t join shifts s using (shift_id) join dispatch_context x on x.proposal_id = t.final_proposal_id join zones z on z.zone_id = x.zone_id
     where t.status in ('ASSIGNED', 'IN_PROGRESS') and z.event_venue_id = %s order by t.trip_id"""
# 배차를 기다리는 호출인지와, 대표가 모두 동의해 기사를 찾는 제안
STATES = """
    select c.call_id, c.status in ('REQUESTED', 'PROVISIONAL') as is_waiting,
           (select p.proposal_id from proposals p where p.proposal_id = c.active_proposal_id and p.status = 'DRIVER_PENDING'
              and p.expires_at > clock_timestamp()) as agreed_id, c.active_proposal_id
      from calls c where c.call_id = any(%s) order by c.call_id for share of c"""
# 대체 지점이 달라지면 버전을 올린다. 승객이 본 적 없는 지점에 동의한 것으로 받지 않기 위해서다. 승차 구간만 밀린 것은 같은 질문이다
ASK = """
    insert into planning_call_holds as h (call_id, event_venue_id, candidate_id, slot_at, alternative_id, alternative_key, version, status, control_version,
           updated_at)
    values (%(call)s, %(venue)s, %(hold)s, %(slot)s, %(other)s, %(key)s, %(version)s, 'RECONSENT_REQUIRED', %(control)s, %(now)s)
    on conflict (call_id) do update set event_venue_id = excluded.event_venue_id, slot_at = excluded.slot_at, alternative_id = excluded.alternative_id,
           alternative_key = excluded.alternative_key, status = excluded.status, updated_at = excluded.updated_at, control_version = excluded.control_version,
           version = h.version + (h.status = 'RECONSENT_REQUIRED' and h.alternative_key is distinct from excluded.alternative_key)::int
     where h.version = excluded.version and h.candidate_id = excluded.candidate_id and h.status <> 'PAUSED'
    returning version"""
RESTORE = """
    update planning_call_holds set status = 'HELD', alternative_id = null, alternative_key = null, slot_at = %s, version = version + 1, updated_at = %s
     where call_id = %s and candidate_id = %s and version = %s and status = 'RECONSENT_REQUIRED' returning version"""
# 그 구간에 (그 지점, 같은 진입로)를 이미 약속한 차량 수. 함께 타는 두 팀은 한 대다. 정차 칸을 잡은 제안은 빈 칸에서 이미 뺐다
PROMISED = """
    select count(distinct car) filter (where candidate_id = %(spot)s and not has_bay), count(distinct car) from (
      select coalesce(c.active_proposal_id, c.call_id) as car, h.candidate_id, exists (
               select 1 from reservations r join bays b using (bay_id)
                where r.proposal_id = c.active_proposal_id and r.status <> 'RELEASED' and b.zone_id = %(zone)s) as has_bay
        from planning_call_holds h join calls c using (call_id) join planning_places p on p.place_id = split_part(h.candidate_id, '@', 1)
       where h.event_venue_id = %(venue)s and p.lane = %(lane)s and h.slot_at = %(slot)s and h.status = 'HELD'
         and c.status in ('REQUESTED', 'PROVISIONAL') and c.call_id <> %(call)s
         and (%(own)s::text is null or c.active_proposal_id is distinct from %(own)s)) m"""


async def read_ledger(conn: AsyncConnection, venue_id: str, start: datetime, centers: Mapping[str, tuple]) -> list[dict]:
    """예측 입력의 ledger. 계산 범위 뒤의 예약은 넣지 않고, 이미 준비된 호출은 첫 구간으로 센다. origin은 centers의 순번이다."""
    found = []
    for c in await _read_calls(conn, venue_id):
        slot = max(0, int((c["ready_at"] - start).total_seconds() // SLOT_SECONDS))
        origin = _nearest(c, centers)
        if slot >= SLOT_COUNT or origin is None:
            continue
        # 대표가 모두 동의해 기사를 찾는 제안만 확정된 약속으로 본다
        hold = c["hold"] or (c["site_id"] if c["is_agreed"] else None)
        # 답을 기다리는 동안에는 원래 약속이 살아 있다. 규격의 hold_state는 HELD와 PAUSED뿐이다
        state = "PAUSED" if c["hold_status"] == "PAUSED" else "HELD"
        is_pool = c["mode"] == "EXTERNAL_POOL" and c["is_agreed"] and state == "HELD" and hold is not None and hold == c["site_id"]
        found.append({
            "call": c["call_id"], "origin": origin, "slot": slot, "size": c["headcount"], "hold": hold, "hold_state": state,
            "status": "ASSIGNED" if c["status"] == "CONFIRMED" else "RESERVED" if c["is_reserved"] else "WAITING",
            "pool": c["mode"] == "EXTERNAL_POOL", "version": c["version"] or 1, "pool_id": c["proposal_id"] if is_pool else None,
            "pool_version": c["pool_version"] or 1, "consent": is_pool, "route_ok": is_pool, "zone": hold if is_pool else None})
    return _split_broken_pools(found)


async def _read_calls(conn: AsyncConnection, venue_id: str) -> list[dict]:
    cur = await conn.execute(CALLS, {"venue": venue_id, "near": NEAR_METERS})
    names = [c.name for c in cur.description]
    return [dict(zip(names, row, strict=True)) for row in await cur.fetchall()]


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


async def read_assigned(conn: AsyncConnection, venue_id: str) -> list[dict]:
    """이 행사장에서 운행이 확정된 차와 그 호출. 예측과 추천에서 함께 뺀다."""
    return await repo.rows(conn, TRIPS, venue_id)


async def read_proposals(conn: AsyncConnection, call_ids: Sequence[str]) -> list[str]:
    """아직 기다리는 호출이 쥔 제안. 이 제안이 잡은 정차 칸은 그 일행이 탈 자리다."""
    return [r["active_proposal_id"] for r in await repo.rows(
        conn, "select distinct active_proposal_id from calls where call_id = any(%s) and status in ('REQUESTED', 'PROVISIONAL')"
        " and active_proposal_id is not null order by 1", list(call_ids))]


async def read_asked(conn: AsyncConnection, venue_id: str) -> dict[str, str]:
    """{호출: 이미 물은 대체 지점}"""
    return {r["call_id"]: r["alternative_id"] for r in await repo.rows(
        conn, "select call_id, alternative_id from planning_call_holds where event_venue_id = %s and alternative_id is not null", venue_id)}


async def drop_ended(conn: AsyncConnection, doc: dict) -> dict:
    """계산하는 동안 배차·취소된 호출을 목표와 질문에서 뺀 문서. 호출을 잠가 저장할 때까지 상태를 붙든다.

    계획 전체를 버리지 않는다. 행사 직후에는 호출이 몇 초마다 배차되므로 버리기 시작하면 아무 계획도 저장하지 못한다.
    """
    wanted = {p["id"] for p in _calls_in(doc)}
    states = {r["call_id"]: r for r in await repo.rows(conn, STATES, sorted(wanted))}

    def is_waiting(p: Mapping) -> bool:
        return p["source"] not in CALL_SOURCES or p["id"] in states and states[p["id"]]["is_waiting"]

    def view(site: dict) -> dict:
        parties = [dict(p) for p in site["parties"] if is_waiting(p)]
        pools: dict[str, list[dict]] = {}
        for p in parties:
            if p.get("pool_id"):
                pools.setdefault(p["pool_id"], []).append(p)
        for pool_id, pair in pools.items():
            if len(pair) != 2 or any(states[p["id"]]["agreed_id"] != pool_id for p in pair):
                for p in pair:
                    p["pool_id"] = None
        confirmed = sum(bool(p.get("pool_id")) for p in parties) // 2
        savings = min(site["pair_savings"] - site["confirmed_pairs"] + confirmed, len(parties) // 2)
        target = len(parties) - savings  # 묶음이 방금 풀렸으면 한도를 한 대 넘을 수 있다. 이미 약속한 일행이라 빼지 않는다
        return {**site, "parties": parties, "teams": len(parties), "confirmed_pairs": confirmed, "pair_savings": savings,
                "target_cars": target, "solo_cars": len(parties), "capacity": max(site["capacity"], target)}

    rows = [{**row, "selected": [s for s in map(view, row["selected"]) if s["parties"]]} for row in doc["rows"]]
    return {**doc, "rows": rows, "review": [p for p in doc["review"] if is_waiting(p)]}


def _calls_in(doc: Mapping) -> list[dict]:
    placed = [p for row in doc["rows"] for s in row["selected"] for p in s["parties"]]
    return [p for p in placed + doc["review"] if p["source"] in CALL_SOURCES]


async def save_review(conn: AsyncConnection, doc: dict, now: datetime) -> int:
    """약속한 지점이 막힌 실제 호출에 물을 내용을 저장하고, 다시 태울 수 있게 된 약속은 되돌린다. 물은 호출 수를 준다.

    계획을 저장하는 트랜잭션에서 drop_ended 뒤에 부른다. 따로 저장하면 옛 계획이 새 계획의 질문을 지울 수 있다.
    계산하는 동안 승객이 답해 버전이 바뀐 호출은 건드리지 않고 다음 계산에 맡긴다. 문서의 버전은 저장한 값으로 고친다.
    """
    context, asked = doc["context"], 0
    starts = [parse(s) for s in slot_starts(context)]
    for p in sorted((p for p in doc["review"] if p["source"] in CALL_SOURCES), key=lambda p: p["id"]):
        cur = await conn.execute(ASK, {"call": p["id"], "venue": context["venue_id"], "hold": p["hold"], "slot": starts[p.get("slot", 0)],
                                       "other": p["alternative"], "key": p["alternative_key"], "version": p["version"],
                                       "control": context["control_version"], "now": now})
        if saved := await cur.fetchone():
            p["version"], asked = saved[0], asked + 1
    for row, start in zip(doc["rows"], starts, strict=True):
        for site in row["selected"]:
            for p in site["parties"]:
                if p["source"] in CALL_SOURCES and p["hold"] == site["candidate_id"]:
                    cur = await conn.execute(RESTORE, (start, now, p["id"], site["candidate_id"], p["version"]))
                    if saved := await cur.fetchone():
                        p["version"] = saved[0]
    return asked


async def answer(conn: AsyncConnection, call_id: str, version: int, decision: str) -> dict:
    """승객의 답을 저장하고 새 약속을 준다. 답하기 직전에 통제와 남은 자리를 다시 본다. 거절·만료는 PAUSED다.

    call_id가 답하는 승객의 호출인지는 부르는 쪽이 먼저 확인한다.
    """
    async with conn.transaction():
        found = await repo.row(conn, "select event_venue_id from planning_call_holds where call_id = %s", call_id)
    if not found:
        raise PlanningError("NOT_FOUND")
    async with controls.locked(conn, found["event_venue_id"]):
        (state,) = await repo.rows(conn, STATES, [call_id])
        if not state["is_waiting"]:
            raise PlanningError("CALL_ENDED")
        h = await repo.row(conn, "select * from planning_call_holds where call_id = %s for update", call_id)
        other = h["alternative_id"]
        is_open = bool(other) and decision == "ACCEPT" and await _has_room(conn, h, state["active_proposal_id"])
        now = await repo.clock(conn)
        after = resolve({"hold": h["candidate_id"], "version": h["version"], "state": h["status"], "alternative": other}, version, decision,
                        [other] if is_open else [])
        await conn.execute("update planning_call_holds set candidate_id = %s, alternative_id = %s, alternative_key = null, version = %s, status = %s,"
                           " updated_at = %s where call_id = %s", (after["hold"], after["alternative"], after["version"], after["state"], now, call_id))
    return {"call_id": call_id, **after}


async def _has_room(conn: AsyncConnection, hold: Mapping, own_proposal: str | None) -> bool:
    """승객이 본 대체 지점이 그 자리에 그대로 있고, 승차 구간이 끝날 때까지 쓸 수 있고, 아직 자리가 남았는지."""
    venue_id, candidate_id, slot = hold["event_venue_id"], hold["alternative_id"], hold["slot_at"]
    place = (await places.read_ready(conn, venue_id, slot)).get(places.place_of(candidate_id))
    if not place:
        return False
    await controls.lock_zones(conn, [place["zone_id"]])
    now = await repo.clock(conn)
    if (slot + timedelta(seconds=SLOT_SECONDS) <= now
            or controls.is_stopped(place["zone_id"], utc_z(slot), await controls.read_blocks(conn, venue_id, now), utc_z(now))
            or controls.is_off_curb(candidate_id, await controls.read_curbs(conn, venue_id))
            or not await places.is_ready(conn, venue_id, candidate_id, slot, place["policy_revision"])
            or await site_map.read_place_key(conn, venue_id, candidate_id) != hold["alternative_key"]):
        return False
    own = [own_proposal] if own_proposal else []
    free = (await site_map.count_free(conn, [place["zone_id"]], slot, own)).get(place["zone_id"], 0)
    turns = SLOT_SECONDS // max(DEFAULTS["turn_sec"], place["stop_seconds"])
    promised, in_lane = await (await conn.execute(PROMISED, {
        "venue": venue_id, "spot": candidate_id, "slot": slot, "call": hold["call_id"], "own": own_proposal, "zone": place["zone_id"],
        "lane": place["lane"]})).fetchone()
    return promised < min(min(DEFAULTS["bays"], free) * turns, place["waiting_people"] // WAITING_PER_CAR) and in_lane < place["max_cars"]
