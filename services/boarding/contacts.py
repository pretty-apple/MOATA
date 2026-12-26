import asyncio
import logging
from base64 import b64encode
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import namedtuple_row

from boarding import voice, words
from boarding.current import WAITING, call_not_found, current, driver_trip, invalid, lock
from boarding.privacy import has_contact
from boarding.schemas import ContactIn
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.outbox import add_event
from core.redis import forget, r

log = logging.getLogger("uvicorn.error")

ANSWER_SECONDS, AI_SECONDS, LATE_SECONDS = 120, 25, 30
TALK_SECONDS = 30
HERE = {"AT_PICKUP": ("기사님이 승차 지점에 있다고 했어요.", None), "ON_THE_WAY": ("기사님이 가는 중이라고 했어요.", None)}
CHOICES = {
    "ASK_TO_WAIT": {"WAIT": ("기사님이 기다리겠다고 했어요.", True), "CANNOT_WAIT": ("기사님이 기다리기 어렵다고 했어요.", False)},
    "FIND_VEHICLE": HERE, "ROAD_BLOCKED": HERE}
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
    if has_contact(body):
        raise invalid()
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


def _contact_not_found() -> ApiError:
    return ApiError(404, "CONTACT_REQUEST_NOT_FOUND", "연락 요청을 찾을 수 없습니다.")


def _contact_ended() -> ApiError:
    return ApiError(409, "CONTACT_ALREADY_ENDED", "이미 끝난 질문입니다.")


async def _end_unanswered(conn: AsyncConnection, where: str, value: str) -> None:
    await conn.execute(
        "update contact_attempts set status = 'NO_ANSWER', ended_at = clock_timestamp() where status in ('CONNECTING', 'IN_CALL')"
        f" and coalesce(sent_at, approved_at) < clock_timestamp() - make_interval(secs => %s) and {where}",
        (ANSWER_SECONDS + LATE_SECONDS, value))


async def read_contact(member_id: str, request_id: str) -> dict:
    async with db.connection() as conn:
        await _end_unanswered(conn, "request_id = %s", request_id)
        found = await _read(conn, member_id, request_id)
    if not found:
        raise _contact_not_found()
    return found


async def request_contact(member_id: str, call_id: str, body: ContactIn, key: UUID, request_hash: str) -> dict:
    async with db.connection() as conn:
        return await once(conn, member_id, key, request_hash, lambda: _request_contact(conn, member_id, call_id, body))


async def _request_contact(conn: AsyncConnection, member_id: str, call_id: str, body: ContactIn) -> dict:
    place = body.confirmed_location
    if not await (await conn.execute(
            "select 1 from calls join party_members using (party_id) where call_id = %s and member_id = %s and invite_status = 'ACCEPTED'",
            (call_id, member_id))).fetchone():
        raise call_not_found()
    if not body.is_approved or not body.message or has_contact(body.message) or has_contact(place and place.description):
        raise ApiError(400, "MESSAGE_NOT_APPROVED", "전달할 문구를 확인해 주세요.")

    await lock(conn, call_id)
    trip = await current(conn, call_id)
    ride = trip and await (await conn.execute(
        "select ride_id from trip_passengers join party_members using (participant_id)"
        " where trip_party_id = %s and member_id = %s and status = any(%s)", (trip.trip_party_id, member_id, list(WAITING)))).fetchone()
    if not ride:
        raise ApiError(409, "CONTACT_NOT_ALLOWED", "지금은 기사에게 연락할 수 없습니다.")
    await _end_unanswered(conn, "session_id in (select session_id from meet_sessions join trip_passengers using (ride_id)"
                                " where trip_party_id = %s)", trip.trip_party_id)
    if await (await conn.execute(
            "select 1 from contact_attempts join meet_sessions using (session_id) join trip_passengers t using (ride_id)"
            " where t.trip_party_id = %s and t.status = any(%s)"
            " and contact_attempts.status in ('PENDING', 'APPROVED', 'CONNECTING', 'IN_CALL') limit 1",
            (trip.trip_party_id, list(WAITING)))).fetchone():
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
         "note": place and place.description, "status": "CONNECTING" if voice.is_on() else "FAILED"})).fetchone())[0]
    if voice.is_on():
        await add_event(conn, "contact.updated", "SHIFT", trip.shift_id, {"call_id": call_id, "request_id": request_id})
    return await _read(conn, member_id, request_id)


