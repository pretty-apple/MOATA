"""출발 전 취소: 대기·제안 중인 신청 취소, 확정 뒤 한 일행의 이탈, 아무도 타지 않게 된 운행의 종료.

확정된 호출은 승객이 화면에서 본 trip_id를 함께 보내야 취소된다. 확정을 모르고 보낸 취소가 새 운행까지 취소하지 않게 한다.
시간을 정해 둔 예약은 수수료 청구까지 하는 시간 예약 취소(/customer/reservations)가 맡는다. 여기서는 거절한다.
CALL_CANCEL_FEE=1일 때만 즉시 호출의 자진 취소에 1분 무료와 기사 지각 면제를 적용하고 취소한 대표에게 청구한다.
당일 자진 취소가 정한 횟수에 이르면 취소와 같은 트랜잭션에 sanctions의 AUTO 제한을 남긴다(CAN-05). 접수와 예약은 그 표를 보고 막는다.
shortcut: 기사 취소 뒤 기존 조를 다시 묶는 재배차(Q10)와 남은 일행의 선택(P17)은 여기서 처리하지 않는다.
"""
import logging
import os
from datetime import datetime, timedelta
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from pydantic import ValidationError

from boarding.current import call_not_found
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.outbox import add_event
from dispatch import cancel_rules, group_rematch, presence, reregistration, service
from dispatch import repository as repo
from dispatch.schemas import CancelIn
from fares.estimates import FareRule, has_cancel_fee
from fares.reservation_fees import save_cancel_fee
from matching import proposals

log = logging.getLogger("uvicorn.error")

STAYING = ("CONFIRMED", "BOARDED")
EXEMPT_EVENTS = ("PICKUP_CHANGE_FAILED", "DRIVER_LATE")


def _fee_enabled() -> bool:
    return os.getenv("CALL_CANCEL_FEE") == "1"


async def cancel_call(member_id: str, call_id: str, body: CancelIn, key: UUID, request_hash: str,
                      started: float | None = None) -> dict:
    async with db.connection() as conn:
        # 같은 키나 배차 잠금을 기다린 시간은 수수료에 넣지 않는다.
        received_at = await service._received_at(conn, started) if _fee_enabled() else None
        return await once(conn, member_id, key, request_hash, lambda: _cancel(conn, member_id, call_id, body, received_at=received_at))


async def _cancel(conn: AsyncConnection, member_id: str, call_id: str, body: CancelIn, is_free: bool = False,
                  received_at: tuple[datetime, datetime] | None = None) -> dict:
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
    _check(call, trip, body)
    fee, reason, _ = await _read_fee(conn, call, trip, received_at, is_free)
    if fee != body.confirmed_fee_krw:
        raise ApiError(409, "CANCEL_FEE_CHANGED", "취소 수수료가 바뀌었습니다. 다시 확인해 주세요.")

    canceled = repo.Canceled(call_id, body.reason, body.detail, await repo.clock(conn))
    if reason in EXEMPT_EVENTS:
        await _note(conn, trip["trip_id"], reason, call_id, "CUSTOMER", canceled.at)
    trip_id = trip["trip_id"] if trip and call["status"] == "CONFIRMED" else None
    until = await restrict(conn, member_id, call_id, trip_id, canceled.at, checked_at=received_at and received_at[1])
    if received_at is not None and fee > 0:
        ride = await repo.row(conn, "select trip_party_id, ride_id from trip_parties join trip_passengers using (trip_party_id)"
                                    " where trip_id = %s and call_id = %s and participant_id = %s",
                              trip["trip_id"], call_id, parties[call_id])
        if not ride:
            raise repo.DispatchLost(call_id)
        await save_cancel_fee(conn, trip_party_id=ride["trip_party_id"], ride_id=ride["ride_id"],
                              policy_id=call["policy_id"], fee=fee, canceled_at=canceled.at)
    if call["status"] == "PROVISIONAL":
        await _leave_proposal(conn, call["active_proposal_id"], canceled)
    else:
        await repo.leave_job(conn, [i for i in together if i != call_id])  # 이 호출이 빠지면 답이 와도 쓸 수 없는 작업이다
        await repo.end_call(conn, call, canceled.at, canceled=canceled)
        await repo.bump(conn, call_id)
        if trip:
            await _leave_trip(conn, trip, calls, canceled)
    return {"call_id": call_id, "call_status": "CANCELED", "fee_krw": fee, "canceled_at": utc_z(canceled.at),
            "restricted_until": until and utc_z(until)}


