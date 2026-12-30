import os
from uuid import UUID

from psycopg import AsyncConnection

from boarding.current import WAITING, call_not_found, current, driver_trip, invalid, lock
from boarding.privacy import has_contact
from boarding.schemas import LocationIn
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.outbox import add_event

FAKE_SAFE_NUMBER = os.getenv("FAKE_SAFE_NUMBER") == "1"


async def share_location(member_id: str, call_id: str, body: LocationIn) -> dict:
    if has_contact(body.note):
        raise invalid()
    async with db.connection() as conn, conn.transaction():
        call = await (await conn.execute(
            "select exists (select 1 from party_members m where m.party_id = c.party_id and member_id = %s and invite_status = 'ACCEPTED')"
            " from calls c where call_id = %s", (member_id, call_id))).fetchone()
        if not call:
            raise call_not_found()
        if not call[0]:
            raise ApiError(403, "NOT_CALL_MEMBER", "이 호출의 일행만 볼 수 있습니다.")
        await lock(conn, call_id)
        trip = await current(conn, call_id)
        if not trip:
            raise ApiError(409, "ASSIGNMENT_NOT_READY", "아직 배차가 확정되지 않았습니다.")
        row = await (await conn.execute(
            "insert into location_shares (ride_id, location, note) select ride_id, st_setsrid(st_makepoint(%s, %s), 4326)::geography, %s"
            " from trip_passengers join party_members using (participant_id) where trip_party_id = %s and member_id = %s and status = any(%s)"
            " returning location_share_id, shared_at", (body.lng, body.lat, body.note or None, trip.trip_party_id, member_id, list(WAITING)))).fetchone()
        if not row:
            raise ApiError(409, "CONTACT_NOT_ALLOWED", "지금은 기사에게 연락할 수 없습니다.")
        shared = {"location_share_id": row[0], "shared_at": utc_z(row[1])}
        await add_event(conn, "passenger.location_shared", "SHIFT", trip.shift_id,
                        {**shared, "call_id": call_id, "trip_id": trip.trip_id, "lat": body.lat, "lng": body.lng, "note": body.note or None})
        return shared


async def read_locations(driver_id: str, call_id: str) -> dict:
    async with db.connection() as conn:
        trip = await driver_trip(conn, driver_id, call_id)
        # 확정 제안이 바뀌면 그 전에 보낸 위치는 이전 승차장 기준이라 내주지 않는다
        rows = await (await conn.execute(
            "select l.location_share_id, participant_id, st_y(l.location::geometry), st_x(l.location::geometry), l.note, l.shared_at"
            " from trip_passengers p cross join lateral"
            " (select * from location_shares where ride_id = p.ride_id and shared_at > coalesce((select max(created_at)"
            "  from dispatch_events where call_id = %s and proposal_id = %s and kind = 'CONFIRMED'), '-infinity')"
            "  order by shared_at desc, location_share_id limit 1) l"
            " where p.trip_party_id = %s and p.status = any(%s) order by l.shared_at desc",
            (call_id, trip.final_proposal_id, trip.trip_party_id, list(WAITING)))).fetchall()
    return {"items": [{"location_share_id": row[0], "participant_id": row[1], "lat": row[2], "lng": row[3], "note": row[4], "shared_at": utc_z(row[5])}
                      for row in rows]}


async def connect_safe_number(driver_id: str, call_id: str, trip_id: str, key: UUID, request_hash: str) -> dict:
    async with db.connection() as conn:
        return await once(conn, driver_id, key, request_hash, lambda: _connect(conn, driver_id, call_id, trip_id))


async def _connect(conn: AsyncConnection, driver_id: str, call_id: str, trip_id: str) -> dict:
    await lock(conn, call_id)
    trip = await driver_trip(conn, driver_id, call_id)
    if trip.trip_id != trip_id:
        raise invalid()
    if not await (await conn.execute("select 1 from trip_passengers where trip_party_id = %s and status = any(%s) limit 1",
                                     (trip.trip_party_id, list(WAITING)))).fetchone():
        raise ApiError(409, "PASSENGER_ALREADY_PROCESSED", "이미 처리한 승객입니다.")
    if not FAKE_SAFE_NUMBER:
        raise ApiError(502, "SAFE_NUMBER_UNAVAILABLE", "안심번호를 연결할 수 없습니다.")
    row = await (await conn.execute(
        "insert into safe_number_calls (trip_id, call_id, safe_number, expires_at) values (%s, %s, '0500-0000-0000', now() + interval '15 minutes')"
        " returning safe_call_id, safe_number, expires_at", (trip_id, call_id))).fetchone()
    return {"safe_call_id": row[0], "safe_number": row[1], "expires_at": utc_z(row[2])}


async def read_guardian_page(share_token: str) -> dict:
    async with db.connection() as conn:
        row = await (await conn.execute(
            "select l.revoked_at is null and l.expires_at > now() and p.status not in ('ALIGHTED', 'NO_SHOW') and y.left_at is null"
            " and t.status in ('ASSIGNED', 'IN_PROGRESS'), l.scope, l.started_at, l.expires_at, t.plate_shown, v.model, v.color,"
            " st_y(w.position::geometry), st_x(w.position::geometry), w.recorded_at"
            " from share_links l join trip_passengers p using (ride_id) join trip_parties y using (trip_party_id) join trips t using (trip_id)"
            " join shifts s using (shift_id) join vehicles v using (vehicle_id)"
            " left join dispatch_presence w on w.shift_id = t.shift_id and 'MY_LOCATION' = any(l.scope) and p.status = 'BOARDED'"
            " and w.recorded_at >= p.boarded_at where l.link_ref = %s", (share_token,))).fetchone()
    if not row:
        raise ApiError(404, "SHARE_LINK_NOT_FOUND", "공유 링크를 찾을 수 없습니다.")
    if not row[0]:
        raise ApiError(410, "SHARE_LINK_EXPIRED", "공유가 끝났습니다.")
    return {"status": "ACTIVE", "passenger_location": {"lat": row[7], "lng": row[8], "recorded_at": utc_z(row[9])} if row[9] else None,
            "vehicle": {"plate_number": row[4], "model": row[5], "color": row[6]} if "VEHICLE" in row[1] else None,
            "started_at": utc_z(row[2]), "expires_at": utc_z(row[3])}
