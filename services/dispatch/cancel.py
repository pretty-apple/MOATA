"""출발 전 취소: 대기·제안 중인 신청 취소, 확정 뒤 한 일행의 이탈, 아무도 타지 않게 된 운행의 종료.

확정된 호출은 승객이 화면에서 본 trip_id를 함께 보내야 취소된다. 확정을 모르고 보낸 취소가 새 운행까지 취소하지 않게 한다.
시간을 정해 둔 예약은 수수료 청구까지 하는 시간 예약 취소(/customer/reservations)가 맡는다. 여기서는 거절한다.
shortcut: 수수료는 확인만 하고 청구하지 않는다. 청구와 이용 제한은 정산 쪽이 정해지면 붙인다.
shortcut: 기사 취소와 재배차, 남은 일행의 선택(P17)은 여기서 처리하지 않는다.
"""
import logging
from datetime import datetime
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from pydantic import ValidationError

from boarding.current import call_not_found
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.outbox import add_event
from dispatch import repository as repo
from dispatch.schemas import CancelIn
from fares.estimates import FareRule, has_cancel_fee
from matching import proposals

log = logging.getLogger("uvicorn.error")

STAYING = ("CONFIRMED", "BOARDED")


async def cancel_call(member_id: str, call_id: str, body: CancelIn, key: UUID, request_hash: str) -> dict:
    async with db.connection() as conn:
        return await once(conn, member_id, key, request_hash, lambda: _cancel(conn, member_id, call_id, body))


async def _cancel(conn: AsyncConnection, member_id: str, call_id: str, body: CancelIn) -> dict:
    """거절은 모두 오류로 낸다. 아무것도 바뀌지 않고 키도 남지 않아 다시 확인한 뒤 새로 보낼 수 있다."""
    await _check_right(conn, member_id, call_id)  # 취소할 수 없는 사람이 배차 전체와 다른 일행의 호출을 잠그지 않게 먼저 거른다
    await repo.lock(conn)
    # 함께 묶인 상대 호출까지 한 번에 ID 순으로 잠근다
    trip, parties = await lock_trip(conn, call_id)
    held = [c["call_id"] for c in await repo.rows(
        conn, "select call_id from calls where active_proposal_id = (select active_proposal_id from calls where call_id = %s)", call_id)]
    together = await repo.find_job_calls(conn, call_id)
    calls = await repo.load_calls(conn, list({call_id, *parties, *held, *together}))
    await _check_right(conn, member_id, call_id)  # 기다리는 사이 대표가 바뀌었을 수 있다
    call = calls[call_id]
    if call["scheduled_at"] is not None:
        raise ApiError(409, "RESERVATION_CANCELLATION_REQUIRED", "이 호출은 시간 예약입니다. 시간 예약 취소를 이용해 주세요.")
    _check(call, trip, body)
    fee = await _read_fee(conn, call, trip)
    if fee is None:
        raise ApiError(503, "CANCEL_FEE_UNAVAILABLE", "취소 수수료를 확인하지 못했습니다. 잠시 후 다시 시도해 주세요.")
    if fee != body.confirmed_fee_krw:
        raise ApiError(409, "CANCEL_FEE_CHANGED", "취소 수수료가 바뀌었습니다. 다시 확인해 주세요.")

    canceled = repo.Canceled(call_id, body.reason, body.detail, await repo.clock(conn))
    if call["status"] == "PROVISIONAL":
        await _leave_proposal(conn, call["active_proposal_id"], canceled)
    else:
        await repo.leave_job(conn, [i for i in together if i != call_id])  # 이 호출이 빠지면 답이 와도 쓸 수 없는 작업이다
        await repo.end_call(conn, call, canceled.at, canceled=canceled)
        await repo.bump(conn, call_id)
        if trip:
            await _leave_trip(conn, trip, calls, canceled)
    return {"call_id": call_id, "call_status": "CANCELED", "fee_krw": fee, "canceled_at": utc_z(canceled.at), "restricted_until": None}


