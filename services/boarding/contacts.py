import os
import re
import unicodedata
from uuid import UUID

from psycopg import AsyncConnection

from boarding.current import WAITING, call_not_found, current, driver_trip, invalid, lock
from boarding.schemas import ContactIn
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.outbox import add_event

FAKE_CALL = os.getenv("FAKE_AI_CALL") == "1"
PRIVATE = re.compile(r"(?<!\d)(?:(?:\+?82|0)(?:[\s\-.()/·_~]*\d){7,10}|\d{4}[\s\-.()/·_~]?\d{4})(?!\d)|\S@\S")
MESSAGE = "message_id, sender_type, body, status, sent_at"
ATTEMPT = "a.request_id, p.call_id, a.channel, a.status, a.message, a.approved_at, a.result, a.is_wait_accepted, a.ended_at"


def _message(row: tuple) -> dict:
    return {"message_id": row[0], "sender_type": row[1], "body": row[2], "status": row[3], "sent_at": utc_z(row[4])}


async def read_messages(driver_id: str, call_id: str, after: str | None) -> dict:
    async with db.connection() as conn:
        trip = await driver_trip(conn, driver_id, call_id)
        since = None
        if after is not None:
            since = await (await conn.execute("select sent_at from messages where message_id = %s and call_id = %s and trip_id = %s",
                                              (after, call_id, trip.trip_id))).fetchone()
            if not since:
                raise invalid()
        cur = await conn.execute(
            f"select {MESSAGE} from messages where call_id = %s and trip_id = %s"
            " and (%s::timestamptz is null or (sent_at, message_id) > (%s, %s)) order by sent_at, message_id",
            (call_id, trip.trip_id, since and since[0], since and since[0], after))
        return {"items": [_message(row) for row in await cur.fetchall()]}


async def send_message(driver_id: str, call_id: str, body: str, key: UUID, request_hash: str) -> dict:
    async with db.connection() as conn:
        return await once(conn, driver_id, key, request_hash, lambda: _send_message(conn, driver_id, call_id, body))


async def _send_message(conn: AsyncConnection, driver_id: str, call_id: str, body: str) -> dict:
    await lock(conn, call_id)
    trip = await driver_trip(conn, driver_id, call_id)
    if not await (await conn.execute("select 1 from trip_passengers where trip_party_id = %s and status = any(%s) limit 1",
                                     (trip.trip_party_id, list(WAITING)))).fetchone():
        raise ApiError(409, "CONTACT_NOT_ALLOWED", "지금은 승객에게 연락할 수 없습니다.")
    message = _message(await (await conn.execute(
        "insert into messages (trip_id, call_id, sender_type, body, sent_at) values (%s, %s, 'DRIVER', %s, clock_timestamp())"
        f" returning {MESSAGE}", (trip.trip_id, call_id, body))).fetchone())
    await add_event(conn, "message.received", "CALL", call_id, {**message, "call_id": call_id})
    return message


def _attempt(row: tuple) -> dict:
    return {"request_id": row[0], "call_id": row[1], "channel": row[2], "status": row[3], "message": row[4], "approved_at": utc_z(row[5]),
            "result": row[8] and {"summary": row[6], "is_wait_accepted": row[7], "ended_at": utc_z(row[8])}}


async def _read(conn: AsyncConnection, member_id: str, request_id: str) -> dict | None:
    row = await (await conn.execute(
        f"select {ATTEMPT} from contact_attempts a join meet_sessions using (session_id) join trip_passengers t using (ride_id)"
        " join trip_parties p using (trip_party_id) join party_members m using (participant_id)"
        " where a.request_id = %s and m.member_id = %s", (request_id, member_id))).fetchone()
    return row and _attempt(row)


async def _end_fake_calls(conn: AsyncConnection) -> None:
    if FAKE_CALL:
        await conn.execute(
            "update contact_attempts set status = 'COMPLETED', result = '기사님이 3분 기다리겠다고 했어요. (가짜 통화)', is_wait_accepted = true,"
            " ended_at = clock_timestamp() where status = 'CONNECTING' and approved_at < clock_timestamp() - interval '5 seconds'")


async def read_contact(member_id: str, request_id: str) -> dict:
    async with db.connection() as conn:
        await _end_fake_calls(conn)
        found = await _read(conn, member_id, request_id)
    if not found:
        raise ApiError(404, "CONTACT_REQUEST_NOT_FOUND", "연락 요청을 찾을 수 없습니다.")
    return found


async def request_contact(member_id: str, call_id: str, body: ContactIn, key: UUID, request_hash: str) -> dict:
    async with db.connection() as conn:
        return await once(conn, member_id, key, request_hash, lambda: _request_contact(conn, member_id, call_id, body))


async def _request_contact(conn: AsyncConnection, member_id: str, call_id: str, body: ContactIn) -> dict:
    place = body.confirmed_location
    said = [unicodedata.normalize("NFKC", text) for text in (body.message, place and place.description or "")]
    if not await (await conn.execute(
            "select 1 from calls join party_members using (party_id) where call_id = %s and member_id = %s and invite_status = 'ACCEPTED'",
            (call_id, member_id))).fetchone():
        raise call_not_found()
    if not body.is_approved or not body.message or any(PRIVATE.search(text) for text in said):
        raise ApiError(400, "MESSAGE_NOT_APPROVED", "전달할 문구를 확인해 주세요.")

    await lock(conn, call_id)
    trip = await current(conn, call_id)
    ride = trip and await (await conn.execute(
        "select ride_id from trip_passengers join party_members using (participant_id)"
        " where trip_party_id = %s and member_id = %s and status = any(%s)", (trip.trip_party_id, member_id, list(WAITING)))).fetchone()
    if not ride:
        raise ApiError(409, "CONTACT_NOT_ALLOWED", "지금은 기사에게 연락할 수 없습니다.")
    await _end_fake_calls(conn)
    if await (await conn.execute(
            "select 1 from contact_attempts join meet_sessions using (session_id) join trip_passengers t using (ride_id)"
            " where t.trip_party_id = %s and contact_attempts.status in ('PENDING', 'APPROVED', 'CONNECTING', 'IN_CALL') limit 1",
            (trip.trip_party_id,))).fetchone():
        raise ApiError(409, "CONTACT_IN_PROGRESS", "이미 통화 중입니다.")

    session = await (await conn.execute("select session_id from meet_sessions where ride_id = %s and ended_at is null limit 1", ride)).fetchone()
    if not session:
        session = await (await conn.execute("insert into meet_sessions (ride_id, proposal_id, status) values (%s, %s, 'OPEN') returning session_id",
                                            (ride[0], trip.final_proposal_id))).fetchone()
    request_id = (await (await conn.execute(
        "insert into contact_attempts (session_id, attempt_no, purpose, channel, message, location_checked_at, confirmed_location, location_note,"
        " approved_at, status, ended_at)"
        " select %(session)s, coalesce(max(attempt_no), 0) + 1, %(purpose)s, 'AI_CALL', %(message)s,"
        " case when %(lat)s::float8 is not null then clock_timestamp() end,"
        " st_setsrid(st_makepoint(%(lng)s::float8, %(lat)s::float8), 4326)::geography, %(note)s, clock_timestamp(), %(status)s, case when %(status)s = 'FAILED' then clock_timestamp() end"
        " from contact_attempts where session_id = %(session)s returning request_id",
        {"session": session[0], "purpose": body.purpose, "message": body.message, "lat": place and place.lat, "lng": place and place.lng,
         "note": place and place.description, "status": "CONNECTING" if FAKE_CALL else "FAILED"})).fetchone())[0]
    return await _read(conn, member_id, request_id)
