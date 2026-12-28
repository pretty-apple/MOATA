"""운영자가 보는 주문, 결제, 환불, 정책(O06~O08)."""

from backoffice.field import TASK, _task
from core.db import db
from core.http import ApiError
from fares.refunds import calculate_refund
from payments.holds import IS_INTERRUPTED, NON_BOARDING_CASE
from payments.schemas import OrderQuery, RefundQuery, TransactionQuery
from payments.views import (
    PAYMENT,
    SHARE,
    TRIP_NO,
    build_money_sql,
    calculate_order_breakdown,
    fetch_all,
    fetch_page,
    order_not_found,
    payment_not_found,
    pick,
)

ORDER = {
    "order_id": "o.order_id",
    "trip_id": "tp.trip_id",
    "representative_customer_id": (
        "(select member_id from party_members where participant_id ="
        " coalesce(tp.current_rep_id, (select participant_id from party_members where"
        " party_id = c.party_id and role = 'REPRESENTATIVE' limit 1)))"
    ),
    "final_fare_krw": "o.final_fare",
    "discount_krw": "a.discount",
    "approved_krw": "w.approved",
    "refunded_krw": "w.refunded",
    "net_paid_krw": "w.approved - w.refunded",
    "unpaid_krw": "a.unpaid",
    "status": "o.status",
    "created_at": "o.created_at",
}
ORDERS = (
    " from orders o join trip_parties tp using (trip_party_id) join trips t using"
    " (trip_id) join calls c on c.call_id = tp.call_id cross join"
    f" {build_money_sql('p.order_id = o.order_id')} w cross join lateral (select"
    " coalesce(sum(amount - effective_amount) filter (where status <> 'VOIDED'),"
    " 0)::int as discount,"
    " coalesce(sum(effective_amount) filter (where status = 'UNPAID' and"
    " settlement_status <> 'ESTIMATED'), 0)::int as unpaid from order_shares where"
    " order_id = o.order_id) a"
)


async def list_orders(query: OrderQuery) -> dict:
    """주문별 청구·승인·환불(O06). 청구를 보류한 금액은 미납에 넣지 않는다."""
    where, values = f"{ORDERS} where true", []
    if query.is_check_required:
        where += (
            " and exists (select 1 from payments p left join payment_tasks k using"
            " (payment_id) where p.order_id = o.order_id and 'CHECKING' in (p.status,"
            " k.status))"
        )
    if query.keyword:
        where += (
            " and (%s in (o.order_id, tp.trip_id, tp.trip_party_id, tp.call_id,"
            f" c.party_id, {TRIP_NO}) or exists (select 1 from party_members where"
            " party_id = c.party_id and member_id = %s))"
        )
        values += [query.keyword] * 2
    for condition, value in (
        ("o.status = %s", query.status),
        ("o.created_at >= %s", query.start),
        ("o.created_at < %s", query.to),
    ):
        if value:
            where, values = f"{where} and {condition}", [*values, value]
    async with db.connection() as conn:
        return await fetch_page(
            conn, query, ORDER, where, values, "o.created_at desc, o.order_id"
        )


async def get_order(order_id: str) -> dict:
    fields = {
        **ORDER,
        "agreed_cap_krw": "o.agreed_cap",
        "service_support_krw": "o.base_fare - o.final_fare",
    }
    async with db.connection() as conn:
        rows = await fetch_all(
            conn,
            f"select {', '.join(f'{sql} as {name}' for name, sql in fields.items())}"
            f" {ORDERS} where o.order_id = %s",
            order_id,
        )
        if not rows:
            raise order_not_found()
        shares = await fetch_all(
            conn,
            f"select a.*, w.approved - w.refunded as net_paid_krw, {NON_BOARDING_CASE}"
            f" as non_boarding_case_id, {IS_INTERRUPTED} as is_interrupted from ({SHARE}"
            " where s.order_id = %s) a join"
            " order_shares s using (share_id) cross join"
            f" {build_money_sql('p.share_id = a.share_id')} w order by a.share_id",
            order_id,
        )
    return {
        **rows[0],
        "shares": [
            {
                **pick(
                    s, "share_id", "customer_id", "amount_krw", "effective_amount_krw"
                ),
                "discount_krw": s["coupon_discount_krw"] + s["point_discount_krw"],
                **pick(
                    s,
                    "net_paid_krw",
                    "status",
                    "is_billing_held",
                    "non_boarding_case_id",
                    "is_interrupted",
                ),
            }
            for s in shares
        ],
    }


async def list_order_payments(order_id: str) -> dict:
    async with db.connection() as conn:
        if not await (
            await conn.execute("select 1 from orders where order_id = %s", (order_id,))
        ).fetchone():
            raise order_not_found()
        items = await fetch_all(
            conn,
            "select payment_id, share_id, customer_id, attempt_no, payment_type,"
            " a.amount_krw, a.status, refundable_krw as refundable_amount_krw,"
            f" requested_at from ({PAYMENT} where p.order_id = %s) a join (select"
            " share_id, member_id as customer_id from order_shares join"
            " trip_passengers using (ride_id) join party_members using"
            " (participant_id)) m using (share_id) order by requested_at, attempt_no",
            order_id,
        )
        for item in items:
            item["suggested_refund"] = await calculate_refund(conn, item["payment_id"])
    return {"order_id": order_id, "items": items}


