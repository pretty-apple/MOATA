"""실제 호출의 지금 상태를 다음 예측에 넘기고, 운행 전 약속이 막혔을 때의 재동의를 저장한다.

이미 배차된 승객과 확정된 동승을 예측이 다시 세지 않게 하는 자리다. 호출·제안·운행 표는 읽기만 한다.
"""
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from dispatch import repository as repo
from navigation.graph import distance_meters
from planning.contract import CALL_SOURCES, DEFAULTS, SLOT_COUNT, SLOT_SECONDS, WAITING_PER_CAR, PlanningError, parse, slot_starts
from planning.spatial import site_map
from planning.spatial.consent import resolve
from planning.supply import controls, places

NEAR_METERS = 1_000  # 지점에서 이보다 먼 호출은 이 행사장의 수요가 아니다
SLOT = timedelta(seconds=SLOT_SECONDS)
GONE = "-"  # 물을 때 이미 지도에 없던 지점. 같은 이름의 지점이 다시 생겨도 그 약속으로 되돌리지 않는다
# 호출은 한 행사장에만 속한다. 두 곳이 함께 세면 차를 두 번 부른다. 약속하거나 물은 곳, 희망 구역이 있는 곳, 이미 센 곳, 가장 가까운 곳 순서다
CALLS = """
    select c.call_id, c.status, c.mode, c.requested_at, k.ready_at, c.scheduled_at, c.wait_limit_at, k.wait_limit, k.headcount, k.taxi_type, k.walk_limit,
           k.zone_id as only_zone, st_y(c.origin::geometry) as lat, st_x(c.origin::geometry) as lng, p.proposal_id, p.version as pool_version, p.pickup_at,
           coalesce(s.place_id, x.zone_id) as agreed_at, (s.place_id is null or z.location::text is distinct from x.snapshot ->> 'location'
             or d.revision::text is distinct from x.snapshot ->> 'policy_revision') as is_agreed_moved,
           h.candidate_id as hold, h.place_key, h.version, h.status as hold_status
      from calls c join call_conditions k using (call_id)
      left join proposals p on p.proposal_id = c.active_proposal_id and p.status = 'DRIVER_PENDING' and p.expires_at > clock_timestamp()
      left join dispatch_context x on x.proposal_id = p.proposal_id left join zones z on z.zone_id = x.zone_id
      left join dispatch_pickup_policy d on d.zone_id = x.zone_id
      left join planning_places s on s.zone_id = x.zone_id and s.kind = 'SITE' and s.event_venue_id = %(venue)s
      left join planning_places w on w.zone_id = k.zone_id
      left join planning_call_holds h on h.call_id = c.call_id
      left join lateral (
        select n.event_venue_id, st_distance(coalesce(u.curb_line, g.location), c.origin) as meters
          from planning_places n join zones g using (zone_id) left join planning_curbs u using (place_id)
          left join planning_call_venues o on o.call_id = c.call_id and o.event_venue_id = n.event_venue_id
         where st_dwithin(coalesce(u.curb_line, g.location), c.origin, %(near)s) order by o.call_id is null, 2, 1 limit 1) n
        on h.call_id is null and w.place_id is null
     where c.status in ('REQUESTED', 'PROVISIONAL', 'CONFIRMED') and coalesce(h.event_venue_id, w.event_venue_id, n.event_venue_id) = %(venue)s
     order by c.call_id"""
CLAIM = """
    insert into planning_call_venues (call_id, event_venue_id) select unnest(%s::text[]), %s
    on conflict (call_id) do update set event_venue_id = excluded.event_venue_id where planning_call_venues.event_venue_id <> excluded.event_venue_id"""
TRIPS = """
    select t.trip_id, s.driver_id, s.vehicle_id, t.shift_id, array(select call_id from trip_parties y where y.trip_id = t.trip_id and y.left_at is null
           order by call_id) as calls
      from trips t join shifts s using (shift_id) join dispatch_context x on x.proposal_id = t.final_proposal_id join zones z on z.zone_id = x.zone_id
     where t.status in ('ASSIGNED', 'IN_PROGRESS') and z.event_venue_id = %s order by t.trip_id"""
