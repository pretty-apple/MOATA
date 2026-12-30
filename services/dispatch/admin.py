"""운영자의 배차 조회(O04)에 쓸 내부 함수. 상태·순번·이벤트를 바꾸지 않고 조회 감사만 남긴다.

부르는 쪽이 운영자 인증과 TRIP_READ 권한을 먼저 확인한다. PIN·좌표·주소·결제 정보는 읽지 않는다.
"""
from psycopg import AsyncConnection

from core.audit import audit
from core.http import utc_z
from core.pages import read_page
from dispatch import repository as repo

MAX_SIZE = 100

# 배차 이력: 제안의 사건과 그 제안의 기사 요청·종료. 동승 제안의 다른 호출 사건은 섞지 않는다.
# CALL_RELEASED는 재등록이 해제 직후 세대를 남긴 내부 기록이라 reason까지 운영자에게 보이지 않는다
HISTORY = """from (
    select dispatch_event_id as item_id, proposal_id, version, null::int as attempt_no, kind, actor, reason, created_at as occurred_at, notified_at
      from dispatch_events where call_id = %s and kind <> 'CALL_RELEASED'
    union all
    select q.proposal_id || '#' || q.attempt_no || e.suffix, q.proposal_id,
           (select version from proposals where proposal_id = q.proposal_id), q.attempt_no, e.kind, null, e.reason, e.at, null
      from offer_parties o join driver_requests q using (proposal_id)
      cross join lateral (values ('A', 'DRIVER_REQUESTED', null, q.requested_at),
                                 ('B', 'DRIVER_REQUEST_CLOSED', coalesce(q.close_reason, q.decision), coalesce(q.closed_at, q.replied_at))
                         ) as e(suffix, kind, reason, at)
     where o.call_id = %s and e.at is not null) h
    -- 제안마다 한 줄. 승차장 이름은 그때 보낸 이벤트에 남은 것만 쓴다. 지금 이름은 그 뒤 바뀌었을 수 있다
    left join (
    select o.proposal_id as shown_proposal_id, p.pickup_at as proposal_pickup_at,
           (select e.payload->'pickup'->>'name' from outbox e
             where e.event_type in ('dispatch.requested', 'dispatch.assigned') and e.payload->>'proposal_id' = o.proposal_id
               and (e.entity_kind = 'CALL' and e.entity_key = o.call_id or e.entity_kind = 'SHIFT'
                    and e.entity_key in (select q.shift_id from driver_requests q where q.proposal_id = o.proposal_id))
             order by e.outbox_id limit 1) as pickup_name
      from offer_parties o join proposals p using (proposal_id)
     where o.call_id = %s) v on v.shown_proposal_id = h.proposal_id"""

CONFIRMED_RIDES = """
    select y.accepted_proposal_id as proposal_id, p.status as proposal_status, c.status as call_status, t.status as trip_status,
           y.left_at, t.assigned_at, t.trip_no
      from trip_parties y join trips t using (trip_id) join calls c using (call_id)
      join proposals p on p.proposal_id = y.accepted_proposal_id
     where y.call_id = %s"""


class NotFound(Exception):
    pass


def _at(value):
    return value and utc_z(value)


def _check_page(page: int, size: int) -> None:
    if page < 1 or not 1 <= size <= MAX_SIZE:
        raise ValueError("INVALID_PAGE")


async def _require(conn: AsyncConnection, table: str, column: str, value: str) -> None:
    if not await repo.row(conn, f"select 1 from {table} where {column} = %s", value):
        raise NotFound(value)


async def list_calls(conn: AsyncConnection, operator_id: str, status: str | None = None, keyword: str | None = None,
                     page: int = 1, size: int = 20) -> dict:
    """배차되지 않은 호출도 함께 준다. keyword는 호출 ID 또는 호출 번호."""
    _check_page(page, size)
    where, values = ["true"], []
    if status:
        where.append("c.status = %s")
        values.append(status)
    if keyword := (keyword or "").strip():
        where.append("(c.call_id = %s or c.call_no::text = %s)")
        values += [keyword, keyword]
    async with conn.transaction():
        out = await read_page(
            conn, page, size, "c.call_id, c.call_no, c.status, c.mode, c.requested_at, c.wait_limit_at, q.headcount, c.active_proposal_id,"
            " (select y.trip_id from trip_parties y join trips t using (trip_id) where y.call_id = c.call_id"
            "   order by t.assigned_at desc, t.trip_id desc limit 1)",
            f"from calls c left join call_conditions q using (call_id) where {' and '.join(where)}", values,
            "c.requested_at desc, c.call_id",
            lambda r: {"call_id": r[0], "call_no": r[1], "call_status": r[2], "mode": r[3], "requested_at": _at(r[4]),
                       "wait_limit_at": _at(r[5]), "headcount": r[6], "passenger_count": r[6],
                       "active_proposal_id": r[7], "trip_id": r[8]})
        await audit(conn, operator_id, "CALL_LIST_READ", None, "CALL", keyword or "*")
    return out