async def cancel_by_driver(driver_id: str, trip_id: str, body, key: UUID, request_hash: str) -> dict:
    async with db.connection() as conn:
        return await once(conn, driver_id, key, request_hash, lambda: _cancel_trip(conn, driver_id, trip_id, body))


async def _cancel_trip(conn: AsyncConnection, driver_id: str, trip_id: str, body) -> dict:
    """출발 전 기사 취소. 고장이 아니면 대기 한도가 남은 호출은 REQUESTED로 되돌리고, 지난 호출은 UNMATCHED로 끝낸다."""
    owner = "select s.driver_id from trips t join shifts s using (shift_id) where t.trip_id = %s"
    found = await repo.row(conn, owner, trip_id)
    if not found:
        raise ApiError(404, "TRIP_NOT_FOUND", "운행을 찾을 수 없습니다.")
    if found["driver_id"] != driver_id:
        raise ApiError(403, "NOT_ASSIGNED_DRIVER", "본인 운행만 취소할 수 있습니다.")
    await repo.lock(conn)
    trip = await repo.row(conn, "select * from trips where trip_id = %s for update", trip_id)
    parties = await _lock_parties(conn, trip_id)
    calls = await repo.load_calls(conn, list(parties))
    shift = await repo.row(conn, "select driver_id, state_version from shifts where shift_id = %s", trip["shift_id"])
    boarded = await repo.row(conn, "select count(*) as n from trip_passengers x join trip_parties y using (trip_party_id)"
                                   " where y.trip_id = %s and x.status in ('BOARDED', 'ALIGHTED')", trip_id)
    verdict = cancel_rules.driver_cancel({**trip, **shift, "boarded_count": boarded["n"]}, driver_id, body.state_version, body.reason, True)
    if error := verdict["error"]:
        raise ApiError(409, error, "지금은 취소할 수 없습니다. 운행 상태를 다시 확인해 주세요.")

    now = await repo.clock(conn)
    reason = "DRIVER_CANCELED" if verdict["can_rematch"] else cancel_rules.BREAKDOWN
    statuses = {}
    for call_id, call in calls.items():
        if call["status"] != "CONFIRMED":
            statuses[call_id] = call["status"]
            continue
        statuses[call_id] = await repo.end_call(conn, call, now, reason, "DRIVER") if verdict["can_rematch"] else await _end_unmatched(conn, call, now)
        await repo.bump(conn, call_id)
        if statuses[call_id] == "UNMATCHED" and call["wait_limit_at"]:
            await repo.tell_unmatched(conn, call)
    await conn.execute("update trip_parties set left_at = %s where trip_id = %s and left_at is null", (now, trip_id))
    await conn.execute("update trips set reason_detail = %s where trip_id = %s", (body.detail, trip_id))
    await _note(conn, trip_id, "DRIVER_CANCEL_REASON", body.reason, "DRIVER", now)
    await _end_trip(conn, trip, statuses, reason, "DRIVER", now)
    if verdict["can_rematch"] and len(calls) == 2:  # 해제 직후 세대는 지금만 알 수 있다
        await group_rematch.record_release(conn, trip["final_proposal_id"], list(calls))
    if not verdict["can_rematch"]:
        await conn.execute("update shifts set duty_status = 'OFFLINE', offline_at = %s where shift_id = %s and offline_at is null",
                           (now, trip["shift_id"]))
    await presence.clear_presence(conn, trip["shift_id"], now)
    duty = await repo.row(conn, "select duty_status from shifts where shift_id = %s", trip["shift_id"])
    return {"trip_id": trip_id, "status": "CANCELED", "duty_status": duty["duty_status"], "reason": body.reason,
            "canceled_at": utc_z(now), "is_auto_rematching": False,
            "calls": [{"call_id": i, "call_status": s} for i, s in statuses.items()]}


async def _end_unmatched(conn: AsyncConnection, call: dict, now: datetime) -> str:
    """차량 고장은 다시 찾지 않고 요금 없이 끝낸다."""
    if await repo.change(conn, "update calls set status = 'UNMATCHED', dispatch_generation = dispatch_generation + 1"
                               " where call_id = %s and status = %s", call["call_id"], call["status"]) != 1:
        raise repo.DispatchLost(call["call_id"])
    await repo.note_call(conn, call["call_id"], call["status"], "UNMATCHED", cancel_rules.BREAKDOWN, "DRIVER", now)
    await repo.return_benefits(conn, call["party_id"])
    return "UNMATCHED"


