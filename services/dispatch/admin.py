"""운영자의 배차 조회(O04)에 쓸 내부 함수. 상태·순번·이벤트를 바꾸지 않고 조회 감사만 남긴다.

부르는 쪽이 운영자 인증과 TRIP_READ 권한을 먼저 확인한다. PIN·좌표·주소·결제 정보는 읽지 않는다.
"""
from psycopg import AsyncConnection

from core.audit import audit
from core.http import utc_z
from core.pages import read_page
from dispatch import repository as repo

MAX_SIZE = 100

# 배차 이력: 제안의 사건과 그 제안의 기사 요청·종료. 동승 제안의 다른 호출 사건은 섞지 않는다
HISTORY = """from (
    select dispatch_event_id as item_id, proposal_id, version, null::int as attempt_no, kind, actor, reason, created_at as occurred_at, notified_at
      from dispatch_events where call_id = %s
    union all
    select q.proposal_id || '#' || q.attempt_no || e.suffix, q.proposal_id,
           (select version from proposals where proposal_id = q.proposal_id), q.attempt_no, e.kind, null, e.reason, e.at, null
      from offer_parties o join driver_requests q using (proposal_id)
      cross join lateral (values ('A', 'DRIVER_REQUESTED', null, q.requested_at),
                                 ('B', 'DRIVER_REQUEST_CLOSED', coalesce(q.close_reason, q.decision), coalesce(q.closed_at, q.replied_at))
                         ) as e(suffix, kind, reason, at)
     where o.call_id = %s and e.at is not null) h"""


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


async def call_detail(conn: AsyncConnection, operator_id: str, call_id: str) -> dict:
    """현재 제안은 점유 중인 제안, 없으면 이 호출이 탄 운행의 확정 제안. 한 문장으로 읽는다."""
    async with conn.transaction():
        found = await repo.rows(
            conn, "select c.call_id, c.call_no, c.status, c.mode, c.requested_at, c.wait_limit_at, k.headcount, c.version as call_version,"
            " c.state_version, c.agreed_cap, c.active_proposal_id,"
            " p.proposal_id, p.status as proposal_status, p.version, p.expires_at, t.trip_id, t.status as trip_status,"
            " d.attempt_no, d.driver_id, d.requested_at as asked_at, d.expires_at as answer_by, d.decision, d.closed_at, d.close_reason"
            " from calls c left join call_conditions k using (call_id)"
            " left join lateral (select y.trip_id, x.status, x.final_proposal_id from trip_parties y join trips x using (trip_id)"
            "   where y.call_id = c.call_id order by x.assigned_at desc, x.trip_id desc limit 1) t on true"
            " left join proposals p on p.proposal_id = coalesce(c.active_proposal_id, t.final_proposal_id)"
            " left join driver_requests d on d.proposal_id = p.proposal_id"
            " where c.call_id = %s order by d.attempt_no", call_id)
        if not found:
            raise NotFound(call_id)
        proposals = await _proposals(conn, call_id)
        await audit(conn, operator_id, "CALL_READ", None, "CALL", call_id)
    c = found[0]
    return {"call_id": c["call_id"], "call_no": c["call_no"], "call_status": c["status"], "mode": c["mode"],
            "requested_at": _at(c["requested_at"]), "wait_limit_at": _at(c["wait_limit_at"]), "headcount": c["headcount"],
            "passenger_count": c["headcount"], "version": c["call_version"], "state_version": c["state_version"],
            "agreed_cap_krw": c["agreed_cap"], "active_proposal_id": c["active_proposal_id"], "trip_id": c["trip_id"],
            "proposals": proposals,
            "proposal": c["proposal_id"] and {"proposal_id": c["proposal_id"], "status": c["proposal_status"], "version": c["version"],
                                              "expires_at": _at(c["expires_at"])},
            "attempts": [{"attempt_no": a["attempt_no"], "driver_id": a["driver_id"], "requested_at": _at(a["asked_at"]),
                          "expires_at": _at(a["answer_by"]), "decision": a["decision"], "closed_at": _at(a["closed_at"]),
                          "close_reason": a["close_reason"]} for a in found if a["attempt_no"] is not None],
            "trip": c["trip_id"] and {"trip_id": c["trip_id"], "status": c["trip_status"]}}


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


async def dispatch_events(conn: AsyncConnection, operator_id: str, call_id: str, page: int = 1, size: int = 20) -> dict:
    """notified_at은 내부 인계를 마친 시각이다."""
    _check_page(page, size)
    async with conn.transaction():
        await _require(conn, "calls", "call_id", call_id)
        out = await read_page(
            conn, page, size, "proposal_id, attempt_no, kind, actor, reason, occurred_at, notified_at, item_id, version", HISTORY,
            [call_id, call_id], "occurred_at, item_id",
            lambda r: {"proposal_id": r[0], "attempt_no": r[1], "kind": r[2], "actor": r[3], "reason": r[4],
                       "occurred_at": _at(r[5]), "created_at": _at(r[5]),
                       "notified_at": _at(r[6]), "version": r[8]})
        await audit(conn, operator_id, "DISPATCH_EVENTS_READ", None, "CALL", call_id)
    return out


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
