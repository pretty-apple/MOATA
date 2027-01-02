"""예약 취소. 배차 전에는 무료, 기사가 정해진 뒤에는 취소 수수료를 받는다."""

from datetime import datetime
from uuid import UUID

from psycopg import AsyncConnection

from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from dispatch import repository as repo
from dispatch.cancel import limited_until, restrict
from fares.estimates import FareRule, cancel_fee
from fares.reservation_fees import save_cancel_fee
from payments.calls import release_benefits
from reservations.schemas import CancellationIn
from reservations.service import not_found

TRIP = """select t.trip_id, t.status, t.shift_id, t.final_proposal_id, y.trip_party_id,
      r.ride_id
    from trip_parties y join trips t using (trip_id)
    join trip_passengers r using (trip_party_id)
    where y.call_id = %s and y.left_at is null and r.participant_id = %s
    for update of t, y"""


async def cancel_reservation(
    member_id: str,
    reservation_id: str,
    body: CancellationIn,
    key: UUID,
    request_hash: str,
) -> dict:
    async def work():
        await repo.lock(conn)  # 배차가 기사를 정하는 일과 겹치지 않게 한 줄로 세운다
        call = await repo.row(
            conn,
            "select c.*, m.participant_id, k.taxi_type, p.fare_rule from calls c join"
            " party_members m using (party_id) join call_conditions k using (call_id)"
            " join fare_policies p using (policy_id) where c.reservation_id = %s and"
            " m.member_id = %s and m.role = 'REPRESENTATIVE' for update of c",
            reservation_id,
            member_id,
        )
        if not call:
            raise not_found()
        if call["status"] == "CANCELED":  # 다시 눌러도 수수료는 한 번이다
            return await _read_canceled(conn, member_id, call)
        if call["status"] == "UNMATCHED":
            raise ApiError(409, "RESERVATION_ALREADY_ENDED", "이미 끝난 예약입니다.")
        trip = await repo.row(conn, TRIP, call["call_id"], call["participant_id"])
        if call["status"] in ("BOARDED", "COMPLETED", "NO_SHOW") or (
            trip and trip["status"] != "ASSIGNED"
        ):
            raise ApiError(
                409, "TRIP_ALREADY_STARTED", "출발한 뒤에는 취소할 수 없습니다."
            )
        fee = trip and cancel_fee(
            FareRule.model_validate(call["fare_rule"]),
            call["mode"],
            call["taxi_type"],
            is_reserved=True,
            is_assigned=True,
            is_by_customer=True,
        )
        fee = fee or 0
        if fee != body.confirmed_fee_krw:
            raise ApiError(
                409,
                "CANCEL_FEE_CHANGED",
                "취소 수수료가 바뀌었습니다. 다시 확인해 주세요.",
            )
        # 접수는 이 줄을 for update로 잠그고 제한을 본다. 취소 시각은 잠근 뒤에 읽는다.
        # for update로 잠그면 회원을 참조하며 운행을 기다리는 신고와 서로 기다린다
        if trip:
            await conn.execute(
                "select 1 from members where member_id = %s for share", (member_id,)
            )
        now = await repo.clock(conn)
        # 배차 전이면 새로 막지 않고, 이미 막혀 있으면 그 시각을 준다
        until = await restrict(
            conn, member_id, call["call_id"], trip and trip["trip_id"], now
        )
        if call["active_proposal_id"]:
            await _drop_proposal(conn, call["active_proposal_id"], now)
        await _cancel_call(conn, call, body.reason, now)
        if trip:
            await _cancel_trip(conn, trip, body.reason, now)
            if fee:
                await save_cancel_fee(
                    conn,
                    trip_party_id=trip["trip_party_id"],
                    ride_id=trip["ride_id"],
                    policy_id=call["policy_id"],
                    fee=fee,
                    canceled_at=now,
                )
        return _to_canceled(reservation_id, fee, now, until)

    async with db.connection() as conn:
        return await once(conn, member_id, key, request_hash, work)