# 아무것에도 묶이지 않은 대기 가운데 끝낼 것. 마지막 운행이 상한 유지 재탐색(PARTY_REMATCH)으로 끝난 호출도 재대기다. 운행 이력이 없으면 최초 미배정이고, 있으면 마지막이 기사 취소이며 모두 빠졌을 때만 재대기다.
# 최초 미배정 단독 예약은 마감이 아니라 예약 시각부터다. 예약의 마감은 접수 시각에 예약까지 남은 분(내림)을 더한 값이라 최대 1분 이르다.
# 저장값이 그 식과 다르거나 마감이 없으면 건드리지 않는다.
# 잡힌 자원은 기한이 지났어도 소유한 쪽이 풀 때까지 건너뛴다. 응답 마감이 지난 매칭 작업은 풀어 줄 쪽이 없어 묶인 것으로 보지 않는다.
EXPIRED_WAITING = """
    c.status = 'REQUESTED' and c.wait_limit_at <= clock_timestamp()
    and (c.dispatch_job_id is null or exists (select 1 from dispatch_jobs j where j.job_id = c.dispatch_job_id
          and (j.request_body->>'deadline')::timestamptz <= clock_timestamp())) and c.active_proposal_id is null
    and (not exists (select 1 from trip_parties y where y.call_id = c.call_id)
         and (c.scheduled_at is null
           or c.mode = 'SOLO' and c.scheduled_at <= clock_timestamp()
              and c.scheduled_at > c.requested_at
              and c.wait_limit_at = c.requested_at + floor(extract(epoch from c.scheduled_at - c.requested_at) / 60) * interval '1 minute')
      or (select t.cancel_reason from trip_parties y join trips t using (trip_id) where y.call_id = c.call_id
            order by t.assigned_at desc, t.trip_no desc limit 1) in ('DRIVER_CANCELED', 'PARTY_REMATCH')
         and not exists (select 1 from trip_parties y where y.call_id = c.call_id and y.left_at is null))
    and not exists (select 1 from dispatch_member_holds h where h.call_id = c.call_id)
    and not exists (select 1 from offer_parties o join proposals p using (proposal_id)
          left join reservations r using (proposal_id) left join driver_requests q using (proposal_id)
         where o.call_id = c.call_id and (p.status in ('HELD', 'REP_PENDING', 'DRIVER_PENDING')
           or r.status <> 'RELEASED' or q.proposal_id is not null and q.closed_at is null and q.decision is null))
"""


async def close_expired_waiting(conn: AsyncConnection, limit: int = 100) -> int:
    """대기 한도가 지난 최초 미배정 호출, 예약 시각이 지난 최초 미배정 단독 예약, 기사 취소 뒤 재대기 호출을 무료로 끝낸다(TIM-04·RSV-03).

    조건은 EXPIRED_WAITING이다."""
    async with conn.transaction():
        await repo.lock(conn)
        locked = await repo.rows(conn, f"select c.call_id from calls c where {EXPIRED_WAITING} order by c.call_id limit %s for update of c", limit)
        # 행 잠금을 기다리는 동안 작업·점유가 생겼을 수 있어 새 조회로 다시 본다
        found = await repo.rows(conn, f"select c.* from calls c where c.call_id = any(%s) and {EXPIRED_WAITING} order by c.call_id",
                                [c["call_id"] for c in locked])
        now = await repo.clock(conn)
        for call in found:
            if await repo.end_call(conn, call, now, "WAIT_EXPIRED") != "UNMATCHED":
                raise repo.DispatchLost(call["call_id"])
            await repo.tell_unmatched(conn, call)
    return len(found)