CALL_ROW = """
    select c.call_id, c.call_no, c.status, c.mode, c.requested_at, c.wait_limit_at, c.version as call_version, c.state_version,
           c.agreed_cap, c.active_proposal_id, c.scheduled_at, k.call_id as condition_call_id, k.headcount, k.taxi_type,
           k.gender_rule, k.walk_limit, k.wait_limit, k.detour_limit, k.max_size, z.name as zone_name
      from calls c left join call_conditions k using (call_id) left join zones z on z.zone_id = k.zone_id
     where c.call_id = %s"""

# 해제된 칸도 읽는다. 끝난 운행의 승차지가 거기 남아 있다
CALL_RIDES = """
    select y.trip_id, y.left_at, t.status, t.final_proposal_id, t.assigned_at, t.trip_no, z.zone_id as pickup_zone_id,
           z.name as pickup_name, b.bay_id, b.bay_no, st_y(z.location::geometry) as lat, st_x(z.location::geometry) as lng
      from trip_parties y join trips t using (trip_id)
      left join reservations r on r.proposal_id = t.final_proposal_id
      left join bays b on b.bay_id = r.bay_id
      left join zones z on z.zone_id = b.zone_id
     where y.call_id = %s"""

CALL_ENDS = "select before_status, after_status, reason from call_events where call_id = %s order by occurred_at, event_no"

CURRENT_PROPOSAL = """
    select p.proposal_id, p.status, p.version, p.expires_at, d.attempt_no, d.driver_id, d.requested_at, d.expires_at as answer_by,
           d.decision, d.closed_at, d.close_reason
      from offer_parties o join proposals p using (proposal_id)
      left join driver_requests d on d.proposal_id = p.proposal_id
     where o.call_id = %s and p.proposal_id = %s order by d.attempt_no"""

ENDED = ("COMPLETED", "CANCELED", "UNMATCHED", "NO_SHOW")


def _end_event(status: str, events: list[dict]) -> dict | None:
    if status not in ENDED:
        return None
    return next((e for e in reversed(events) if e["after_status"] == status), None)


def _ride_of(status: str, rides: list[dict], end: dict | None) -> dict | None:
    """이 호출의 상태에 맞는 운행. 다시 대기 중이면 거쳐 간 운행이 있어도 없다."""
    if status in ("REQUESTED", "PROVISIONAL"):
        return None
    if status in ("CONFIRMED", "BOARDED"):
        rides = [r for r in rides if r["left_at"] is None and r["status"] in ("ASSIGNED", "IN_PROGRESS")]
    elif status == "COMPLETED":  # 먼저 내린 일행의 호출은 운행보다 먼저 끝난다
        rides = [r for r in rides if r["left_at"] is None]
    elif end and end["before_status"] in ("REQUESTED", "PROVISIONAL"):
        return None
    return max(rides, key=lambda r: (r["assigned_at"], r["trip_no"]), default=None)


