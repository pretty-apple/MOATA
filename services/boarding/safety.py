import os
import secrets
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import namedtuple_row

from boarding.current import call_not_found, lock
from boarding.schemas import GuideQuery, NonBoardingIn
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.pages import case_no
from dispatch import repository as repo
from payments import holds

SHARE_PAGE = "http://localhost:8000/admin/share.html"
NOT_BOARDED = "타지 않았는데 운행이 시작됐어요."


def _not_member() -> ApiError:
    return ApiError(403, "NOT_CALL_MEMBER", "이 호출의 일행만 볼 수 있습니다.")


async def _check_member(conn: AsyncConnection, member_id: str, call_id: str, refused: ApiError, locking: str = "") -> None:
    call = await (await conn.execute("select party_id from calls where call_id = %s", (call_id,))).fetchone()
    if not call:
        raise call_not_found()
    if not await (await conn.execute(f"select 1 from party_members where party_id = %s and member_id = %s and invite_status = 'ACCEPTED' {locking}",
                                     (call[0], member_id))).fetchone():
        raise refused


async def _lock_ride(conn: AsyncConnection, member_id: str, call_id: str, refused: ApiError) -> Any | None:
    await _check_member(conn, member_id, call_id, refused)
    await repo.lock(conn)
    await lock(conn, call_id)
    await _check_member(conn, member_id, call_id, refused, "for share")
    return await (await conn.cursor(row_factory=namedtuple_row).execute(
        "select r.ride_id, r.status, t.trip_id, t.status as trip_status, t.started_at, t.plate_shown, c.status as call_status"
        " from trip_passengers r join party_members m using (participant_id) join trip_parties y using (trip_party_id)"
        " join trips t using (trip_id) join calls c using (call_id)"
        " where y.call_id = %s and y.left_at is null and m.member_id = %s and m.invite_status = 'ACCEPTED'", (call_id, member_id))).fetchone()


async def start_share(member_id: str, call_id: str) -> dict:
    async with db.connection() as conn, conn.transaction():
        ride = await _lock_ride(conn, member_id, call_id, call_not_found())
        if (not ride or ride.call_status not in ("CONFIRMED", "BOARDED") or ride.trip_status not in ("ASSIGNED", "IN_PROGRESS")
                or ride.status in ("ALIGHTED", "NO_SHOW")):
            raise ApiError(409, "SHARE_NOT_ALLOWED", "지금은 위치를 공유할 수 없습니다.")
        columns = "link_id, link_ref, scope, started_at, expires_at"
        link = await (await conn.execute(
            f"select {columns} from share_links where ride_id = %s and revoked_at is null and expires_at > clock_timestamp()"
            " order by started_at desc limit 1", (ride.ride_id,))).fetchone()
        if not link:
            link = await (await conn.execute(
                "insert into share_links (ride_id, scope, link_ref, started_at, expires_at) select %s, '{MY_LOCATION,VEHICLE}', %s, at, at + interval '3 hours'"
                f" from clock_timestamp() at returning {columns}", (ride.ride_id, secrets.token_urlsafe(32)))).fetchone()
    return {"share_id": link[0], "share_url": f"{os.getenv('SHARE_PAGE_URL') or SHARE_PAGE}#{link[1]}", "scope": link[2],
            "started_at": utc_z(link[3]), "expires_at": utc_z(link[4])}


async def stop_share(member_id: str, share_id: str) -> dict:
    async with db.connection() as conn, conn.transaction():
        call = await (await conn.execute(
            "select y.call_id from share_links l join trip_passengers using (ride_id) join trip_parties y using (trip_party_id)"
            " join party_members using (participant_id) where l.link_id = %s and member_id = %s", (share_id, member_id))).fetchone()
        if not call:
            raise ApiError(404, "SHARE_LINK_NOT_FOUND", "공유 링크를 찾을 수 없습니다.")
        await repo.lock(conn)
        await lock(conn, call[0])
        revoked_at = (await (await conn.execute(
            "update share_links set revoked_at = coalesce(revoked_at, clock_timestamp()) where link_id = %s returning revoked_at", (share_id,))).fetchone())[0]
    return {"share_id": share_id, "revoked_at": utc_z(revoked_at)}