# 배차가 확정된 뒤 승객이 한 취소만 자진 취소다(ID 102·115). 배차 전 신청 취소(ID 72)와 기사 취소는 before_status와 actor로 빠진다.
# 같은 운행의 상대가 먼저 취소했거나, 마감 뒤 한 명이라도 오지 않아 한 취소는 면제다(CAN-06, ID 85). 남은 인원으로 가겠다고 한 뒤의 취소는 상대 때문이 아니다.
# 마지막 줄은 지금 하려는 취소다. 이미 한 취소와 같은 기준으로 면제인지 본다.
# 승차장 변경 실패와 기사 지각은 남은 인원으로 가겠다고 했어도 면제다. 이후 승차장을 바꾸면 시각이 덮이므로 기록으로만 판단한다.
SELF_CANCELS = """
    with done as (
      select e.call_id, e.event_no, e.occurred_at, y.trip_id, y.current_rep_id
        from calls c join call_events e using (call_id) left join trip_parties y on y.call_id = e.call_id and y.left_at = e.occurred_at
       where c.party_id in (select party_id from party_members where member_id = %(member)s)
         and e.before_status = 'CONFIRMED' and e.after_status = 'CANCELED' and e.actor = 'CUSTOMER' and e.occurred_at >= %(since)s
      union all
      select %(call)s::text, null, null, %(trip)s::text, null where %(trip)s::text is not null)
    select d.event_no is null as is_this, m.member_id
      from done d left join party_members m on m.participant_id = d.current_rep_id
     where not exists (select 1 from trip_events f where f.trip_id = d.trip_id and f.reason = d.call_id
                        and f.event_type = any(%(exempt)s))
       and (not exists (select 1 from trip_parties o join call_events x using (call_id)
                        where o.trip_id = d.trip_id and o.call_id <> d.call_id and x.after_status in ('CANCELED', 'NO_SHOW')
                          and (d.event_no is null or x.event_no < d.event_no))
       and not exists (select 1 from trip_parties o join trip_passengers p using (trip_party_id) join trip_events n using (ride_id)
                        where o.trip_id = d.trip_id and o.call_id <> d.call_id and n.event_type = 'NO_SHOW'
                          and (d.event_no is null or n.occurred_at < d.occurred_at))
        or exists (select 1 from trip_events t
                    where t.trip_id = d.trip_id and t.event_type = 'DEPART_WITH_REMAINING' and t.reason = d.call_id))"""


async def _self_cancels(conn: AsyncConnection, member_id: str | None, call_id: str, trip_id: str | None, now: datetime) -> list[dict]:
    """회원 없이 조회하면 과거 기록과 무관하게 지금 하려는 취소만 판단한다."""
    async with conn.cursor(row_factory=dict_row) as cur:
        return await (await cur.execute(SELF_CANCELS, {
            "member": member_id, "call": call_id, "trip": trip_id, "since": cancel_rules.korean_day(now),
            "exempt": list(EXEMPT_EVENTS) if _fee_enabled() else ["PICKUP_CHANGE_FAILED"]})).fetchall()


async def _count_self_cancels(conn: AsyncConnection, member_id: str, call_id: str, trip_id: str | None, now: datetime) -> tuple[int, int] | None:
    """(당일 자진 취소 횟수, 지금 하려는 취소가 더할 횟수). 누가 한 취소인지 모르는 기록이 있으면 None이다."""
    found = await _self_cancels(conn, member_id, call_id, trip_id, now)
    past = [f["member_id"] for f in found if not f["is_this"]]
    if None in past:
        log.error("회원 %s의 당일 취소 가운데 취소한 대표를 알 수 없는 기록이 있음", member_id)
        return None
    return past.count(member_id), len(found) - len(past)


async def read_limit(conn: AsyncConnection, member_id: str, call_id: str, trip_id: str | None, now: datetime | None = None) -> dict:
    """당일 자진 취소 횟수와, 지금 취소하면 새 호출이 막히는지. 셀 수 없으면 횟수는 None이고, 이미 막혀 있을 때만 막힌다고 답한다."""
    now = now or await repo.clock(conn)
    found = await _count_self_cancels(conn, member_id, call_id, trip_id, now)
    until = await _blocked_until(conn, member_id, found, now)
    return {"today_cancel_count": found and found[0], "will_be_restricted": until is not None if found or until else None,
            "restricted_until": until and utc_z(until)}


async def _blocked_until(conn: AsyncConnection, member_id: str, found: tuple[int, int] | None, now: datetime) -> datetime | None:
    """이 취소 뒤에 새 호출이 막히는 시각. 횟수에 들지 않거나 셀 수 없는 취소는 새로 막지 않으므로 이미 걸려 있는 제한만 본다."""
    return cancel_rules.restricted_until(sum(found), now) if found and found[1] else await limited_until(conn, member_id, now)


