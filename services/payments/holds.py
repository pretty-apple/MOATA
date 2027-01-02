from uuid import UUID

from psycopg import AsyncConnection

from core.audit import audit
from core.db import db
from core.http import ApiError
from core.idempotency import once
from payments import benefits, views
from payments.finalized import add_finalized_event
from payments.locks import fetch_one, lock_payment, lock_share
from payments.schemas import HoldDecisionIn
from payments.service import insert_refund, mark_share_paid

IS_INTERRUPTED = (
    "exists (select 1 from trip_passengers r join trip_stops d on d.stop_id ="
    " r.dropoff_stop_id where r.ride_id = s.ride_id and d.status = 'INTERRUPTED')"
)
NON_BOARDING_CASE = (
    "(select l.case_id from case_links l join cases using (case_id) where l.ride_id ="
    " s.ride_id and kind = 'REPORT' and category = 'NO_SHOW' order by case_no limit 1)"
)

# 승객이 이렇게 신고하면 운영자가 확인할 때까지 그 승객에게 청구하지 않는다
HOLDING_REPORTS = ("NO_SHOW", "EARLY_DROPOFF")


async def hold_share(
    conn: AsyncConnection, share_id: str, order_id: str, case_id: str
) -> bool:
    """신고한 승객의 청구를 보류했으면 True. 냈거나 결제 중인 금액은 그대로 둔다.

    부르는 쪽이 분담금을 잠근 뒤에 부른다.
    """
    held = await conn.execute(
        "update order_shares set billing_hold = true, settlement_status = 'ESTIMATED',"
        " hold_case_id = %s where share_id = %s and status = 'UNPAID' and not exists"
        " (select 1 from payments where share_id = %s and status in ('PENDING',"
        " 'CHECKING', 'APPROVED'))",
        (case_id, share_id, share_id),
    )
    if held.rowcount:
        await _update_order(conn, order_id)
    return held.rowcount == 1


async def decide_hold(
    operator_id: str, share_id: str, body: HoldDecisionIn, key: UUID, request_hash: str
) -> dict:
    is_void = body.decision == "VOID"

    async def work():
        share = await lock_share(conn, share_id)
        if not share:
            raise views.share_not_found()
        if share.status == "VOIDED":
            raise ApiError(409, "SHARE_ALREADY_VOIDED", "이미 청구를 취소했습니다.")
        found = await fetch_one(
            conn,
            f"select coalesce(hold_case_id, {NON_BOARDING_CASE}) as case_id,"
            f" {IS_INTERRUPTED} as is_interrupted from order_shares s where"
            " share_id = %s",
            (share_id,),
        )
        can_void = found.case_id or found.is_interrupted
        if not share.billing_hold and not (is_void and can_void):
            raise ApiError(
                409,
                "BILLING_NOT_HELD",
                "청구를 보류했거나, 미탑승 신고가 있거나, 운행이 중단된 분담금만 처리할"
                " 수 있습니다.",
            )
        refunds = []
        if is_void:
            refunds = await _void(conn, operator_id, share, body.reason, found, key)
        else:
            await conn.execute(
                "update order_shares set billing_hold = false, hold_case_id = null,"
                " settlement_status = 'BILLED' where share_id = %s",
                (share_id,),
            )
            is_on_site = share.basis["payment_type"] == "ON_SITE"
            if share.status == "UNPAID" and (is_on_site or not share.effective_amount):
                await mark_share_paid(conn, share_id)
            await add_finalized_event(conn, share_id)
        await _update_order(conn, share.order_id)
        after = await fetch_one(
            conn,
            "select status, effective_amount from order_shares where share_id = %s",
            (share_id,),
        )
        await audit(
            conn,
            operator_id,
            f"BILLING_{body.decision}",
            "CHANGE",
            "ORDER_SHARE",
            share_id,
            reason=body.reason,
            before={
                "case_id": found.case_id,
                "status": share.status,
                "effective_amount_krw": share.effective_amount,
            },
            after=after._asdict(),
        )
        return {
            "share_id": share_id,
            "decision": body.decision,
            "case_id": found.case_id,
            "status": after.status,
            "effective_amount_krw": after.effective_amount,
            "refunds": refunds,
        }

    async with db.connection() as conn:
        return await once(conn, operator_id, key, request_hash, work)


async def _void(conn, operator_id, share, reason, found, key) -> list[dict]:
    payments = [
        await lock_payment(conn, p["payment_id"])
        for p in await views.fetch_all(
            conn,
            "select payment_id from payments where share_id = %s and status <> 'FAILED'"
            " order by attempt_no",
            share.share_id,
        )
    ]
    if any(p.is_busy for p in payments):
        raise ApiError(409, "PAYMENT_IN_PROGRESS", "처리 중인 거래가 있습니다.")
    refunds = [
        await insert_refund(
            conn,
            operator_id,
            p.payment_id,
            p.refundable,
            reason,
            found.case_id,
            f"{operator_id}:{key}:{p.payment_id}",
        )
        for p in payments
        if p.refundable
    ]
    await benefits.close_benefits(conn, share.share_id, False)
    source = refunds[-1]["task_id"] if refunds else f"void:{share.share_id}"
    await benefits.restore_benefits(conn, share.share_id, source)
    await conn.execute(
        "update order_shares set status = 'VOIDED', effective_amount = 0, billing_hold"
        " = false, hold_case_id = null where share_id = %s",
        (share.share_id,),
    )
    return refunds


async def _update_order(conn, order_id: str) -> None:
    await conn.execute(
        "select 1 from orders where order_id = %s for no key update", (order_id,)
    )
    await conn.execute(
        "update orders o set status = a.status, billed_at = case when a.status ="
        " 'BILLED' then coalesce(billed_at, now()) else billed_at end from (select case"
        " when bool_and(status = 'VOIDED') then 'VOIDED' when bool_or(status <>"
        " 'VOIDED' and settlement_status = 'BILLED') then 'BILLED' else 'ESTIMATED' end"
        " as status from order_shares where order_id = %(order)s) a where o.order_id ="
        " %(order)s",
        {"order": order_id},
    )
