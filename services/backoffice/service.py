from datetime import datetime

from psycopg import AsyncConnection

from backoffice.schemas import AuditQuery, DriverQuery, Page, PeriodQuery, RegistrationQuery, TripQuery
from core.audit import audit
from core.db import db
from core.http import ApiError, utc_z
from core.pages import case_no, driver_no, read_page, trip_no
from drivers.reviews import SUMMARY, summary

AUDIT = "audit_id, operator_id, action, target_type, target_key, result, created_at"
DRIVER = "d.driver_id, d.driver_no, d.name, d.affiliation, d.approval_status, d.status, coalesce(s.duty_status, 'OFFLINE'), r.plate"
DRIVERS = """from drivers d
    left join (registrations r join applications a using (application_id)) on a.driver_id = d.driver_id and r.valid_to is null
    left join shifts s on s.driver_id = d.driver_id and s.offline_at is null"""
RODE = "(y.left_at is null or y.left_at >= t.started_at or (t.started_at is null and t.status in ('CANCELED', 'INTERRUPTED')))"
TRIP = f"""t.trip_id, t.trip_no, t.status, s.driver_id, r.plate,
    (select count(*) from trip_parties y where y.trip_id = t.trip_id and {RODE}),
    (select count(*) from trip_passengers p join trip_parties y using (trip_party_id) where y.trip_id = t.trip_id and {RODE}
       and (p.status in ('BOARDED', 'ALIGHTED') or (t.started_at is null and p.status <> 'NO_SHOW'))),
    t.assigned_at, t.started_at, t.ended_at"""
TRIPS = "from trips t join shifts s using (shift_id) join registrations r using (registration_id)"
CASES = """from cases c
    left join lateral (
      select l.relation from case_links l where l.case_id = c.case_id and (l.driver_id = %s or (l.driver_id is null and l.trip_id in
        (select t.trip_id from trips t join shifts s using (shift_id) where s.driver_id = %s)))
      order by l.driver_id is null, l.linked_at desc, l.link_id limit 1) link on true
    left join lateral (
      select g.signal_id, n.sanction_id from signals g
      left join sanctions n on n.signal_id = g.signal_id and n.driver_id = g.driver_id and n.status <> 'REVOKED'
      where g.case_id = c.case_id and g.driver_id = %s
      order by n.sanction_id is null, n.starts_at desc, g.signal_id limit 1) signal on true
    where (c.driver_id = %s or link.relation is not null or signal.signal_id is not null)"""


def _at(value: datetime | None) -> str | None:
    return value and utc_z(value)


def _matching(*conditions: tuple) -> tuple[str, list]:
    used = [(condition, value) for condition, value in conditions if value not in (None, "")]
    return "".join(f" and {condition}" for condition, _ in used), [value for _, value in used]


async def _check_driver(conn: AsyncConnection, driver_id: str) -> None:
    if not await (await conn.execute("select 1 from drivers where driver_id = %s", (driver_id,))).fetchone():
        raise _driver_not_found()


def _driver_not_found() -> ApiError:
    return ApiError(404, "DRIVER_NOT_FOUND", "기사를 찾을 수 없습니다.")


def _audit_view(row: tuple) -> dict:
    return {"audit_id": row[0], "operator_id": row[1], "action": row[2], "target_type": row[3], "target_id": row[4],
            "result": row[5], "created_at": utc_z(row[6])}


async def read_audit_logs(query: AuditQuery) -> dict:
    where, values = _matching(("operator_id = %s", query.operator_id), ("action_group = %s", query.action_group),
                              ("target_type = %s", query.target_type), ("target_key = %s", query.target_id),
                              ("created_at >= %s", query.start), ("created_at < %s", query.to))
    async with db.connection() as conn:
        return await read_page(conn, query.page, query.size, AUDIT, f"from audit_logs where true{where}", values, "created_at desc, audit_id", _audit_view)


async def read_audit_log(audit_id: str) -> dict:
    async with db.connection() as conn:
        row = await (await conn.execute(f"select {AUDIT}, reason, before, after from audit_logs where audit_id = %s", (audit_id,))).fetchone()
    if not row:
        raise ApiError(404, "AUDIT_LOG_NOT_FOUND", "작업 이력을 찾을 수 없습니다.")
    return {**_audit_view(row), "reason": row[7], "before": row[8], "after": row[9]}


def _driver_view(row: tuple) -> dict:
    return {"driver_id": row[0], "driver_no": f"D-{row[1]:04d}", "display_name": row[2], "affiliation": row[3],
            "approval_status": row[4], "account_status": row[5], "duty_status": row[6], "plate_number": row[7]}


