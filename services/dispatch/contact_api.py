"""승객의 도착 연락(P4)과 기사 메시지(P12·P13). 팀 노션 명세를 확정하기 전의 로컬 형식이다."""
from datetime import datetime
from typing import Any, Literal, Self

from fastapi import APIRouter, Request
from psycopg import AsyncConnection
from pydantic import AwareDatetime, BaseModel, model_validator

from boarding.current import WAITING, call_not_found, current, invalid, lock
from boarding.privacy import has_contact
from boarding.schemas import MessageIn
from core.auth import Customer
from core.db import db
from core.http import ApiError, ok, text, utc_z
from core.idempotency import IdempotencyKey, fingerprint, once
from core.outbox import add_event
from dispatch import repository as repo

router = APIRouter(prefix="/api/v1/customer")
MESSAGE = "message_id, sender_type, body, status, sent_at"


class ArrivalIn(BaseModel):
    type: Literal["ASK", "REPLY"]
    expected_arrival_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def time_only_on_reply(self) -> Self:
        if (self.type == "REPLY") != (self.expected_arrival_at is not None):
            raise ValueError("도착 시각은 답에만 넣는다")
        return self


async def _ride(conn: AsyncConnection, member_id: str, call_id: str) -> tuple[str, Any]:
    """(본인 참여자 ID, 지금 배정)"""
    me = await repo.row(
        conn, "select m.participant_id from calls c join party_members m using (party_id)"
        " where c.call_id = %s and m.member_id = %s and m.invite_status = 'ACCEPTED'", call_id, member_id)
    if not me:
        if await repo.row(conn, "select 1 from calls where call_id = %s", call_id):
            raise ApiError(403, "NOT_CALL_MEMBER", "이 호출의 일행만 할 수 있습니다.")
        raise call_not_found()
    trip = await current(conn, call_id)
    if not trip:
        raise ApiError(409, "ASSIGNMENT_NOT_READY", "확정된 배차가 없습니다.")
    if not await repo.row(conn, "select 1 from trip_passengers where trip_party_id = %s and participant_id = %s and status = any(%s)",
                          trip.trip_party_id, me["participant_id"], list(WAITING)):
        raise ApiError(409, "CONTACT_NOT_ALLOWED", "지금은 연락할 수 없습니다.")
    return me["participant_id"], trip


def _message(row: dict) -> dict:
    return {**row, "sent_at": utc_z(row["sent_at"])}


@router.get("/calls/{call_id}/messages")
async def read_messages(request: Request, user: Customer, call_id: str, after: text(50) | None = None):
    async with db.connection() as conn, conn.transaction():
        _, trip = await _ride(conn, user, call_id)
        since = None
        if after is not None:
            since = await repo.row(conn, "select sent_at from messages where message_id = %s and call_id = %s and trip_id = %s",
                                   after, call_id, trip.trip_id)
            if not since:
                raise invalid()
        at = since and since["sent_at"]
        found = await repo.rows(
            conn, f"select {MESSAGE} from messages where call_id = %s and trip_id = %s"
            " and (%s::timestamptz is null or (sent_at, message_id) > (%s, %s)) order by sent_at, message_id",
            call_id, trip.trip_id, at, at, after)
    return ok(request, {"items": [_message(m) for m in found]}, "메시지 조회를 완료했습니다.")


@router.post("/calls/{call_id}/messages", status_code=201)
async def send_message(request: Request, user: Customer, call_id: str, key: IdempotencyKey, body: MessageIn):
    if has_contact(body.body):
        raise invalid()
    async with db.connection() as conn:
        async def work():
            await _ride(conn, user, call_id)
            await lock(conn, call_id)
            participant_id, trip = await _ride(conn, user, call_id)
            message = _message(await repo.row(
                conn, "insert into messages (trip_id, call_id, participant_id, sender_type, body, sent_at)"
                f" values (%s, %s, %s, 'CUSTOMER', %s, clock_timestamp()) returning {MESSAGE}",
                trip.trip_id, call_id, participant_id, body.body))
            # 배정 기사에게만 알린다. 본문은 싣지 않는다
            await add_event(conn, "message.received", "SHIFT", trip.shift_id, {"trip_id": trip.trip_id, "call_id": call_id, "message_id": message["message_id"]})
            return ok(request, message, "메시지 보내기를 완료했습니다.")
        return await once(conn, user, key, await fingerprint(request), work)


@router.post("/calls/{call_id}/arrival-updates", status_code=201)
async def send_arrival(request: Request, user: Customer, call_id: str, key: IdempotencyKey, body: ArrivalIn):
    """동승하는 다른 일행에게 도착 시각을 묻거나 답한다. 위치 보고나 체크인이 아니다."""
    async with db.connection() as conn:
        async def work():
            await _ride(conn, user, call_id)
            await lock(conn, call_id)
            participant_id, trip = await _ride(conn, user, call_id)
            others = [r["call_id"] for r in await repo.rows(
                conn, "select y.call_id from trip_parties y join calls c using (call_id) where y.trip_id = %s and y.left_at is null"
                " and y.call_id <> %s and c.status = 'CONFIRMED' and exists (select 1 from trip_passengers x where x.trip_party_id ="
                " y.trip_party_id and x.status = any(%s)) order by y.call_id", trip.trip_id, call_id, list(WAITING))]
            if not others:
                raise ApiError(409, "NO_OTHER_PARTY", "함께 타는 다른 일행이 없습니다.")
            if body.type == "REPLY" and not await repo.row(
                    conn, "select 1 from arrival_updates where trip_id = %s and call_id = any(%s) and type = 'ASK' limit 1", trip.trip_id, others):
                raise ApiError(409, "NO_ARRIVAL_QUESTION", "답할 질문이 없습니다.")
            if body.expected_arrival_at and body.expected_arrival_at <= await repo.clock(conn):
                raise invalid()
            row = await repo.row(
                conn, "insert into arrival_updates (trip_id, call_id, participant_id, type, expected_arrival_at, sent_at)"
                " values (%s, %s, %s, %s, %s, clock_timestamp()) returning arrival_update_id, type, expected_arrival_at, sent_at",
                trip.trip_id, call_id, participant_id, body.type, body.expected_arrival_at)
            expected: datetime | None = row["expected_arrival_at"]
            data = {**row, "expected_arrival_at": expected and utc_z(expected), "sent_at": utc_z(row["sent_at"])}
            for other in others:  # 상대 일행에게만 알린다
                await add_event(conn, "message.received", "CALL", other,  # kind가 있으면 '기사님 메시지' 푸시를 만들지 않는다
                                {"kind": "ARRIVAL", "trip_id": trip.trip_id, "call_id": other,
                                 **{k: data[k] for k in ("arrival_update_id", "type", "expected_arrival_at", "sent_at")}})
            return ok(request, data, "도착 연락을 보냈습니다.")
        return await once(conn, user, key, await fingerprint(request), work)