ASKED = ("select a.request_id, a.purpose, a.message, a.status, a.result, a.follow_up_question, a.session_id, a.attempt_no, p.call_id, t.trip_party_id,"
         " case when a.status = 'IN_CALL' then 2 else 1 end as turn,"
         " (select p2.call_id from contact_attempts a2 join meet_sessions m2 using (session_id) join trip_passengers t2 using (ride_id)"
         " join trip_parties p2 using (trip_party_id) where p2.trip_id = p.trip_id and a2.status in ('COMPLETED', 'NO_ANSWER')"
         " order by a2.ended_at desc limit 1) as last_call_id,"
         f" a.status in ('CONNECTING', 'IN_CALL') and t.status in {WAITING} as is_open,"
         " st_y(a.confirmed_location::geometry) as lat, st_x(a.confirmed_location::geometry) as lng, st_distance(a.confirmed_location, z.location) as meters,"
         f" coalesce(a.sent_at, a.approved_at) + interval '{ANSWER_SECONDS} seconds' as expires_at,"
         f" coalesce(a.sent_at, a.approved_at) + interval '{ANSWER_SECONDS} seconds' <= clock_timestamp() as is_late"
         " from contact_attempts a join meet_sessions using (session_id) join trip_passengers t using (ride_id)"
         " join trip_parties p using (trip_party_id) join trips on trips.trip_id = p.trip_id join shifts s on s.shift_id = trips.shift_id"
         " join calls c on c.call_id = p.call_id left join reservations r on r.proposal_id = trips.final_proposal_id"
         " left join bays b on b.bay_id = r.bay_id left join zones z on z.zone_id = b.zone_id")


async def _open_questions(conn: AsyncConnection, where: str, value: str) -> dict:
    cur = conn.cursor(row_factory=namedtuple_row)
    await cur.execute(f"{ASKED} where {where} and a.status in ('CONNECTING', 'IN_CALL') order by a.approved_at", (value,))
    return {"items": [
        {"request_id": q.request_id, "call_id": q.call_id, "purpose": q.purpose, "message": q.message, "turn": q.turn,
         "follow_up_question": q.follow_up_question, "location": None if q.lat is None else {"lat": q.lat, "lng": q.lng},
         "location_message": words.where(q.meters), "speech_text": words.question(q), "expires_at": utc_z(q.expires_at)}
        for q in await cur.fetchall() if q.is_open and not q.is_late]}


async def read_questions(driver_id: str, call_id: str) -> dict:
    async with db.connection() as conn:
        trip = await driver_trip(conn, driver_id, call_id)
        return await _open_questions(conn, "t.trip_party_id = %s", trip.trip_party_id)


async def read_all_questions(driver_id: str) -> dict:
    async with db.connection() as conn:
        return await _open_questions(
            conn, "s.driver_id = %s and p.left_at is null and trips.status in ('ASSIGNED', 'IN_PROGRESS')"
                  " and c.status in ('CONFIRMED', 'BOARDED', 'NO_SHOW')", driver_id)


async def _own(conn: AsyncConnection, driver_id: str, request_id: str) -> Any:
    cur = conn.cursor(row_factory=namedtuple_row)
    question = await (await cur.execute(f"{ASKED} where a.request_id = %s", (request_id,))).fetchone()
    trip = question and await driver_trip(conn, driver_id, question.call_id)
    if not question or trip.trip_party_id != question.trip_party_id:
        raise _contact_not_found()
    return question


async def _question(conn: AsyncConnection, driver_id: str, request_id: str, turn: int) -> Any:
    question = await _own(conn, driver_id, request_id)
    if not question.is_open or question.turn != turn:
        raise _contact_ended()
    return question


async def read_speech(driver_id: str, request_id: str, who: str) -> dict:
    async with db.connection() as conn:
        asked = await _own(conn, driver_id, request_id)
    if asked.is_open and not asked.is_late:
        said = words.question(asked)
    elif asked.status in ("COMPLETED", "NO_ANSWER"):
        said = words.told(asked.result)
    else:
        raise _contact_ended()
    try:
        return {"audio": b64encode(await asyncio.to_thread(voice.speak, said, who)).decode()}
    except Exception as e:
        log.warning("AI 목소리 만들기 실패: %s", type(e).__name__)
        raise ApiError(503, "SPEECH_UNAVAILABLE", "음성을 만들지 못했습니다.") from None