async def read_drivers(query: DriverQuery) -> dict:
    where, values = _matching(("position(%s in replace(d.affiliation, ' ', '')) > 0", (query.affiliation or "").replace(" ", "")),
                              ("d.status = %s", query.account_status), ("coalesce(s.duty_status, 'OFFLINE') = %s", query.duty_status))
    if keyword := (query.keyword or "").replace(" ", ""):
        where += " and (d.driver_no::text = %s or position(%s in replace(d.name, ' ', '')) > 0 or position(%s in replace(r.plate, ' ', '')) > 0)"
        values += [driver_no(keyword), keyword, keyword]
    async with db.connection() as conn:
        return await read_page(conn, query.page, query.size, DRIVER, f"{DRIVERS} where true{where}", values, "d.driver_no", _driver_view)


async def read_driver(operator_id: str, driver_id: str) -> dict:
    async with db.connection() as conn:
        row = await (await conn.execute(
            f"select {DRIVER}, d.phone, d.approved_at, r.registration_id, r.taxi_type, r.capacity {DRIVERS} where d.driver_id = %s", (driver_id,))).fetchone()
        if not row:
            raise _driver_not_found()
        await audit(conn, operator_id, "DRIVER_READ", None, "DRIVER", driver_id)
    return {**_driver_view(row), "phone": f"{row[8][:3]}-****-{row[8][-4:]}", "approved_at": _at(row[9]),
            "vehicle": row[10] and {"registration_id": row[10], "plate_number": row[7], "taxi_type": row[11], "capacity": row[12]}}


async def read_applications(driver_id: str, page: Page) -> dict:
    async with db.connection() as conn:
        await _check_driver(conn, driver_id)
        return await read_page(conn, page.page, page.size, SUMMARY, "from applications a where a.driver_id = %s", [driver_id],
                           "a.submitted_at desc, a.application_id", summary)


async def read_calls(driver_id: str, query: PeriodQuery) -> dict:
    where, values = _matching(("q.requested_at >= %s", query.start), ("q.requested_at < %s", query.to))
    async with db.connection() as conn:
        await _check_driver(conn, driver_id)
        return await read_page(
            conn, query.page, query.size, "q.proposal_id, q.attempt_no, array(select call_id from offer_parties where proposal_id = q.proposal_id order by call_id),"
            " q.decision, q.requested_at, q.replied_at",
            f"from driver_requests q join shifts s using (shift_id) where s.driver_id = %s{where}", [driver_id, *values],
            "q.requested_at desc, q.proposal_id, q.attempt_no desc",
            lambda row: {"proposal_id": row[0], "attempt_no": row[1], "call_ids": row[2], "decision": row[3],
                         "requested_at": utc_z(row[4]), "replied_at": _at(row[5])})


async def read_cases(operator_id: str, driver_id: str, query: PeriodQuery) -> dict:
    where, values = _matching(("c.created_at >= %s", query.start), ("c.created_at < %s", query.to))
    async with db.connection() as conn:
        await _check_driver(conn, driver_id)
        await audit(conn, operator_id, "DRIVER_CASES_READ", None, "DRIVER", driver_id)
        return await read_page(
            conn, query.page, query.size, "c.case_id, c.case_no, c.kind, c.category, left(c.original, 100), c.member_id, c.driver_id, c.assignee_id, c.priority,"
            " c.status, c.version, c.created_at, link.relation, signal.sanction_id",
            CASES + where, [driver_id] * 4 + values, "c.created_at desc, c.case_id",
            lambda row: {"case_id": row[0], "case_no": case_no(row[2], row[1]), "kind": row[2], "category": row[3], "summary": row[4],
                         "reporter_type": "CUSTOMER" if row[5] else "DRIVER", "reporter_id": row[5] or row[6], "assignee_id": row[7],
                         "priority": row[8], "status": row[9], "version": row[10], "created_at": utc_z(row[11]),
                         "relation": "REPORTER" if row[6] == driver_id else row[12] or "SUBJECT", "sanction_id": row[13]})


def _trip_view(row: tuple) -> dict:
    return {"trip_id": row[0], "trip_no": f"T-{row[1]:04d}", "status": row[2], "driver_id": row[3], "plate_number": row[4],
            "party_count": row[5], "passenger_count": row[6], "assigned_at": utc_z(row[7]), "started_at": _at(row[8]), "ended_at": _at(row[9])}