def _to_canceled(
    reservation_id: str, fee: int, at: datetime, until: datetime | None
) -> dict:
    """restricted_until은 당일 취소가 많아 새 호출과 예약이 막혔을 때 풀리는 시각이다."""
    return {
        "reservation_id": reservation_id,
        "call_status": "CANCELED",
        "fee_krw": fee,
        "canceled_at": utc_z(at),
        "restricted_until": until and utc_z(until),
    }


async def _read_canceled(conn: AsyncConnection, member_id: str, call: dict) -> dict:
    saved = await repo.row(
        conn,
        "select (select occurred_at from call_events where call_id = %s and"
        " after_status = 'CANCELED' order by occurred_at desc limit 1) as canceled_at,"
        " (select coalesce(sum(s.cancel_fee), 0)::int from order_shares s join orders"
        " using (order_id) join trip_parties using (trip_party_id) where call_id = %s)"
        " as fee",
        call["call_id"],
        call["call_id"],
    )
    return _to_canceled(
        call["reservation_id"],
        saved["fee"],
        saved["canceled_at"] or call["requested_at"],
        await limited_until(conn, member_id, await repo.clock(conn)),
    )


async def _drop_proposal(conn: AsyncConnection, proposal_id: str, now: datetime) -> None:
    """기사를 찾는 중이면 잡아 둔 칸과 기사 요청을 푼다."""
    proposal = await repo.load_proposal(conn, proposal_id)
    if not proposal or not await repo.close_proposal(
        conn, proposal, "CALL_CANCELED", now
    ):
        raise repo.DispatchLost(proposal_id)


async def _cancel_call(
    conn: AsyncConnection, call: dict, reason: str, now: datetime
) -> None:
    # 제안을 풀면 호출이 REQUESTED(기한이 지났으면 UNMATCHED)로 돌아와 있다
    before = await repo.row(
        conn, "select status from calls where call_id = %s", call["call_id"]
    )
    await conn.execute(
        "update calls set status = 'CANCELED', dispatch_job_id = null,"
        " dispatch_generation = dispatch_generation + 1 where call_id = %s",
        (call["call_id"],),
    )
    await repo.note_call(
        conn, call["call_id"], before["status"], "CANCELED", reason, "CUSTOMER", now
    )
    await release_benefits(conn, call["participant_id"])
    await repo.emit(
        conn,
        "call.canceled",
        "CALL",
        call["call_id"],
        {
            "call_id": call["call_id"],
            "call_status": "CANCELED",
            "canceled_at": utc_z(now),
        },
        call["call_id"],
    )


async def _cancel_trip(
    conn: AsyncConnection, trip: dict, reason: str, now: datetime
) -> None:
    """기사를 다시 배차받을 수 있게 하고 칸을 비운다. 단독 예약이라 다른 일행은 없다."""
    await conn.execute(
        "update trips set status = 'CANCELED', ended_at = %s, cancel_reason = %s where"
        " trip_id = %s",
        (now, reason, trip["trip_id"]),
    )
    await conn.execute(
        "update trip_parties set left_at = %s where trip_party_id = %s",
        (now, trip["trip_party_id"]),
    )
    await conn.execute(
        "update shifts set duty_status = 'ONLINE' where shift_id = %s and duty_status"
        " = 'ASSIGNED'",
        (trip["shift_id"],),
    )
    await conn.execute(
        "update reservations set status = 'RELEASED' where proposal_id = %s",
        (trip["final_proposal_id"],),
    )
    await conn.execute(
        "delete from dispatch_member_holds where proposal_id = %s",
        (trip["final_proposal_id"],),
    )
    await conn.execute(
        "insert into trip_events (trip_id, event_type, reason, occurred_at, actor)"
        " values (%s, 'CANCELED', %s, %s, 'CUSTOMER')",
        (trip["trip_id"], reason, now),
    )
    await repo.emit(
        conn,
        "trip.canceled",
        "SHIFT",
        trip["shift_id"],
        {
            "trip_id": trip["trip_id"],
            "status": "CANCELED",
            "canceled_at": utc_z(now),
        },
        trip["trip_id"],
    )