async def _earlier(conn: AsyncConnection, question: Any) -> list[dict]:
    rows = await (await conn.execute(
        "select message, result from contact_attempts where session_id = %s and attempt_no < %s and status = 'COMPLETED'"
        " order by attempt_no desc limit 3", (question.session_id, question.attempt_no))).fetchall()
    return [{"승객": message, "기사": result} for message, result in reversed(rows)]


async def answer_live(driver_id: str, request_id: str, turn: int, pieces: AsyncIterator[bytes], sample_rate: int,
                      confirm: Callable[[], Awaitable[None]] | None = None) -> dict:
    key = f"voice:live:{driver_id}"
    if not await r.set(key, 1, nx=True, ex=TALK_SECONDS + 10):
        raise ApiError(409, "ANSWER_IN_PROGRESS", "앞에 보낸 답을 처리하고 있습니다.")
    try:
        async with db.connection() as conn:
            question = await _question(conn, driver_id, request_id, turn)
        if question.is_late:
            raise _contact_ended()
        async with asyncio.timeout(TALK_SECONDS):
            heard = await voice.hear(voice.Ear(pieces, sample_rate) if confirm else pieces, sample_rate)
            if confirm:
                await confirm()
    except TimeoutError:
        raise voice.Unavailable() from None
    finally:
        await forget(key)
    return await answer(driver_id, request_id, turn, heard=heard)


async def answer(driver_id: str, request_id: str, turn: int, choice: str | None = None, audio: bytes | None = None,
                 sample_rate: int = 0, heard: str | None = None) -> dict:
    key = f"voice:{request_id}:{driver_id}"
    if not await r.set(key, 1, nx=True, ex=40):
        raise ApiError(409, "ANSWER_IN_PROGRESS", "앞에 보낸 답을 처리하고 있습니다.")
    try:
        async with db.connection() as conn:
            question = await _question(conn, driver_id, request_id, turn)
            before = await _earlier(conn, question)
        if question.is_late and heard is None:
            raise _contact_ended()
        if choice is None:
            try:
                async with asyncio.timeout(AI_SECONDS):
                    if audio is not None:
                        heard = await voice.hear(voice.cut(audio, sample_rate), sample_rate)
                    said = await voice.summarize(heard, question.purpose, question.message, question.follow_up_question, before)
            except TimeoutError:
                raise voice.Unavailable() from None
        elif choice in CHOICES[question.purpose]:
            summary, is_wait_accepted = CHOICES[question.purpose][choice]
            said = voice.Answer(is_clear=True, summary=summary, is_wait_accepted=is_wait_accepted)
        else:
            raise invalid()
        async with db.connection() as conn:
            await lock(conn, question.call_id)
            await _question(conn, driver_id, request_id, turn)
            return await _save_answer(conn, question.call_id, request_id, turn, said)
    finally:
        await forget(key)


async def _save_answer(conn: AsyncConnection, call_id: str, request_id: str, turn: int, said: voice.Answer) -> dict:
    status, summary, is_wait_accepted, follow_up = "COMPLETED", said.summary, said.is_wait_accepted, None
    if any(has_contact(part) for part in (said.heard, said.summary, said.follow_up_question)):
        summary, is_wait_accepted = words.HIDDEN, None
    elif not said.is_clear or not summary:
        if turn == 1:
            status, summary, follow_up = "IN_CALL", None, said.follow_up_question or "조금 더 자세히 말씀해 주시겠어요?"
        elif said.heard:
            summary = "기사님의 답을 정확히 알아듣지 못했어요."
        else:
            status, summary = "NO_ANSWER", None
        is_wait_accepted = None
    saved = await conn.execute(
        "update contact_attempts set status = %(status)s, result = %(summary)s, is_wait_accepted = %(accepted)s,"
        " follow_up_question = coalesce(%(follow_up)s, follow_up_question),"
        " sent_at = case when %(status)s = 'IN_CALL' then clock_timestamp() else sent_at end,"
        " ended_at = case when %(status)s <> 'IN_CALL' then clock_timestamp() end where request_id = %(id)s and status in ('CONNECTING', 'IN_CALL')",
        {"status": status, "summary": summary, "accepted": is_wait_accepted, "follow_up": follow_up, "id": request_id})
    if not saved.rowcount:
        raise _contact_ended()
    await add_event(conn, "contact.updated", "CONTACT", request_id, {"call_id": call_id, "request_id": request_id})
    return {"request_id": request_id, "status": status, "summary": summary, "follow_up_question": follow_up,
            "speech_text": None if status == "IN_CALL" else words.told(summary)}
