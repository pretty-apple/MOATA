"""결제를 바꾸는 코드가 함께 쓰는 잠금. 순서는 항상 order_shares → payments다."""

from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import namedtuple_row

from payments.views import payment_not_found

# 승객이 신고한 이중 결제. 사람이 확인할 때까지 기다리므로 워커가 처리하지 않는다.
# 결제사가 두 번 승인해 서버가 스스로 취소하는 작업(SYSTEM)과 다르다
REPORTED = "t.kind = 'DUPLICATE_CORRECTION' and t.requested_by_type = 'CUSTOMER'"
REFUNDED = (
    "(select coalesce(sum(amount), 0)::int from refunds where payment_id = p.payment_id"
    " and status not in ('REJECTED', 'FAILED'))"
)


async def fetch_one(conn: AsyncConnection, query: str, values: tuple = ()) -> Any:
    return await (
        await conn.cursor(row_factory=namedtuple_row).execute(query, values)
    ).fetchone()


async def lock_payment(conn: AsyncConnection, payment_id: str) -> Any:
    """결제 한 줄과 남은 금액(refundable).

    is_busy는 결제사와 처리 중인 일이 있다는 뜻이고, is_reported는 승객의 이중 결제
    신고를 아직 확인하지 않았다는 뜻이다.
    """
    await conn.execute(
        "select 1 from order_shares where share_id = (select share_id from payments"
        " where payment_id = %s) for update",
        (payment_id,),
    )
    row = await fetch_one(
        conn,
        f"select p.*, p.amount - {REFUNDED} as refundable, p.status in ('PENDING',"
        " 'CHECKING') or exists (select 1 from payment_tasks t where (t.payment_id ="
        " p.payment_id or t.task_id = split_part(p.idempotency_key, 'card-change:', 2)"
        " or t.payment_id in (select payment_id from payments where previous_payment_id"
        f" = p.payment_id)) and completed_at is null and not ({REPORTED})) as is_busy,"
        " exists (select 1 from payment_tasks t where t.payment_id = p.payment_id and"
        f" completed_at is null and {REPORTED}) as is_reported from payments p where"
        " payment_id = %s for update of p",
        (payment_id,),
    )
    if not row:
        raise payment_not_found()
    return row


async def lock_share(conn: AsyncConnection, share_id: str) -> Any:
    return await fetch_one(
        conn,
        "select s.*, member_id from order_shares s join trip_passengers using (ride_id)"
        " join party_members using (participant_id) where share_id = %s for update"
        " of s",
        (share_id,),
    )