# 이미 있는 약속의 place_key는 승객이 동의한 때의 것이라 바꾸지 않는다. 지점의 내용이 달라졌거나 지난 질문의 구간이 끝났으면 버전을 올린다.
# 승객이 본 적 없는 지점이나 이미 늦은 질문에 대한 답을 새 질문의 동의로 받지 않기 위해서다. 구간만 밀린 것은 같은 질문이다
ASK = """
    insert into planning_call_holds as h (call_id, event_venue_id, candidate_id, place_key, slot_at, alternative_id, alternative_key, version, status,
           control_version, updated_at)
    values (%(call)s, %(venue)s, %(hold)s, coalesce((select place_key from planning_call_holds where call_id = %(call)s), %(hold_key)s),
           %(slot)s, %(other)s, %(key)s, %(version)s, 'RECONSENT_REQUIRED', %(control)s, %(now)s)
    on conflict (call_id) do update set slot_at = excluded.slot_at, alternative_id = excluded.alternative_id, alternative_key = excluded.alternative_key,
           status = excluded.status, updated_at = excluded.updated_at, control_version = excluded.control_version,
           version = h.version + (h.status = 'RECONSENT_REQUIRED' and h.alternative_key is distinct from excluded.alternative_key
             or h.status = 'RECONSENT_REQUIRED' and h.slot_at + interval '5 minutes' <= excluded.updated_at)::int
     where h.version = excluded.version and h.candidate_id = excluded.candidate_id and h.status <> 'PAUSED'
    returning version"""
RESTORE = """
    update planning_call_holds set status = 'HELD', alternative_id = null, alternative_key = null, slot_at = %s, version = version + 1, updated_at = %s
     where call_id = %s and candidate_id = %s and version = %s and status = 'RECONSENT_REQUIRED' returning version"""
# 기다리는 호출은 계획할 때마다 탈 구간이 밀린다. 재동의에서 남은 자리를 셀 때 그 구간의 약속으로 세야 한다
SYNC = """
    update planning_call_holds h set slot_at = v.slot_at from (select unnest(%s::text[]) as call_id, unnest(%s::timestamptz[]) as slot_at) v
     where h.call_id = v.call_id and h.status = 'HELD' and h.slot_at <> v.slot_at"""
# 그 구간에 (그 지점, 같은 진입로)를 이미 약속한 차량 수. 함께 타기로 한 지점이 그대로인 두 팀만 한 대다. 정차 칸을 잡은 제안은 빈 칸에서 이미 뺐다
PROMISED = """
    select count(distinct car) filter (where candidate_id = %(spot)s and not has_bay), count(distinct car) from (
      select case when x.zone_id = p.zone_id then x.proposal_id else c.call_id end as car, h.candidate_id, exists (
               select 1 from reservations r join bays b using (bay_id)
                where r.proposal_id = c.active_proposal_id and r.status <> 'RELEASED' and b.zone_id = %(zone)s) as has_bay
        from planning_call_holds h join calls c using (call_id) join planning_places p on p.place_id = split_part(h.candidate_id, '@', 1)
        left join dispatch_context x on x.proposal_id = c.active_proposal_id
       where h.event_venue_id = %(venue)s and p.lane = %(lane)s and h.slot_at = %(slot)s and h.status = 'HELD'
         and c.status in ('REQUESTED', 'PROVISIONAL') and c.call_id <> %(call)s) m"""
SIGNAL = f"select md5(string_agg(concat_ws(' ', call_id, status, proposal_id, hold_status, version), ',' order by call_id)) as calls from ({CALLS}) c"