async def read_call(conn: AsyncConnection, call_id: str) -> dict:
    """자료가 없는 값은 None으로 둔다. 여러 문장이 같은 시점을 보도록 부르는 쪽이 트랜잭션을 잡는다."""
    found = await repo.rows(conn, CALL_ROW, call_id)
    if not found:
        raise NotFound(call_id)
    c = found[0]
    rides = await repo.rows(conn, CALL_RIDES, call_id)
    end = _end_event(c["status"], await repo.rows(conn, CALL_ENDS, call_id))
    ride = _ride_of(c["status"], rides, end)
    if c["status"] == "REQUESTED":
        wanted = None
    elif c["status"] == "PROVISIONAL":
        wanted = c["active_proposal_id"]
    else:
        wanted = c["active_proposal_id"] or (ride and ride["final_proposal_id"])
    offered = await repo.rows(conn, CURRENT_PROPOSAL, call_id, wanted) if wanted else []
    proposal = offered[0] if offered else None
    # 종료 기록 없이 남긴 참여는 최종 배정의 근거가 아니다
    unproven = c["status"] in ENDED and c["status"] != "COMPLETED" and not end
    pickup = ride if ride and not unproven and ride["bay_id"] is not None else None
    # 예약을 고치면 zone_id를 덮어써서 최초 희망 구역을 알 수 없다
    edited = c["scheduled_at"] is not None and c["call_version"] > 1
    return {
        "call_id": c["call_id"], "call_no": c["call_no"], "call_status": c["status"], "mode": c["mode"],
        "requested_at": _at(c["requested_at"]), "wait_limit_at": _at(c["wait_limit_at"]), "headcount": c["headcount"],
        "passenger_count": c["headcount"], "version": c["call_version"], "state_version": c["state_version"],
        "agreed_cap_krw": c["agreed_cap"], "active_proposal_id": c["active_proposal_id"], "trip_id": ride and ride["trip_id"],
        "proposals": await _proposals(conn, call_id),
        "proposal": proposal and {"proposal_id": proposal["proposal_id"], "status": proposal["status"],
                                  "version": proposal["version"], "expires_at": _at(proposal["expires_at"])},
        "attempts": [{"attempt_no": a["attempt_no"], "driver_id": a["driver_id"], "requested_at": _at(a["requested_at"]),
                      "expires_at": _at(a["answer_by"]), "decision": a["decision"], "closed_at": _at(a["closed_at"]),
                      "close_reason": a["close_reason"]} for a in offered if a["attempt_no"] is not None],
        "trip": ride and {"trip_id": ride["trip_id"], "status": ride["status"]},
        "requested_zone_name": None if edited else c["zone_name"],
        "condition": c["condition_call_id"] and {
            "taxi_type": c["taxi_type"], "gender_rule": c["gender_rule"], "walk_limit_minutes": c["walk_limit"],
            "wait_limit_minutes": c["wait_limit"], "detour_limit_minutes": c["detour_limit"], "max_size": c["max_size"]},
        "final_pickup": pickup and {"pickup_zone_id": pickup["pickup_zone_id"], "name": pickup["pickup_name"],
                                    "bay_id": pickup["bay_id"], "bay_name": f"{pickup['bay_no']}번 칸",
                                    "lat": pickup["lat"], "lng": pickup["lng"]},
        "is_reassigned": len({r["trip_id"] for r in rides}) > 1,
        "end_reason": end and end["reason"],
    }


async def call_detail(conn: AsyncConnection, operator_id: str, call_id: str) -> dict:
    async with conn.transaction():
        # 읽는 사이의 배차 변경이 섞이지 않게 한 스냅샷을 본다. 감사를 남겨야 해서 read only는 아니다
        await conn.execute("set transaction isolation level repeatable read")
        view = await read_call(conn, call_id)
        await audit(conn, operator_id, "CALL_READ", None, "CALL", call_id)
    return _without_unknown(view)


def _without_unknown(view: dict) -> dict:
    """명세에 자료 없음 표기가 아직 없다. 정책을 승인하기 전까지 그 키는 싣지 않는다. end_reason은 null이 계약이다."""
    for key in ("requested_zone_name", "final_pickup", "condition"):
        if view[key] is None:
            del view[key]
    if "condition" in view:
        view["condition"] = {k: v for k, v in view["condition"].items() if v is not None}
    return view


async def _proposals(conn: AsyncConnection, call_id: str) -> list[dict]:
    """이 호출이 거친 모든 제안과 기사 요청. 대표 결정은 이 호출 일행의 것만."""
    found = await repo.rows(
        conn, "select p.proposal_id, p.version, p.status, p.close_reason, o.decision as representative_decision, p.pickup_at,"
        " p.expires_at, r.bay_id, r.status as bay_status from offer_parties o join proposals p using (proposal_id)"
        " left join reservations r using (proposal_id) where o.call_id = %s order by p.pickup_at, p.proposal_id", call_id)
    asked = await repo.rows(
        conn, "select q.proposal_id, q.attempt_no, s.driver_id, s.vehicle_id, q.decision, q.decline_reason, q.close_reason,"
        " q.requested_at, q.replied_at from driver_requests q join shifts s using (shift_id)"
        " where q.proposal_id = any(%s) order by q.attempt_no", [p["proposal_id"] for p in found])
    return [{"proposal_id": p["proposal_id"], "version": p["version"], "proposal_status": p["status"], "close_reason": p["close_reason"],
             "representative_decision": p["representative_decision"], "pickup_at": _at(p["pickup_at"]),
             "hold_expires_at": _at(p["expires_at"]), "bay_id": p["bay_id"], "bay_status": p["bay_status"],
             "driver_requests": [{**{k: v for k, v in a.items() if k != "proposal_id"}, "requested_at": _at(a["requested_at"]),
                                  "replied_at": _at(a["replied_at"])} for a in asked if a["proposal_id"] == p["proposal_id"]]}
            for p in found]