async def list_payment_transactions(payment_id: str) -> dict:
    async with db.connection() as conn:
        if not await (
            await conn.execute(
                "select 1 from payments where payment_id = %s", (payment_id,)
            )
        ).fetchone():
            raise payment_not_found()
        items = await fetch_all(
            conn,
            "select x.transaction_id, x.payment_id, p.order_id, x.kind, x.amount as"
            " amount_krw, x.status, x.provider_ref, x.occurred_at from transactions x"
            " join payments p using (payment_id) where payment_id = %s order by"
            " x.occurred_at, x.transaction_id",
            payment_id,
        )
    return {"payment_id": payment_id, "items": items}


TRANSACTION = {
    "transaction_id": "x.transaction_id",
    "payment_id": "x.payment_id",
    "order_id": "p.order_id",
    "kind": "x.kind",
    "amount_krw": "x.amount",
    "status": "x.status",
    "provider_ref": "x.provider_ref",
    "occurred_at": "x.occurred_at",
}
TRANSACTIONS = " from transactions x join payments p using (payment_id)"


async def get_order_breakdown(order_id: str) -> dict:
    async with db.connection() as conn:
        return await calculate_order_breakdown(conn, order_id)


async def list_transactions(query: TransactionQuery) -> dict:
    """결제사에서 돈이 움직인 기록. 실패한 취소도 남는다."""
    where, values = f"{TRANSACTIONS} where true", []
    for condition, value in (
        ("p.order_id = %s", query.order_id),
        ("x.payment_id = %s", query.payment_id),
        ("x.kind = %s", query.kind),
        ("x.status = %s", query.status),
        ("x.occurred_at >= %s", query.start),
        ("x.occurred_at < %s", query.to),
    ):
        if value:
            where, values = f"{where} and {condition}", [*values, value]
    async with db.connection() as conn:
        return await fetch_page(
            conn,
            query,
            TRANSACTION,
            where,
            values,
            "x.occurred_at desc, x.transaction_id",
        )


async def get_transaction(transaction_id: str) -> dict:
    fields = {**TRANSACTION, "fail_reason": "x.fail_reason", "share_id": "p.share_id"}
    async with db.connection() as conn:
        rows = await fetch_all(
            conn,
            f"select {', '.join(f'{sql} as {name}' for name, sql in fields.items())}"
            f" {TRANSACTIONS} where x.transaction_id = %s",
            transaction_id,
        )
    if not rows:
        raise ApiError(404, "TRANSACTION_NOT_FOUND", "거래를 찾을 수 없습니다.")
    return rows[0]


async def get_payment_task(task_id: str) -> dict:
    async with db.connection() as conn:
        row = await (
            await conn.execute(
                f"select {TASK} from payment_tasks where task_id = %s", (task_id,)
            )
        ).fetchone()
    if not row:
        raise ApiError(404, "PAYMENT_TASK_NOT_FOUND", "작업을 찾을 수 없습니다.")
    return _task(row)


async def list_refunds(query: RefundQuery) -> dict:
    where, values = (
        " from refunds r join payment_tasks t using (task_id) where true",
        [],
    )
    for condition, value in (
        ("r.status = %s", query.status),
        ("%s in (r.refund_id, r.payment_id)", query.keyword),
    ):
        if value:
            where, values = f"{where} and {condition}", [*values, value]
    fields = {
        "refund_id": "r.refund_id",
        "payment_id": "r.payment_id",
        "kind": "t.kind",
        "amount_krw": "r.amount",
        "reason": "r.reason",
        "status": "r.status",
        "operator_id": "r.operator_id",
        "requested_at": "r.requested_at",
        "processed_at": "r.processed_at",
        "fail_reason": "t.fail_reason",
    }
    async with db.connection() as conn:
        return await fetch_page(
            conn, query, fields, where, values, "r.requested_at desc, r.refund_id"
        )


async def get_call_policy(call_id: str) -> dict:
    """지금 정책이 아니라 그 호출이 신청될 때의 정책이다(O08)."""
    async with db.connection() as conn:
        rows = await fetch_all(
            conn,
            "select c.call_id, c.requested_at, c.agreed_cap as cap_krw, p.policy_id,"
            " p.policy_name, p.version, p.region, p.valid_from, p.valid_to,"
            " p.eligibility, p.fare_rule, c.mode, k.headcount, k.taxi_type,"
            " k.gender_rule, k.max_size as max_party_size, k.walk_limit as"
            " walk_limit_minutes, k.wait_limit as wait_limit_minutes, k.detour_limit as"
            " detour_limit_minutes from calls c join fare_policies p using (policy_id)"
            " left join call_conditions k using (call_id) where call_id = %s",
            call_id,
        )
    if not rows:
        raise ApiError(404, "CALL_NOT_FOUND", "호출을 찾을 수 없습니다.")
    conditions = (
        "mode",
        "headcount",
        "taxi_type",
        "gender_rule",
        "max_party_size",
        "walk_limit_minutes",
        "wait_limit_minutes",
        "detour_limit_minutes",
    )
    return {
        **{name: value for name, value in rows[0].items() if name not in conditions},
        "conditions": pick(rows[0], *conditions),
    }


async def get_policy(policy_id: str) -> dict:
    async with db.connection() as conn:
        rows = await fetch_all(
            conn,
            "select policy_id, policy_name as name, version, region, valid_from,"
            " valid_to, eligibility, fare_rule, discount_rate::float as discount_rate,"
            " driver_bonus::float as driver_bonus_rate from fare_policies where"
            " policy_id = %s",
            policy_id,
        )
    if not rows:
        raise ApiError(404, "POLICY_NOT_FOUND", "정책을 찾을 수 없습니다.")
    return rows[0]