async def _check_right(conn: AsyncConnection, member_id: str, call_id: str) -> None:
    """운행 중이면 그 운행의 현재 대표만, 아니면 일행 대표만 취소할 수 있다. 대표가 비었거나 여럿이면 아무도 고르지 않는다."""
    me = await repo.row(
        conn, "select m.participant_id,"
              " array(select y.current_rep_id from trip_parties y join trips t using (trip_id)"
              "   where y.call_id = c.call_id and y.left_at is null and t.status in ('ASSIGNED', 'IN_PROGRESS')) as trip_reps,"
              " array(select r.participant_id from party_members r"
              "   where r.party_id = c.party_id and r.role = 'REPRESENTATIVE' and r.invite_status = 'ACCEPTED') as party_reps"
              " from calls c join party_members m using (party_id)"
              " where c.call_id = %s and m.member_id = %s and m.invite_status = 'ACCEPTED'", call_id, member_id)
    if not me:
        raise call_not_found()
    # 운행의 대표가 비어 있어도 [None]이라 일행 대표로 넘어가지 않는다
    if (me["trip_reps"] or me["party_reps"]) != [me["participant_id"]]:
        raise _not_representative()


def _not_representative() -> ApiError:
    return ApiError(403, "NOT_CALL_REPRESENTATIVE", "일행 대표만 취소할 수 있습니다.")


def _check(call: dict, trip: dict | None, body: CancelIn) -> None:
    if trip and trip["status"] == "IN_PROGRESS" and call["status"] in STAYING:
        raise ApiError(409, "TRIP_ALREADY_STARTED", "이미 출발해 취소할 수 없습니다.")
    if call["status"] not in ("REQUESTED", "PROVISIONAL", "CONFIRMED"):
        raise ApiError(409, "CALL_NOT_CANCELABLE", "취소할 수 없는 호출입니다.")
    if call["status"] == "CONFIRMED" and (not trip or body.trip_id != trip["trip_id"]):
        raise ApiError(409, "CALL_ALREADY_CONFIRMED", "배차가 확정되었습니다. 배정된 차량을 확인해 주세요.")
    # 이미 끝난 운행을 보고 보냈으면 다시 찾는 중인 호출을 취소하지 않는다
    if call["status"] != "CONFIRMED" and body.trip_id is not None or body.state_version not in (None, call["state_version"]):
        raise ApiError(409, "STATE_VERSION_CONFLICT", "호출 상태가 바뀌었습니다. 다시 확인해 주세요.")


async def _read_fee(conn: AsyncConnection, call: dict, trip: dict | None) -> int | None:
    """지금 취소하면 붙는 수수료. 붙지 않는 취소면 요금 정책을 읽지 않고 0원이다. 붙는지나 금액을 알 수 없으면 None이다."""
    is_charged = has_cancel_fee(call["mode"], call["limits"] and call["limits"]["taxi_type"], is_reserved=False,
                                is_assigned=trip is not None, is_by_customer=True)
    if is_charged is False:
        return 0
    if is_charged is None:
        log.error("호출 %s의 택시 종류를 몰라 취소 수수료를 정할 수 없음", call["call_id"])
        return None
    policy = await repo.row(conn, "select fare_rule from fare_policies where policy_id = %s", call["policy_id"])
    try:
        return FareRule.model_validate(policy and policy["fare_rule"]).cancel_fee_krw
    except ValidationError:
        log.error("호출 %s의 요금 정책 %s를 읽을 수 없음", call["call_id"], call["policy_id"])
        return None


async def _leave_proposal(conn: AsyncConnection, proposal_id: str, canceled: repo.Canceled) -> None:
    """기사에게 넘기기 전의 동승 제안은 매칭이, 나머지는 배차가 닫는다. 상대 호출은 다시 찾는다."""
    p, now = await repo.load_current(conn, proposal_id)
    if p and repo.is_ours(p):
        is_closed = await repo.close_proposal(conn, p, proposals.CALL_CANCELED, now, canceled=canceled)
    else:
        is_closed = await proposals.cancel_pending(conn, proposal_id, canceled)
    if not is_closed or (await repo.row(conn, "select status from calls where call_id = %s", canceled.call_id))["status"] != "CANCELED":
        raise repo.DispatchLost(proposal_id)