async def limited_until(conn: AsyncConnection, member_id: str, now: datetime) -> datetime | None:
    """지금 걸려 있는 당일 자진 취소 제한이 풀리는 시각. AUTO는 restrict만 만들고 아무도 시각을 고치지 않아 언제나 그날 23시다."""
    found = await repo.row(conn, "select max(ends_at) as until from sanctions where member_id = %s and source_type = 'AUTO' and action = 'CALL_LIMIT'"
                                 " and status = 'ACTIVE' and starts_at <= %s and ends_at > %s", member_id, now, now)
    return found["until"]


async def restrict(conn: AsyncConnection, member_id: str, call_id: str, trip_id: str | None, now: datetime,
                   *, checked_at: datetime | None = None) -> datetime | None:
    """취소를 저장하기 직전에 부른다. 이 취소로 횟수가 차면 새 호출을 막는다. 막혀 있으면 풀리는 시각을 준다. 확정되지 않았으면 trip_id가 None이다.

    취소 전에 보여 준 것과 같은 기준으로 센다. 면제되는 취소는 이미 횟수가 찼어도 제한을 만들지 않는다. 운영자가 푼 제한을 되살리지 않기 위해서다.
    부르는 쪽은 배차 잠금과 회원 행을 쥐고 now를 읽어야 한다. 그래야 취소가 겹치지 않고, 제한이 시작된 뒤에 접수되는 호출이나 예약이 없다.
    """
    checked_at = checked_at or now
    found = await _count_self_cancels(conn, member_id, call_id, trip_id, checked_at)
    until = await _blocked_until(conn, member_id, found, checked_at)
    if until and now < until and found and found[1] and not await limited_until(conn, member_id, checked_at):
        await conn.execute("insert into sanctions (member_id, source_type, action, status, reason, starts_at, ends_at)"
                           " values (%s, 'AUTO', 'CALL_LIMIT', 'ACTIVE', %s, %s, %s)", (member_id, f"당일 자진 취소 {sum(found)}회", now, until))
    return until


async def estimate(member_id: str, call_id: str, started: float | None = None) -> dict:
    """지금 취소하면 확인해야 하는 수수료와 이용 제한. 취소와 같은 권한·가능 여부·계산을 쓰고 아무것도 바꾸지 않는다."""
    async with db.connection() as conn:
        received_at = await service._received_at(conn, started) if _fee_enabled() else None
        async with conn.transaction():
            await conn.execute("set transaction isolation level repeatable read, read only")
            await _check_right(conn, member_id, call_id)
            call = await repo.row(conn, "select * from calls where call_id = %s", call_id)
            call["limits"] = await repo.row(conn, "select * from call_conditions where call_id = %s", call_id)
            trip = await repo.row(conn, "select t.* from trips t join trip_parties y using (trip_id) where y.call_id = %s and y.left_at is null"
                                        " and t.status in ('ASSIGNED', 'IN_PROGRESS')", call_id)
            _check_cancelable(call, trip)
            fee, reason, free_until = await _read_fee(conn, call, trip, received_at)
            trip_id = trip["trip_id"] if trip and call["status"] == "CONFIRMED" else None
            # 안내에서는 면제 기록을 쓰지 않고 이번 취소만 횟수에서 뺀다.
            counted_trip = None if reason in EXEMPT_EVENTS else trip_id
            limit = await read_limit(conn, member_id, call_id, counted_trip, received_at and received_at[1])
    result = {"call_id": call_id, "call_status": call["status"], "state_version": call["state_version"], "trip_id": trip_id,
              "can_cancel": True, "fee_krw": fee, "fee_reason": "FREE" if reason == "PICKUP_CHANGE_FAILED" else reason, **limit}
    if received_at is not None:
        result["free_until"] = free_until and utc_z(free_until)
    return result


async def cancel_free(conn: AsyncConnection, member_id: str, call_id: str, body: CancelIn) -> dict:
    """다른 일행이 빠졌거나 승차장을 바꾸지 못한 뒤의 무료 취소. 무료로 할 수 있는지는 부르는 쪽이 같은 잠금 안에서 확인한다."""
    return await _cancel(conn, member_id, call_id, body, is_free=True)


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


def _check_cancelable(call: dict, trip: dict | None) -> None:
    if call["scheduled_at"] is not None:
        raise ApiError(409, "RESERVATION_CANCELLATION_REQUIRED", "이 호출은 시간 예약입니다. 시간 예약 취소를 이용해 주세요.")
    if trip and trip["status"] == "IN_PROGRESS" and call["status"] in STAYING:
        raise ApiError(409, "TRIP_ALREADY_STARTED", "이미 출발해 취소할 수 없습니다.")
    if call["status"] not in ("REQUESTED", "PROVISIONAL", "CONFIRMED"):
        raise ApiError(409, "CALL_NOT_CANCELABLE", "취소할 수 없는 호출입니다.")