async def record_emergency(member_id: str, call_id: str, body: GuideQuery) -> dict:
    async with db.connection() as conn, conn.transaction():
        ride = await _lock_ride(conn, member_id, call_id, _not_member())
        if not ride or ride.status != "BOARDED":
            raise ApiError(409, "PASSENGER_NOT_ON_BOARD", "탑승 중인 승객만 사용할 수 있습니다.")
        event = await (await conn.execute(
            "insert into safety_events (member_id, call_id, trip_id, plate_shown, location, opened_at)"
            " values (%s, %s, %s, %s, st_setsrid(st_makepoint(%s::float8, %s::float8), 4326)::geography, clock_timestamp()) returning safety_event_id, opened_at",
            (member_id, call_id, ride.trip_id, ride.plate_shown, body.lng, body.lat))).fetchone()
    return {"safety_event_id": event[0], "plate_number": ride.plate_shown,
            "location": None if body.lat is None else {"lat": body.lat, "lng": body.lng, "address": None},
            "emergency_tel": "112", "opened_at": utc_z(event[1]), "case_id": None}


async def report_non_boarding(member_id: str, call_id: str, body: NonBoardingIn, key: UUID, request_hash: str) -> dict:
    async with db.connection() as conn:
        return await once(conn, member_id, key, request_hash, lambda: _report(conn, member_id, call_id, body.description or NOT_BOARDED))


async def _report(conn: AsyncConnection, member_id: str, call_id: str, description: str) -> dict:
    ride = await _lock_ride(conn, member_id, call_id, call_not_found())
    if not ride:
        raise ApiError(409, "ASSIGNMENT_NOT_READY", "아직 배차가 확정되지 않았습니다.")
    if not ride.started_at:
        raise ApiError(409, "INVALID_TRIP_STATUS", "아직 출발하지 않은 운행입니다.")
    if await (await conn.execute(
            "select 1 from cases join case_links using (case_id) where member_id = %s and kind = 'REPORT' and category = 'NO_SHOW' and ride_id = %s limit 1",
            (member_id, ride.ride_id))).fetchone():
        raise ApiError(409, "REPORT_ALREADY_EXISTS", "이미 신고를 접수했습니다.")
    share = await (await conn.execute("select share_id, order_id from order_shares where ride_id = %s for update", (ride.ride_id,))).fetchone()
    case_id, number, status, created_at = await (await conn.execute(
        "insert into cases (member_id, kind, category, original) values (%s, 'REPORT', 'NO_SHOW', %s) returning case_id, case_no, status, created_at",
        (member_id, description))).fetchone()
    await conn.execute("insert into case_links (case_id, trip_id, relation) values (%s, %s, 'TRIP')", (case_id, ride.trip_id))
    await conn.execute("insert into case_links (case_id, ride_id, relation) values (%s, %s, 'RIDE')", (case_id, ride.ride_id))
    held = False
    if share:
        await conn.execute("insert into case_links (case_id, share_id, relation) values (%s, %s, 'PAYMENT')", (case_id, share[0]))
        held = (await conn.execute(
            "update order_shares set billing_hold = true, settlement_status = 'ESTIMATED', hold_case_id = %s where share_id = %s and status = 'UNPAID'"
            " and not exists (select 1 from payments where share_id = %s and status in ('PENDING', 'CHECKING', 'APPROVED'))",
            (case_id, share[0], share[0]))).rowcount == 1
        if held:
            await holds._update_order(conn, share[1])
    return {"case_id": case_id, "case_no": case_no("REPORT", number), "status": status, "is_billing_held": held, "received_at": utc_z(created_at)}