async def lock_trip(conn: AsyncConnection, call_id: str) -> tuple[dict | None, dict[str, str]]:
    """이 호출의 끝나지 않은 운행과, 아직 빠지지 않은 일행의 {호출: 대표}. repo.lock을 얻고 부른다.

    운행 → 일행 → 호출(ID 순)로 모두 잠근다. 한 호출만 쥔 채 근무를 바꾸고 나서 상대 호출을 잠그면 순서가 뒤집힌다.
    """
    trip = await repo.row(conn, "select t.* from trips t join trip_parties y using (trip_id) where y.call_id = %s and y.left_at is null"
                                " and t.status in ('ASSIGNED', 'IN_PROGRESS') for update of t", call_id)
    parties = await _lock_parties(conn, trip["trip_id"]) if trip else {}
    await conn.execute("select 1 from calls where call_id = any(%s) order by call_id for update", (list(parties),))
    return trip, parties


async def _lock_parties(conn: AsyncConnection, trip_id: str) -> dict[str, str]:
    """아직 빠지지 않은 {호출: 대표}. 미탑승으로 끝난 호출도 들어 있다."""
    return {p["call_id"]: p["current_rep_id"] for p in await repo.rows(
        conn, "select call_id, current_rep_id from trip_parties where trip_id = %s and left_at is null order by call_id for update", trip_id)}


async def _leave_trip(conn: AsyncConnection, trip: dict, calls: dict[str, dict], canceled: repo.Canceled) -> None:
    trip_id = trip["trip_id"]
    await conn.execute("update trip_parties set left_at = %s where trip_id = %s and call_id = %s and left_at is null", (canceled.at, trip_id, canceled.call_id))
    await _note(conn, trip_id, "PARTY_CANCELED", canceled.reason, "CUSTOMER", canceled.at)
    others = [c for i, c in calls.items() if i != canceled.call_id]
    staying = [c["call_id"] for c in others if c["status"] in STAYING]
    if not staying:
        # 먼저 미탑승으로 끝난 일행이 있으면 모두 취소한 것이 아니다
        reason = "ALL_NO_SHOW" if others else "ALL_PARTIES_CANCELED"
        await _end_trip(conn, trip, {i: c["status"] for i, c in calls.items()}, reason, "CUSTOMER", canceled.at)
        return
    left = await repo.row(conn, "select count(*) as n from trip_passengers x join trip_parties y using (trip_party_id)"
                                " where y.trip_id = %s and y.left_at is null and x.status <> 'NO_SHOW'", trip_id)
    data = {"trip_id": trip_id, "trip_status": "ASSIGNED", "remaining_passenger_count": left["n"]}
    for scope, scope_id in [*(("CALL", i) for i in staying), ("SHIFT", trip["shift_id"])]:
        await repo.emit(conn, "group.party_canceled", scope, scope_id, data, trip_id, canceled.call_id)


async def end_absent_trip(conn: AsyncConnection, trip_id: str) -> bool:
    """남은 일행이 모두 미탑승으로 확인됐으면 운행을 끝낸다. 마감이 지났다는 것만으로 미탑승으로 보지 않는다.

    미탑승을 저장한 트랜잭션에서 부른다. lock_trip으로 운행과 모든 호출을, repo.lock_drivers로 기사를 먼저 잠가 두어야 한다.
    """
    trip = await repo.row(conn, "select * from trips where trip_id = %s and status = 'ASSIGNED' for update", trip_id)
    parties = trip and await _lock_parties(conn, trip_id)
    calls = {c["call_id"]: c["status"] for c in await repo.rows(
        conn, "select call_id, status from calls where call_id = any(%s) order by call_id for update", list(parties or ()))}
    if not calls or set(calls.values()) != {"NO_SHOW"}:
        return False
    await _end_trip(conn, trip, calls, "ALL_NO_SHOW", "DRIVER", await repo.clock(conn))
    return True


ABSENT = """
    select t.trip_id, min(y.call_id) as call_id
      from trips t join trip_parties y using (trip_id) join calls c using (call_id) left join trip_passengers x using (trip_party_id)
     where t.status = 'ASSIGNED' and y.left_at is null and (%(trip)s::text is null or t.trip_id = %(trip)s)
     group by t.trip_id having bool_and(c.status = 'NO_SHOW' and x.status is not distinct from 'NO_SHOW') order by t.trip_id"""


async def find_absent_trips(conn: AsyncConnection) -> list[dict]:
    """모두 미탑승인데 끝나지 않고 남은 운행. 운행을 끝내지 않던 이전 서버가 마지막 미탑승을 저장하면 생긴다."""
    async with conn.transaction():
        return await _absent(conn)