def _check(call: dict, trip: dict | None, body: CancelIn) -> None:
    _check_cancelable(call, trip)
    if call["status"] == "CONFIRMED" and (not trip or body.trip_id != trip["trip_id"]):
        raise ApiError(409, "CALL_ALREADY_CONFIRMED", "배차가 확정되었습니다. 배정된 차량을 확인해 주세요.")
    # 이미 끝난 운행을 보고 보냈으면 다시 찾는 중인 호출을 취소하지 않는다
    if call["status"] != "CONFIRMED" and body.trip_id is not None or body.state_version not in (None, call["state_version"]):
        raise ApiError(409, "STATE_VERSION_CONFLICT", "호출 상태가 바뀌었습니다. 다시 확인해 주세요.")


async def _read_fee(conn: AsyncConnection, call: dict, trip: dict | None, received_at: tuple[datetime, datetime] | None,
                    is_free: bool = False) -> tuple[int, str, datetime | None]:
    """안내와 취소가 함께 쓰는 (금액, 사유, 무료 종료 시각). 스위치가 꺼지면 종전 기준으로 금액만 확인한다."""
    if is_free or not trip:
        return 0, "FREE", None
    if received_at is None:
        charged = has_cancel_fee(call["mode"], call["limits"] and call["limits"]["taxi_type"], is_reserved=False,
                                 is_assigned=True, is_by_customer=True)
        if charged is False:
            return 0, "FREE", None
        if charged is None:
            log.error("호출 %s의 택시 종류를 몰라 취소 수수료를 정할 수 없음", call["call_id"])
            raise _fee_unavailable()
    else:
        from dispatch import pickup_change_failure  # 이 모듈의 _note를 사용한다

        earliest, latest = received_at
        trip_id, call_id = trip["trip_id"], call["call_id"]
        if call["status"] != "CONFIRMED" or not await _self_cancels(conn, None, call_id, trip_id, latest):
            return 0, "FREE", None
        if await pickup_change_failure.is_failed(conn, trip_id, call_id, latest):
            return 0, pickup_change_failure.EVENT, None
        pickup = await repo.row(conn, "select coalesce(s.eta, p.pickup_at) as eta, s.arrived_at from proposals p"
                                      " left join trip_stops s on s.trip_id = %s and s.kind = 'PICKUP'"
                                      " where p.proposal_id = %s", trip_id, trip["final_proposal_id"])
        # DB 응답 지연으로 수신 시각이 불확실하면 구간 안에서 무료일 수 있는 승객에게 청구하지 않는다.
        if (pickup and pickup["eta"] and latest > pickup["eta"] + timedelta(minutes=5)
                and (pickup["arrived_at"] is None or pickup["arrived_at"] > earliest)):
            return 0, "DRIVER_LATE", None
        free_until = trip["assigned_at"] + timedelta(seconds=60)
        if earliest < free_until:
            return 0, "FREE_MINUTE", free_until

    policy = await repo.row(conn, "select fare_rule from fare_policies where policy_id = %s", call["policy_id"])
    try:
        fee = FareRule.model_validate(policy and policy["fare_rule"]).cancel_fee_krw
    except ValidationError:
        log.error("호출 %s의 요금 정책 %s를 읽을 수 없음", call["call_id"], call["policy_id"])
        raise _fee_unavailable() from None
    return fee, "ASSIGNED_CANCEL" if fee else "FREE", None


def _fee_unavailable() -> ApiError:
    return ApiError(503, "CANCEL_FEE_UNAVAILABLE", "취소 수수료를 확인하지 못했습니다. 잠시 후 다시 시도해 주세요.")


async def _leave_proposal(conn: AsyncConnection, proposal_id: str, canceled: repo.Canceled) -> None:
    """기사에게 넘기기 전의 동승 제안은 매칭이, 나머지는 배차가 닫는다. 상대 호출은 다시 찾는다."""
    p, now = await repo.load_current(conn, proposal_id)
    if p and repo.is_ours(p):
        held = [i for i, c in p["calls"].items() if c["active_proposal_id"] == proposal_id]
        is_closed = await repo.close_proposal(conn, p, proposals.CALL_CANCELED, now, canceled=canceled)
        await reregistration.record_release(conn, proposal_id, held)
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