async def read_ledger(conn: AsyncConnection, venue_id: str, start: datetime, centers: Mapping[str, tuple], found: Mapping) -> list[dict]:
    """예측 입력의 ledger. found는 site_map.read_places의 지도, origin은 centers의 순번이다.

    승차 시각을 이미 약속한 호출(예약, 대표가 모두 동의해 기사를 찾는 제안)은 그 시각의 구간에만 센다. 지난 구간을 다음으로 미루지 않는다.
    나머지는 준비된 때부터 기다리는 마감까지 태울 수 있다.
    """
    made = []
    for c in await _read_calls(conn, venue_id):
        fixed_at, deadline = c["pickup_at"] or c["scheduled_at"], repo.deadline_of(c)
        slot = ((fixed_at or max(c["ready_at"], start)) - start) // SLOT
        last = SLOT_COUNT - 1 if deadline is None else -((start - deadline) // SLOT) - 1  # 마감보다 먼저 시작하는 마지막 구간
        if fixed_at:
            last = slot if deadline is None or deadline >= fixed_at else min(slot, last)
        if not 0 <= slot <= min(last, SLOT_COUNT - 1):
            continue
        hold = c["hold"] or c["agreed_at"]
        if c["hold"]:
            place = site_map.find(found, c["hold"])
            is_moved = place is None or site_map.place_key(place) != c["place_key"]
        else:
            is_moved = bool(hold) and c["is_agreed_moved"]
        # 답을 기다리는 동안에는 원래 약속이 살아 있다. 규격의 hold_state는 HELD와 PAUSED뿐이다
        state = "PAUSED" if c["hold_status"] == "PAUSED" else "HELD"
        is_pool = c["mode"] == "EXTERNAL_POOL" and c["proposal_id"] is not None and state == "HELD" and hold is not None and hold == c["agreed_at"]
        made.append({
            "call": c["call_id"], "origin": _nearest(c, centers), "slot": slot, "size": c["headcount"], "hold": hold, "hold_state": state,
            "status": "ASSIGNED" if c["status"] == "CONFIRMED" else "RESERVED" if c["scheduled_at"] else "WAITING",
            "pool": c["mode"] == "EXTERNAL_POOL", "version": c["version"] or 1, "pool_id": c["proposal_id"] if is_pool else None,
            "pool_version": c["pool_version"] or 1, "consent": is_pool, "route_ok": is_pool, "zone": hold if is_pool else None,
            "taxi_type": c["taxi_type"], "walk_limit_s": None if c["walk_limit"] is None else c["walk_limit"] * 60, "only_zone": c["only_zone"],
            "last_slot": min(last, SLOT_COUNT - 1), "is_hold_moved": is_moved, "is_overdue": fixed_at is None and c["ready_at"] < start,
            "point": [c["lng"], c["lat"]], "proposal_id": c["proposal_id"]})
    return _split_broken_pools(made)


async def _read_calls(conn: AsyncConnection, venue_id: str) -> list[dict]:
    cur = await conn.execute(CALLS, {"venue": venue_id, "near": NEAR_METERS})
    names = [c.name for c in cur.description]
    found = [dict(zip(names, row, strict=True)) for row in await cur.fetchall()]
    return [{**c, "limits": {"wait_limit": c["wait_limit"]}} for c in found]


async def read_signal(conn: AsyncConnection, venue_id: str) -> str | None:
    """이 행사장의 호출과 약속이 달라졌는지 비교할 값."""
    return (await (await conn.execute(SIGNAL, {"venue": venue_id, "near": NEAR_METERS})).fetchone())[0]


def _split_broken_pools(found: list[dict]) -> list[dict]:
    """한쪽만 남은 묶음은 푼다. 한 팀이 거절하면 나머지 팀도 다시 혼자 기다리는 호출이다."""
    pools: dict[str, list[dict]] = {}
    for c in found:
        if c["pool_id"]:
            pools.setdefault(c["pool_id"], []).append(c)
    for calls in pools.values():
        if len(calls) != 2 or calls[0]["is_hold_moved"] != calls[1]["is_hold_moved"]:
            for c in calls:
                c.update(pool_id=None, consent=False, route_ok=False, zone=None)
    return found


def _nearest(call: Mapping, centers: Mapping[str, tuple]) -> int:
    """예측 문서에서 이 호출을 적을 격자. 걷는 시간은 격자가 아니라 부른 곳에서 잰다."""
    far = [distance_meters((call["lat"], call["lng"]), (lat, lng)) for lng, lat in centers.values()]
    return far.index(min(far))


def as_party(c: Mapping) -> dict | None:
    """ledger의 호출을 일행으로 바꾼다. 이미 배차됐거나 제안을 거절한 호출은 세지 않는다."""
    if c["status"] == "ASSIGNED" or c["hold_state"] != "HELD":
        return None
    return {"id": c["call"], "source": c["status"], **{k: v for k, v in c.items() if k not in ("call", "status", "origin", "point", "proposal_id")}}


def hide(ledger: Sequence[Mapping]) -> list[dict]:
    """예측에 넘길 원장. 승객이 부른 정확한 위치와 제안은 수요를 세는 데 필요하지 않다."""
    return [{k: v for k, v in c.items() if k not in ("point", "proposal_id")} for c in ledger]


def put_back(doc: dict, ledger: Sequence[Mapping]) -> dict:
    """예측이 돌려준 실제 호출을 원장의 값으로 바꾼다. 예측은 호출을 더하거나 빼거나 약속을 고칠 수 없다."""
    origins = doc["context"]["origins"]
    wanted = {c["call"]: (c["slot"], origins[c["origin"]], party) for c in ledger if (party := as_party(c))}
    rows, seen = [], []
    for row in doc["rows"]:
        calls = [p["id"] for p in row["parties"] if p.get("source") != "ESTIMATE"]
        if any(wanted.get(i, ())[:2] != (row["slot"], row["origin"]) for i in calls):
            raise PlanningError("FORECAST_CALLS")
        seen += calls
        rows.append({**row, "parties": [p if p.get("source") == "ESTIMATE" else wanted[p["id"]][2] for p in row["parties"]]})
    if sorted(seen) != sorted(wanted):
        raise PlanningError("FORECAST_CALLS")
    return {**doc, "rows": rows}


async def read_assigned(conn: AsyncConnection, venue_id: str) -> list[dict]:
    """이 행사장에서 운행이 확정된 차와 그 호출. 예측과 추천에서 함께 뺀다."""
    return await repo.rows(conn, TRIPS, venue_id)


def proposals_of(ledger: Sequence[Mapping]) -> list[str]:
    """약속한 지점에서 기사를 찾는 제안. 이 제안이 잡은 정차 칸은 그 일행이 탈 자리라 빈 칸으로 센다."""
    return sorted({c["proposal_id"] for c in ledger if c["proposal_id"] and c["status"] != "ASSIGNED"})


async def read_asked(conn: AsyncConnection, venue_id: str) -> dict[str, str]:
    """{호출: 이미 물은 대체 지점}"""
    return {r["call_id"]: r["alternative_id"] for r in await repo.rows(
        conn, "select call_id, alternative_id from planning_call_holds where event_venue_id = %s and alternative_id is not null", venue_id)}


def ids_in(doc: Mapping) -> list[str]:
    """문서에 있는 실제 호출과 일행의 ID."""
    placed = [p["id"] for row in doc["rows"] for s in row["selected"] for p in s["parties"]]
    return sorted({*placed, *(p["id"] for p in doc["review"]), *(i for row in doc["rows"] for i in row["unplaced"])})


async def lock(conn: AsyncConnection, call_ids: Sequence[str]) -> None:
    """저장할 때까지 호출의 상태를 붙든다. 배차가 바꾸는 중이면 기다린다."""
    await conn.execute("select 1 from calls where call_id = any(%s) order by call_id for share", (list(call_ids),))


def find_gone(before: Sequence[Mapping], now: Sequence[Mapping]) -> set[str]:
    """계산하는 동안 달라진 호출. 배차, 취소, 승객의 답, 동승 만료, 행사장이나 구간의 변경이 모두 여기에 걸린다.

    함께 타기로 한 상대가 달라지면 나머지 팀도 다시 계산해야 한다. 계획 전체를 버리지는 않는다. 행사 직후에는 호출이 몇 초마다
    배차되므로 버리기 시작하면 아무 계획도 저장하지 못한다.
    """
    latest = {c["call"]: c for c in now}
    gone = {c["call"] for c in before if latest.get(c["call"]) != c}
    pools = {c["pool_id"] for c in before if c["call"] in gone and c["pool_id"]}
    return gone | {c["call"] for c in before if c["pool_id"] in pools}


async def save_review(conn: AsyncConnection, doc: dict, found: Mapping, now: datetime) -> int:
    """약속한 지점이 막힌 실제 호출에 물을 내용을 저장하고, 다시 태울 수 있게 된 약속은 되돌린다. 물은 호출 수를 준다.

    계획을 저장하는 트랜잭션에서 부른다. 따로 저장하면 옛 계획이 새 계획의 질문을 지울 수 있다. 문서의 버전은 저장한 값으로 고친다.
    """
    context, asked = doc["context"], 0
    starts = [parse(s) for s in slot_starts(context)]
    for p in sorted((p for p in doc["review"] if p["source"] in CALL_SOURCES), key=lambda p: p["id"]):
        place = None if p.get("is_hold_moved") else site_map.find(found, p["hold"])
        cur = await conn.execute(ASK, {"call": p["id"], "venue": context["venue_id"], "hold": p["hold"], "hold_key": site_map.place_key(place) if place else GONE,
                                       "slot": starts[p["slot"]], "other": p["alternative"], "key": p["alternative_key"], "version": p["version"],
                                       "control": context["control_version"], "now": now})
        if saved := await cur.fetchone():
            p["version"], asked = saved[0], asked + 1
    await conn.execute(CLAIM, ([i for i, _ in _placed(doc)], context["venue_id"]))
    for row, start in zip(doc["rows"], starts, strict=True):
        for site in row["selected"]:
            for p in site["parties"]:
                if p["source"] in CALL_SOURCES and p["hold"] == site["candidate_id"]:
                    cur = await conn.execute(RESTORE, (start, now, p["id"], site["candidate_id"], p["version"]))
                    if saved := await cur.fetchone():
                        p["version"] = saved[0]
    await conn.execute(SYNC, ([i for i, _ in _placed(doc)], [starts[slot] for _, slot in _placed(doc)]))
    return asked


def _placed(doc: Mapping) -> list[tuple[str, int]]:
    """(실제 호출, 탈 구간)"""
    return [(p["id"], n) for n, row in enumerate(doc["rows"]) for s in row["selected"] for p in s["parties"] if p["source"] in CALL_SOURCES]


# 이 질문을 만든 뒤 예약이나 제안이 바뀌었을 수 있어 지금의 승차 시각을 함께 읽는다
NOW = """
    select c.status, c.mode, c.requested_at, c.scheduled_at, c.wait_limit_at, k.wait_limit, c.active_proposal_id, p.pickup_at
      from calls c left join call_conditions k using (call_id) left join proposals p on p.proposal_id = c.active_proposal_id
       and p.status = 'DRIVER_PENDING' and p.expires_at > clock_timestamp() where c.call_id = %s"""
MOVE = """
    update planning_call_holds set candidate_id = %(hold)s, place_key = alternative_key, alternative_id = null, alternative_key = null, version = %(version)s,
           status = %(state)s, updated_at = %(now)s where call_id = %(call)s and clock_timestamp() < %(until)s"""
PAUSE = """
    update planning_call_holds set alternative_id = null, alternative_key = null, version = %(version)s, status = %(state)s, updated_at = %(now)s
     where call_id = %(call)s"""


async def answer(conn: AsyncConnection, call_id: str, version: int, decision: str) -> dict:
    """승객의 답을 저장하고 새 약속을 준다. 답하기 직전에 통제와 남은 자리를 다시 본다. 거절·만료는 PAUSED다.

    call_id가 답하는 승객의 호출인지는 부르는 쪽이 먼저 확인한다.
    """
    async with conn.transaction():
        seen = await repo.row(conn, "select h.event_venue_id, p.zone_id from planning_call_holds h"
                                    " left join planning_places p on p.place_id = split_part(h.alternative_id, '@', 1) where h.call_id = %s", call_id)
    if not seen:
        raise PlanningError("NOT_FOUND")
    async with controls.locked(conn):
        await controls.lock_map(conn)
        await lock(conn, [call_id])
        await controls.lock_zones(conn, [seen["zone_id"]] if seen["zone_id"] else [])
        await controls.lock_venue(conn, seen["event_venue_id"])
        call = await repo.row(conn, NOW, call_id)
        h = await repo.row(conn, "select * from planning_call_holds where call_id = %s for update", call_id)
        if call["status"] not in ("REQUESTED", "PROVISIONAL"):
            raise PlanningError("CALL_ENDED")
        other, fixed_at = h["alternative_id"], call["pickup_at"] or call["scheduled_at"]
        is_open = (bool(other) and decision == "ACCEPT" and (fixed_at is None or h["slot_at"] <= fixed_at < h["slot_at"] + SLOT)
                   and await _has_room(conn, h, call["active_proposal_id"], seen["zone_id"]))
        after = resolve({"hold": h["candidate_id"], "version": h["version"], "state": h["status"], "alternative": other}, version, decision,
                        [other] if is_open else [])
        until = min(filter(None, (h["slot_at"] + SLOT, repo.deadline_of({**call, "limits": {"wait_limit": call["wait_limit"]}}))))
        # 확인하거나 저장을 기다리는 동안 구간이나 호출의 마감이 끝났으면 옮기지 않는다
        saved = await conn.execute(MOVE if is_open else PAUSE, {"call": call_id, "until": until, "now": await repo.clock(conn), **after})
        if not saved.rowcount:
            raise PlanningError("CLOSED")
    return {"call_id": call_id, **after}


async def _has_room(conn: AsyncConnection, hold: Mapping, own_proposal: str | None, zone_id: str | None) -> bool:
    """승객이 본 대체 지점이 그 자리에 그대로 있고, 승차 구간이 끝날 때까지 쓸 수 있고, 아직 자리가 남았는지. zone_id는 잠근 구역이다."""
    venue_id, candidate_id, slot = hold["event_venue_id"], hold["alternative_id"], hold["slot_at"]
    found, now = await site_map.read_places(conn, venue_id), await repo.clock(conn)
    place = site_map.find(found, candidate_id)
    if not places.is_ready(place, hold["alternative_key"], slot, slot + SLOT) or place["zone_id"] != zone_id:
        return False
    if controls.is_stopped(controls.windows(await controls.read_blocks(conn, venue_id, now), zone_id), slot + SLOT, now):
        return False
    free = (await site_map.count_free(conn, [zone_id], slot, [own_proposal] if own_proposal else [])).get(zone_id, 0)
    turns = SLOT_SECONDS // max(DEFAULTS["turn_sec"], place["stop_seconds"])
    promised, in_lane = await (await conn.execute(PROMISED, {
        "venue": venue_id, "spot": candidate_id, "slot": slot, "call": hold["call_id"], "zone": zone_id, "lane": place["lane"]})).fetchone()
    return promised < min(min(DEFAULTS["bays"], free) * turns, place["waiting_people"] // WAITING_PER_CAR) and in_lane < found["lanes"][place["lane"]]