async def settle_absent_trip(conn: AsyncConnection, found: dict) -> bool:
    """남은 운행 하나를 끝낸다. 잠근 뒤 다시 확인하므로 그사이 끝났거나 바뀌었으면 아무것도 하지 않고 False다."""
    async with conn.transaction():
        await repo.lock(conn)
        trip, _ = await lock_trip(conn, found["call_id"])
        if not trip or trip["trip_id"] != found["trip_id"] or not await _absent(conn, trip["trip_id"]):
            return False
        await repo.lock_drivers(conn, [trip["shift_id"]])
        return await end_absent_trip(conn, trip["trip_id"])


async def _absent(conn: AsyncConnection, trip_id: str | None = None) -> list[dict]:
    async with conn.cursor(row_factory=dict_row) as cur:
        return await (await cur.execute(ABSENT, {"trip": trip_id})).fetchall()


async def _end_trip(conn: AsyncConnection, trip: dict, calls: dict[str, str], reason: str, actor: str, now: datetime) -> None:
    """출발하지 않은 운행을 취소로 끝낸다. calls는 알릴 {호출: 상태}다. 호출의 상태는 바꾸지 않는다."""
    trip_id, shift_id = trip["trip_id"], trip["shift_id"]
    if await repo.change(conn, "update trips set status = 'CANCELED', ended_at = %s, cancel_reason = %s, version = version + 1"
                               " where trip_id = %s and status = 'ASSIGNED'", now, reason, trip_id) != 1:
        raise repo.DispatchLost(trip_id)
    await _free_shift(conn, shift_id, now)
    await conn.execute("update reservations set status = 'RELEASED' where proposal_id = %s and status in ('RESERVED', 'OCCUPIED')", (trip["final_proposal_id"],))
    if reason == "ALL_NO_SHOW":  # 미탑승으로 끝난 호출은 end_call을 거치지 않고, 출발하지 않은 운행은 정산하지 않는다
        for call in await repo.rows(conn, "select c.party_id from trip_parties y join calls c using (call_id)"
                                          " where y.trip_id = %s and y.left_at is null and c.status = 'NO_SHOW' order by c.call_id", trip_id):
            await repo.return_benefits(conn, call["party_id"])
    await _note(conn, trip_id, "CANCELED", reason, actor, now)
    data = {"trip_id": trip_id, "reason": reason, "is_auto_rematching": False}
    for call_id, status in calls.items():
        await repo.emit(conn, "dispatch.canceled", "CALL", call_id, {**data, "call_status": status}, trip_id)
    await repo.emit(conn, "dispatch.canceled", "SHIFT", shift_id, data, trip_id)
    # 앱에는 가지 않는 내부 기록이다. trip.ended와 같은 방식으로 운행마다 한 번 남긴다
    await add_event(conn, "trip.canceled", "TRIP", trip_id, {"trip_id": trip_id, "status": "CANCELED", "ended_at": utc_z(now), "reason": reason},
                    dedupe_key=f"trip.canceled:{trip_id}")


async def _free_shift(conn: AsyncConnection, shift_id: str, now: datetime) -> None:
    """다시 영업 중으로 돌린다. 그사이 정지된 기사나 차량이면 영업을 끝내고, 이미 끝난 근무는 그대로 둔다.

    기사 → 근무 → 차량 순으로 잠근 뒤에 읽는다. 읽고 나서 정지되면 정지된 기사가 영업 중으로 남는다.
    """
    await repo.lock_drivers(conn, [shift_id])
    shift = await repo.row(conn, "select d.approval_status = 'APPROVED' and d.status = 'ACTIVE' and v.status = 'ACTIVE' as is_usable"
                                 " from shifts s join drivers d using (driver_id) join vehicles v using (vehicle_id) where s.shift_id = %s", shift_id)
    status, offline_at = ("ONLINE", None) if shift["is_usable"] else ("OFFLINE", now)
    await conn.execute("update shifts set duty_status = %s, offline_at = %s where shift_id = %s and duty_status = 'ASSIGNED'", (status, offline_at, shift_id))


async def _note(conn: AsyncConnection, trip_id: str, kind: str, reason: str, actor: str, at: datetime) -> None:
    await conn.execute("insert into trip_events (trip_id, event_type, reason, actor, occurred_at) values (%s, %s, %s, %s, %s)",
                       (trip_id, kind, reason, actor, at))
