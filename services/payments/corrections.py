"""이중 결제 확인: 앱으로 결제했는데 기사에게 현장에서도 냈다는 신고.

신고만으로는 돈을 돌려주지 않는다. 운영자가 함께 만든 문의를 보고 정한다.
- 맞으면: 운영자가 그 문의 번호를 적어 환불한다 → 환불이 끝나면 신고도 SUCCEEDED
- 아니면: 문의를 해결로 닫는다 → 신고는 FAILED

쿠폰과 포인트는 돌려주지 않는다. 운임은 현장에서 한 번 낸 것이 맞기 때문이다.
"""

from datetime import datetime, timezone
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from accounts.customer import KOREA
from core.db import db
from core.http import ApiError
from core.idempotency import once
from payments import views
from payments.locks import REPORTED, fetch_one, lock_payment
from payments.schemas import CorrectionIn

TASK = """select task_id, payment_id, kind, status, amount as amount_krw,
    queued_at as requested_at, completed_at, fail_reason, case_id
    from payment_tasks t"""


async def create_correction(
    member_id: str, payment_id: str, body: CorrectionIn, key: UUID, request_hash: str
) -> dict:
    """접수만 한다. 이미 접수한 신고가 있으면 새로 만들지 않고 그것을 준다."""

    async def work():
        payment = await lock_payment(conn, payment_id)
        await views.get_my_payment(conn, member_id, payment_id)
        found = await views.fetch_all(
            conn,
            f"{TASK} where payment_id = %s and {REPORTED} and status <> 'FAILED'",
            payment_id,
        )
        if found:
            return found[0]
        if payment.status != "APPROVED" or not payment.refundable:
            raise ApiError(
                409, "PAYMENT_NOT_APPROVED", "승인된 결제만 정정할 수 있습니다."
            )
        if body.on_site_paid_at > datetime.now(timezone.utc):
            raise ApiError(
                400, "INVALID_REQUEST", "현장에서 낸 시각이 지금보다 늦습니다."
            )
        case_id = await _open_case(conn, member_id, payment, body)
        task = await fetch_one(
            conn,
            "insert into payment_tasks (payment_id, case_id, kind, amount,"
            " requested_by_type, reason, evidence, request_key) values (%s, %s,"
            " 'DUPLICATE_CORRECTION', %s, 'CUSTOMER', '현장에서도 결제했다는 신고',"
            " %s, %s) returning task_id",
            (
                payment_id,
                case_id,
                payment.refundable,
                Jsonb(body.model_dump(mode="json")),
                f"{member_id}:{key}",
            ),
        )
        [created] = await views.fetch_all(
            conn, f"{TASK} where task_id = %s", task.task_id
        )
        return created

    async with db.connection() as conn:
        return await once(conn, member_id, key, request_hash, work)


async def _open_case(
    conn: AsyncConnection, member_id: str, payment, body: CorrectionIn
) -> str:
    paid_at = body.on_site_paid_at.astimezone(KOREA)
    case = await fetch_one(
        conn,
        "insert into cases (member_id, kind, category, original) values (%s,"
        " 'INQUIRY', 'FARE', %s) returning case_id",
        (
            member_id,
            f"이중 결제 확인 요청. 현장 결제 {body.on_site_amount_krw:,}원"
            f" ({paid_at:%Y-%m-%d %H:%M}), 앱 결제 {payment.amount:,}원"
            f" (결제 번호 {payment.payment_id})",
        ),
    )
    await conn.execute(
        "insert into case_links (case_id, order_id, share_id, relation) values (%s,"
        " %s, %s, 'PAYMENT')",
        (case.case_id, payment.order_id, payment.share_id),
    )
    return case.case_id


DECIDED = f"""with decided as (
    select t.task_id, r.is_refunded
    from payment_tasks t join cases c using (case_id) cross join lateral (
        select coalesce(bool_or(status = 'SUCCEEDED'), false) as is_refunded,
            coalesce(bool_or(completed_at is null), false) as is_waiting
        from payment_tasks where payment_id = t.payment_id and case_id = t.case_id
            and kind = 'REFUND') r
    where {REPORTED} and t.completed_at is null
        and (r.is_refunded or (c.status = 'RESOLVED' and not r.is_waiting)))
    update payment_tasks t set completed_at = now(),
        status = case when is_refunded then 'SUCCEEDED' else 'FAILED' end,
        fail_reason = case when not is_refunded
            then '확인 결과 중복 결제가 아닙니다' end
    from decided where t.task_id = decided.task_id"""


async def close_corrections() -> None:
    """운영자가 정한 결과를 신고에 옮긴다. 워커가 부른다.

    환불이 아직 진행 중이면 기다린다.
    """
    async with db.connection() as conn:
        await conn.execute(DECIDED)