async def read_trips(driver_id: str, query: PeriodQuery) -> dict:
    where, values = _matching(("t.assigned_at >= %s", query.start), ("t.assigned_at < %s", query.to))
    async with db.connection() as conn:
        await _check_driver(conn, driver_id)
        return await read_page(conn, query.page, query.size, TRIP, f"{TRIPS} where s.driver_id = %s and t.status in ('COMPLETED', 'CANCELED', 'INTERRUPTED'){where}",
                           [driver_id, *values], "t.assigned_at desc, t.trip_id", _trip_view)


async def search_trips(query: TripQuery) -> dict:
    where, values = _matching(("t.status = %s", query.status), ("t.assigned_at >= %s", query.start), ("t.assigned_at < %s", query.to))
    if keyword := (query.keyword or "").replace(" ", ""):
        where += f""" and (t.trip_no::text = %s or position(%s in replace(r.plate, ' ', '')) > 0
            or exists (select 1 from drivers d where d.driver_id = s.driver_id and d.driver_no::text = %s)
            or exists (select 1 from trip_parties y join trip_passengers p using (trip_party_id) join party_members a using (participant_id)
              join members m using (member_id) where y.trip_id = t.trip_id and {RODE} and %s in (m.member_id, m.member_no::text)))"""
        values += [trip_no(keyword), keyword, driver_no(keyword), keyword.lstrip("0")]
    async with db.connection() as conn, conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        return await read_page(conn, query.page, query.size, TRIP, f"{TRIPS} where true{where}", values, "t.assigned_at desc, t.trip_id", _trip_view)


async def read_registrations(driver_id: str, query: RegistrationQuery) -> dict:
    where, values = "", []
    if query.at:
        where, values = " and r.valid_from <= %s and (r.valid_to is null or r.valid_to > %s)", [query.at] * 2
    async with db.connection() as conn:
        await _check_driver(conn, driver_id)
        return await read_page(
            conn, query.page, query.size, "r.registration_id, r.plate, r.taxi_type, r.capacity, r.valid_from, r.valid_to",
            f"from registrations r join applications a using (application_id) where a.driver_id = %s{where}", [driver_id, *values],
            "r.valid_from desc, r.registration_id",
            lambda row: {"registration_id": row[0], "plate_number": row[1], "taxi_type": row[2], "capacity": row[3],
                         "valid_from": utc_z(row[4]), "valid_to": _at(row[5])})


def _trip_not_found() -> ApiError:
    return ApiError(404, "TRIP_NOT_FOUND", "운행을 찾을 수 없습니다.")


async def read_trip(operator_id: str, trip_id: str) -> dict:
    async with db.connection() as conn:
        row = await (await conn.execute(
            f"select {TRIP}, t.plate_shown, s.registration_id, t.interruption_reason {TRIPS} where t.trip_id = %s", (trip_id,))).fetchone()
        if not row:
            raise _trip_not_found()
        await audit(conn, operator_id, "TRIP_READ", None, "TRIP", trip_id)
        stops = await (await conn.execute(
            "select sequence, kind, name, arrived_at from trip_stops where trip_id = %s order by sequence", (trip_id,))).fetchall()
    return {**_trip_view(row), "shown_plate_number": row[10], "registration_id": row[11], "interruption_reason": row[12],
            "stops": [{"sequence": s[0], "kind": s[1], "name": s[2], "arrived_at": _at(s[3])} for s in stops]}


async def read_trip_parties(operator_id: str, trip_id: str) -> dict:
    async with db.connection() as conn:
        if not await (await conn.execute("select 1 from trips where trip_id = %s", (trip_id,))).fetchone():
            raise _trip_not_found()
        await audit(conn, operator_id, "TRIP_PARTIES_READ", None, "TRIP", trip_id)
        rows = await (await conn.execute(
            f"""select y.trip_party_id, y.call_id, (select member_id from party_members where participant_id = y.current_rep_id),
                (select order_id from orders where trip_party_id = y.trip_party_id), p.participant_id, p.status, p.boarded_at, p.alighted_at
                from trip_parties y join trips t using (trip_id) join calls c using (call_id)
                left join (trip_passengers p join party_members a using (participant_id)) on p.trip_party_id = y.trip_party_id
                where y.trip_id = %s and {RODE} order by c.call_no, y.trip_party_id, a.invite_seq""", (trip_id,))).fetchall()
    parties = {}
    for row in rows:
        party = parties.setdefault(row[0], {"trip_party_id": row[0], "call_id": row[1], "representative_customer_id": row[2], "order_id": row[3], "passengers": []})
        if row[4]:
            party["passengers"].append({"participant_id": row[4], "status": row[5], "boarded_at": _at(row[6]), "alighted_at": _at(row[7])})
    return {"items": list(parties.values())}