async def read_history(conn: AsyncConnection, call_id: str, page: int, size: int) -> dict:
    """notified_at은 내부 인계를 마친 시각이다. 기록이 없는 pickup_name은 None이다."""
    return await read_page(
        conn, page, size, "proposal_id, attempt_no, kind, actor, reason, occurred_at, notified_at, item_id, version,"
        " pickup_name, proposal_pickup_at", HISTORY, [call_id, call_id, call_id], "occurred_at, item_id",
        lambda r: {"proposal_id": r[0], "attempt_no": r[1], "kind": r[2], "actor": r[3], "reason": r[4],
                   "occurred_at": _at(r[5]), "created_at": _at(r[5]), "notified_at": _at(r[6]), "version": r[8],
                   "pickup_name": r[9], "pickup_at": _at(r[10])})


def _valid_proposal(rides: list[dict]) -> str | None:
    """지금도 효력이 있는 마지막 확정 제안. 대기 중인 변경 제안과 사건 순서는 보지 않는다."""
    valid = [r for r in rides if r["left_at"] is None and r["proposal_status"] == "CONFIRMED"
             and (r["call_status"] == "COMPLETED"
                  or r["call_status"] in ("CONFIRMED", "BOARDED") and r["trip_status"] in ("ASSIGNED", "IN_PROGRESS"))]
    latest = max(valid, key=lambda r: (r["assigned_at"], r["trip_no"]), default=None)
    return latest and latest["proposal_id"]


async def dispatch_events(conn: AsyncConnection, operator_id: str, call_id: str, page: int = 1, size: int = 20) -> dict:
    _check_page(page, size)
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read")  # 목록, 총건수, 유효 제안이 같은 시점
        await _require(conn, "calls", "call_id", call_id)
        out = await read_history(conn, call_id, page, size)
        valid = _valid_proposal(await repo.rows(conn, CONFIRMED_RIDES, call_id))
        await audit(conn, operator_id, "DISPATCH_EVENTS_READ", None, "CALL", call_id)
    # 자료가 없을 때의 표기가 명세에 없다. 정해지기 전까지 그 키는 싣지 않는다
    out["items"] = [{k: v for k, v in item.items() if v is not None or k not in ("pickup_name", "pickup_at")}
                    for item in out["items"]]
    out["call_id"] = call_id
    return {**out, "valid_proposal_id": valid} if valid else out


async def call_events(conn: AsyncConnection, operator_id: str, call_id: str, page: int = 1, size: int = 20) -> dict:
    _check_page(page, size)
    async with conn.transaction():
        await _require(conn, "calls", "call_id", call_id)
        out = await read_page(
            conn, page, size, "event_id, before_status, after_status, reason, actor, occurred_at",
            "from call_events where call_id = %s", [call_id], "occurred_at, event_id",
            lambda r: {"event_id": r[0], "before_status": r[1], "after_status": r[2], "reason": r[3], "actor": r[4],
                       "occurred_at": _at(r[5])})
        await audit(conn, operator_id, "CALL_EVENTS_READ", None, "CALL", call_id)
    return out


async def trip_events(conn: AsyncConnection, operator_id: str, trip_id: str, page: int = 1, size: int = 20) -> dict:
    """어느 탑승자의 사건인지(ride_id)는 주지 않는다."""
    _check_page(page, size)
    async with conn.transaction():
        await _require(conn, "trips", "trip_id", trip_id)
        out = await read_page(
            conn, page, size, "trip_event_id, event_type, reason, actor, occurred_at",
            "from trip_events where trip_id = %s", [trip_id], "occurred_at, trip_event_id",
            lambda r: {"trip_event_id": r[0], "event_type": r[1], "reason": r[2], "actor": r[3], "occurred_at": _at(r[4])})
        await audit(conn, operator_id, "TRIP_EVENTS_READ", None, "TRIP", trip_id)
    return out
