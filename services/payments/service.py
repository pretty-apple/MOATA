"""결제, 재확인, 카드 교체, 환불.

지키는 것
- 결제사를 부르는 동안 DB 트랜잭션을 열어 두지 않는다: 저장(PENDING) → 결제사 호출 →
  결과 저장.
- 응답이 없으면 실패가 아니라 CHECKING이다. 결제사에 물어 승인이 없다고 확인돼야
  FAILED가 된다.
- 잠그는 순서는 항상 order_shares → payments다. 순서가 섞이면 서로 기다리다
  멈춘다(교착).
"""

import logging
import time
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import namedtuple_row
from psycopg.types.json import Jsonb

from backoffice.field import TASK, _task
from core.audit import audit
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from payments import benefits, corrections, pg, views
from payments.locks import REPORTED, fetch_one, lock_payment, lock_share
from payments.schemas import (
    CardChangeIn,
    CardEdit,
    CardIn,
    PaymentIn,
    RecheckIn,
    RefundIn,
)

log = logging.getLogger("uvicorn.error")
# 초. 늦게 도착하는 승인을 실패로 단정하지 않으려고, 이 시간이 지나야 "승인 없음"을
# 믿는다
GRACE_SECONDS = 60
# 결제사에 다시 물을 {작업: (시각, 간격)}. 5초부터 두 배씩, 5분까지
retry_times: dict[str, tuple[float, float]] = {}


def _unavailable() -> ApiError:
    return ApiError(503, "PAYMENT_UNAVAILABLE", "지금은 결제를 쓸 수 없습니다.")


# --- 카드 -------------------------------------------------------------------

CARDS = """select method_id, card_company, last_four, label, is_default, why is not null
    as is_locked, why as locked_reason, token_ref
    from (select m.*, case
        when exists (select 1 from party_members u join calls c using (party_id) where
            u.method_id = m.method_id and c.status in ('REQUESTED', 'PROVISIONAL',
            'CONFIRMED', 'BOARDED'))
          or exists (select 1 from payments p where p.method_id = m.method_id and
              p.status in ('PENDING', 'CHECKING')) then 'IN_USE'
        when exists (select 1 from party_members u join trip_passengers using
            (participant_id) join order_shares s using (ride_id)
                     where u.method_id = m.method_id and s.status not in ('PAID',
                         'VOIDED')) then 'UNPAID' end as why
      from payment_methods m where member_id = %s and disabled_at is null) m"""


def _serialize_card(row: Any) -> dict:
    return {name: value for name, value in row._asdict().items() if name != "token_ref"}


async def list_cards(member_id: str) -> dict:
    async with db.connection() as conn:
        rows = await (
            await conn.cursor(row_factory=namedtuple_row).execute(
                f"{CARDS} order by is_default desc, registered_at", (member_id,)
            )
        ).fetchall()
    return {"items": [_serialize_card(row) for row in rows]}


async def _get_my_card(
    conn: AsyncConnection, member_id: str, method_id: str, is_change: bool = True
) -> Any:
    row = await fetch_one(conn, f"{CARDS} where method_id = %s", (member_id, method_id))
    if not row:
        raise ApiError(404, "PAYMENT_METHOD_NOT_FOUND", "결제수단을 찾을 수 없습니다.")
    if is_change and row.is_locked:
        raise ApiError(409, "CARD_LOCKED", "이용 중이거나 미납에 연결된 카드입니다.")
    return row


async def _set_default_card(
    conn: AsyncConnection, member_id: str, method_id: str
) -> None:
    await conn.execute(
        "update payment_methods set is_default = false where member_id = %s and"
        " is_default",
        (member_id,),
    )
    await conn.execute(
        "update payment_methods set is_default = true where method_id = %s",
        (method_id,),
    )


async def get_payment_settings(member_id: str) -> dict:
    if not pg.is_ready():
        raise _unavailable()
    async with db.connection() as conn:
        me = await fetch_one(
            conn,
            "select member_id, name from members where member_id = %s",
            (member_id,),
        )
    return {**pg.get_public_settings(), "customer": _build_customer(me)}


def _build_customer(me: Any) -> dict:
    """카드 등록 창과 승인 요청에 넣는 고객. 등록할 때와 결제할 때 id가 같아야 한다."""
    return {"id": me.member_id, "name": {"full": me.name}}


async def create_card(
    member_id: str, body: CardIn, key: UUID, request_hash: str
) -> dict:
    if not pg.is_ready():
        raise _unavailable()
    card = await pg.get_card(body.billing_auth_key, member_id)

    async def work():
        if not card:
            raise ApiError(422, "CARD_REJECTED", "등록할 수 없는 카드입니다.")
        # 기본 카드는 하나다
        await conn.execute(
            "select 1 from members where member_id = %s for no key update", (member_id,)
        )
        if not pg.FAKE and await fetch_one(
            conn,
            "select 1 from payment_methods where token_ref = %s",
            (body.billing_auth_key,),
        ):
            raise ApiError(409, "CARD_ALREADY_REGISTERED", "이미 등록한 카드입니다.")
        is_first = not await fetch_one(
            conn,
            "select 1 from payment_methods where member_id = %s and is_default and"
            " disabled_at is null",
            (member_id,),
        )
        row = await fetch_one(
            conn,
            "insert into payment_methods (member_id, token_ref, label, card_company,"
            " last_four) values (%s, %s, %s, %s, %s) returning method_id",
            (member_id, body.billing_auth_key, body.label, *card),
        )
        if is_first or body.is_default:
            await _set_default_card(conn, member_id, row.method_id)
        return _serialize_card(await _get_my_card(conn, member_id, row.method_id))

    async with db.connection() as conn:
        return await once(conn, member_id, key, request_hash, work)


async def update_card(member_id: str, method_id: str, body: CardEdit) -> dict:
    """보낸 항목만 바꾼다."""
    async with db.connection() as conn, conn.transaction():
        await conn.execute(
            "select 1 from members where member_id = %s for no key update", (member_id,)
        )
        await _get_my_card(conn, member_id, method_id)
        if "label" in body.model_fields_set:
            await conn.execute(
                "update payment_methods set label = %s where method_id = %s",
                (body.label, method_id),
            )
        if body.is_default:
            await _set_default_card(conn, member_id, method_id)
        return _serialize_card(await _get_my_card(conn, member_id, method_id))


async def delete_card(member_id: str, method_id: str) -> dict:
    async with db.connection() as conn, conn.transaction():
        await conn.execute(
            "select 1 from members where member_id = %s for no key update", (member_id,)
        )
        row = await _get_my_card(conn, member_id, method_id)
        other = await fetch_one(
            conn,
            "select method_id from payment_methods where member_id = %s and disabled_at"
            " is null and method_id <> %s order by registered_at limit 1",
            (member_id, method_id),
        )
        if not other:
            raise ApiError(
                409, "LAST_CARD_NOT_DELETABLE", "다른 카드를 등록한 뒤 삭제해 주세요."
            )
        await conn.execute(
            "update payment_methods set disabled_at = now() where method_id = %s",
            (method_id,),
        )
        if row.is_default:  # 남은 카드 중 먼저 등록한 것이 기본이 된다
            await _set_default_card(conn, member_id, other.method_id)
    try:
        await pg.delete_card(row.token_ref)
    except pg.NoAnswerError:  # 우리 쪽에서는 이미 쓸 수 없는 카드다
        log.warning("결제사에서 카드를 지우지 못함 %s", method_id)
    return {"method_id": method_id}


async def get_card(conn: AsyncConnection, member_id: str, method_id: str) -> Any:
    card = await fetch_one(
        conn,
        "select method_id, card_company || ' ' || last_four as label from"
        " payment_methods where method_id = %s and member_id = %s and disabled_at is"
        " null",
        (method_id, member_id),
    )
    if not card:
        raise ApiError(404, "PAYMENT_METHOD_NOT_FOUND", "카드를 찾을 수 없습니다.")
    return card


# --- 결제 -------------------------------------------------------------------


async def _insert_payment(
    conn, share, card, kind: str, amount: int, key: str, previous: str | None = None
) -> str:
    row = await fetch_one(
        conn,
        "insert into payments (order_id, share_id, method_id, method_label, method,"
        " previous_payment_id, attempt_no, amount, payment_type, idempotency_key)"
        " select %s, %s, %s, %s, 'CARD', %s, coalesce(max(attempt_no), 0) + 1, %s, case"
        " when %s = 'INITIAL' and count(*) > 0 then 'RETRY' else %s end, %s from"
        " payments where share_id = %s returning payment_id",
        (
            share.order_id,
            share.share_id,
            card.method_id,
            card.label,
            previous,
            amount,
            kind,
            kind,
            key,
            share.share_id,
        ),
    )
    return row.payment_id


async def create_payment(
    member_id: str, share_id: str, body: PaymentIn, key: UUID, request_hash: str
) -> dict:
    """처음 결제와 재결제.

    거절돼도 오류가 아니라 FAILED인 결제를 돌려준다. 혜택으로 다 내면 카드를 쓰지 않아
    payment_id가 null이다.
    """
    await _recheck_unknown(member_id, share_id)
    created = []

    async def work():
        share = await lock_share(conn, share_id)
        if not share:
            raise views.share_not_found()
        if share.member_id != member_id:
            raise views.not_my_share()
        if share.status == "PAID":
            raise ApiError(409, "SHARE_ALREADY_PAID", "이미 결제했습니다.")
        if share.billing_hold:
            raise ApiError(
                409, "BILLING_ON_HOLD", "신고 확인 중이라 청구를 보류했습니다."
            )
        if share.status == "VOIDED" or share.settlement_status == "ESTIMATED":
            raise ApiError(409, "NOT_PAYABLE", "지금은 결제할 수 없는 금액입니다.")
        if await fetch_one(
            conn,
            "select 1 from payments where share_id = %s and status <> 'FAILED'",
            (share_id,),
        ):
            raise ApiError(
                409, "PAYMENT_CHECKING", "이전 결제 결과를 확인하고 있습니다."
            )
        amount = share.effective_amount
        # 혜택을 다시 고르면 앞서 잡아 둔 것을 돌려놓고 새로 잡는다
        if body.model_fields_set & {
            "coupon_id",
            "point_krw",
        }:
            await benefits.close_benefits(conn, share_id, False)
            chosen = await benefits.choose_benefits(
                conn,
                member_id,
                share_id,
                share.amount,
                body.coupon_id,
                body.point_krw,
            )
            amount = share.amount - sum(c[2] for c in chosen)
            await conn.execute(
                "update order_shares set effective_amount = %s where share_id = %s",
                (amount, share_id),
            )
            await benefits.reserve_benefits(
                conn, member_id, share_id, f"{member_id}:{key}", chosen
            )
        if amount != body.confirmed_amount_krw:
            raise ApiError(
                409,
                "PAYABLE_AMOUNT_CHANGED",
                "결제 금액이 바뀌었습니다. 다시 확인해 주세요.",
            )
        if amount == 0:
            tried = await fetch_one(
                conn, "select 1 from payments where share_id = %s", (share_id,)
            )
            await _mark_share_paid(conn, share_id)
            return {
                "payment_id": None,
                "share_id": share_id,
                "payment_type": "RETRY" if tried else "INITIAL",
                "amount_krw": 0,
                "method_label": None,
                "status": "APPROVED",
                "requested_at": utc_z(),
                "approved_at": utc_z(),
                "fail_reason": None,
            }
        if not body.method_id:
            raise ApiError(400, "INVALID_REQUEST", "결제수단을 골라 주세요.")
        if not pg.is_ready():
            raise _unavailable()
        created.append(
            await _insert_payment(
                conn,
                share,
                await get_card(conn, member_id, body.method_id),
                "INITIAL",
                amount,
                f"{member_id}:{key}",
            )
        )
        return {"payment_id": created[0]}

    async with db.connection() as conn:
        done = await once(conn, member_id, key, request_hash, work)
    if created:  # 같은 키로 다시 온 요청은 결제사를 부르지 않는다
        await _request_approval(created[0])
    return (
        await views.get_payment(member_id, done["payment_id"])
        if done["payment_id"]
        else done
    )


async def get_payment(member_id: str, payment_id: str) -> dict:
    """확인 중인 결제면 결제사에 물어 결과를 갱신한 뒤 보여 준다."""
    found = await views.get_payment(member_id, payment_id)
    if found["status"] != "CHECKING":
        return found
    await _try_recheck(payment_id)
    return await views.get_payment(member_id, payment_id)


async def create_card_change(
    member_id: str, payment_id: str, body: CardChangeIn, key: UUID, request_hash: str
) -> dict:
    """접수만 한다. 워커가 _replace에서 새 카드로 승인받은 다음 옛 승인을 취소한다."""
    if not pg.is_ready():
        raise _unavailable()

    async def work():
        old = await lock_payment(conn, payment_id)
        share = await lock_share(conn, old.share_id)
        if share.member_id != member_id:
            raise views.not_my_payment()
        if old.is_busy or old.is_reported:
            raise ApiError(
                409, "PAYMENT_CHECKING", "결제 또는 환불 결과를 확인하고 있습니다."
            )
        if (
            old.status != "APPROVED"
            or not old.refundable
            or old.refundable != share.effective_amount
            or await fetch_one(
                conn,
                "select 1 from payments where previous_payment_id = %s and status <>"
                " 'FAILED'",
                (payment_id,),
            )
        ):
            raise ApiError(
                409, "CARD_CHANGE_NOT_ALLOWED", "카드를 바꿀 수 없는 결제입니다."
            )
        await get_card(conn, member_id, body.new_method_id)
        row = await fetch_one(
            conn,
            "insert into payment_tasks (payment_id, kind, amount, requested_by_type,"
            " reason, evidence, request_key) values (%s, 'CARD_CHANGE', %s, 'CUSTOMER',"
            " '카드 변경', %s, %s) returning task_id, queued_at",
            (
                payment_id,
                old.refundable,
                Jsonb({"new_method_id": body.new_method_id}),
                f"{member_id}:{key}",
            ),
        )
        return {
            "task_id": row.task_id,
            "payment_id": payment_id,
            "kind": "CARD_CHANGE",
            "status": "QUEUED",
            "amount_krw": old.refundable,
            "requested_at": utc_z(row.queued_at),
            "completed_at": None,
            "fail_reason": None,
        }

    async with db.connection() as conn:
        return await once(conn, member_id, key, request_hash, work)


async def _request_approval(payment_id: str) -> None:
    async with db.connection() as conn:
        p = await fetch_one(
            conn,
            "select p.amount, m.token_ref, u.member_id, u.name from payments p join"
            " payment_methods m using (method_id) join members u using (member_id)"
            " where payment_id = %s",
            (payment_id,),
        )
    try:
        ref = await pg.approve_payment(
            payment_id, p.amount, p.token_ref, _build_customer(p)
        )
    except pg.DeclinedError as e:
        return await _finish_payment(payment_id, [], str(e))
    except Exception as e:  # 응답이 없거나 모르는 오류다. 돈이 움직였을 수 있다
        log.warning("결제 결과를 모름 %s: %s", payment_id, type(e).__name__)
        return await _mark_checking(payment_id)
    await _finish_payment(payment_id, [ref])


async def _finish_payment(
    payment_id: str, refs: list[str], fail_reason: str | None = None
) -> None:
    """결제사에서 확인한 승인 목록으로 결제를 끝낸다.

    빈 목록이면 실패다. 여러 번 불러도 결과가 같다.
    """
    async with db.connection() as conn, conn.transaction():
        p = await lock_payment(conn, payment_id)
        for ref in refs:
            await conn.execute(
                "insert into transactions (payment_id, kind, amount, status,"
                " provider_ref) values (%s, 'APPROVAL', %s, 'SUCCEEDED', %s) on"
                " conflict (provider_ref) do nothing",
                (payment_id, p.amount, ref),
            )
        kept = p.pg_ref
        if p.status in ("PENDING", "CHECKING"):
            if refs:
                kept = refs[0]
                await conn.execute(
                    "update payments set status = 'APPROVED', pg_ref = %s, approved_at"
                    " = now() where payment_id = %s",
                    (kept, payment_id),
                )
                await _apply_approval(conn, p)
            else:  # 잡아 둔 혜택과 낼 금액은 다시 결제할 때 그대로 쓴다
                await conn.execute(
                    "update payments set status = 'FAILED', fail_reason = %s where"
                    " payment_id = %s",
                    (fail_reason, payment_id),
                )
        for ref in refs:  # 남은 승인은 잘못 나간 돈이다. 워커가 취소한다
            if ref != kept:
                await conn.execute(
                    "insert into payment_tasks (payment_id, kind, amount,"
                    " requested_by_type, reason, evidence, request_key) values (%s,"
                    " 'DUPLICATE_CORRECTION', %s, 'SYSTEM', '중복 승인 취소', %s, %s)"
                    " on conflict (request_key) do nothing",
                    (
                        payment_id,
                        p.amount,
                        Jsonb({"provider_ref": ref}),
                        f"duplicate:{ref}",
                    ),
                )
        await conn.execute(
            "update payment_tasks set status = 'SUCCEEDED', completed_at = now() where"
            " payment_id = %s and kind = 'RECHECK' and completed_at is null",
            (payment_id,),
        )


async def _apply_approval(conn: AsyncConnection, p: Any) -> None:
    if p.payment_type != "REPLACEMENT":
        return await _mark_share_paid(conn, p.share_id)
    await conn.execute(
        "insert into refunds (payment_id, task_id, amount, reason, refund_key) select"
        " payment_id, task_id, amount, reason, request_key from payment_tasks where"
        " 'card-change:' || task_id = %s",
        (p.idempotency_key,),
    )


async def _mark_share_paid(conn: AsyncConnection, share_id: str) -> None:
    await benefits.close_benefits(conn, share_id, True)
    await conn.execute(
        "update order_shares set status = 'PAID', paid_at = now() where share_id = %s",
        (share_id,),
    )


async def _mark_checking(payment_id: str) -> None:
    async with db.connection() as conn, conn.transaction():
        p = await lock_payment(conn, payment_id)
        if p.status not in ("PENDING", "CHECKING"):
            return
        await conn.execute(
            "update payments set status = 'CHECKING' where payment_id = %s",
            (payment_id,),
        )
        await conn.execute(
            "insert into payment_tasks (payment_id, kind, requested_by_type, reason,"
            " request_key) values (%s, 'RECHECK', 'SYSTEM', '결제사 응답 없음', %s) on"
            " conflict (request_key) do nothing",
            (payment_id, f"recheck:{payment_id}"),
        )


async def recheck_payment(payment_id: str) -> None:
    """결제사에 기존 거래를 물어 결과를 정한다. 아직 모르면 그대로 둔다."""
    refs = await pg.list_approvals(payment_id)
    async with db.connection() as conn:
        p = await fetch_one(
            conn,
            "select requested_at < now() - make_interval(secs => %s) as is_old from"
            " payments where payment_id = %s",
            (GRACE_SECONDS, payment_id),
        )
    if refs or p.is_old:
        await _finish_payment(payment_id, refs, "결제사에 승인 기록이 없습니다")


async def _recheck_unknown(member_id: str, share_id: str) -> None:
    """재결제 전에 앞 결제부터 확인한다.

    확인하지 못하면 이어지는 검사가 새 결제를 막는다.
    """
    async with db.connection() as conn:
        p = await fetch_one(
            conn,
            "select payment_id from payments join order_shares using (share_id) join"
            " trip_passengers using (ride_id) join party_members using (participant_id)"
            " where share_id = %s and member_id = %s and payments.status = 'CHECKING'"
            " and payment_type <> 'REPLACEMENT'",
            (share_id, member_id),
        )
    if p:
        await _try_recheck(p.payment_id)


async def _try_recheck(payment_id: str) -> None:
    try:
        await recheck_payment(payment_id)
    except Exception as e:
        log.warning("재확인 실패 %s: %s", payment_id, type(e).__name__)


# --- 운영자의 재확인과 환불
# -------------------------------------------------------------------


async def _validate_case(conn: AsyncConnection, case_id: str | None) -> None:
    if case_id and not await fetch_one(
        conn, "select 1 from cases where case_id = %s", (case_id,)
    ):
        raise ApiError(400, "INVALID_REQUEST", "관련 문의를 찾을 수 없습니다.")


async def create_recheck(
    operator_id: str, payment_id: str, body: RecheckIn, key: UUID, request_hash: str
) -> dict:
    """결과를 모르는 결제를 결제사에 다시 묻게 한다. 묻는 일은 워커가 한다."""

    async def work():
        p = await lock_payment(conn, payment_id)
        if p.status not in ("PENDING", "CHECKING"):
            raise ApiError(
                409, "RECHECK_NOT_REQUIRED", "이미 결과가 확정된 거래입니다."
            )
        await _validate_case(conn, body.case_id)
        task = _task(
            await fetch_one(
                conn,
                "insert into payment_tasks (payment_id, operator_id, case_id, kind,"
                " requested_by_type, reason, request_key) values (%s, %s, %s,"
                f" 'RECHECK', 'OPERATOR', %s, %s) returning {TASK}",
                (
                    payment_id,
                    operator_id,
                    body.case_id,
                    body.reason,
                    f"{operator_id}:{key}",
                ),
            )
        )
        await audit(
            conn,
            operator_id,
            "PAYMENT_RECHECK",
            "CHANGE",
            "PAYMENT",
            payment_id,
            reason=body.reason,
            after={"task_id": task["task_id"]},
        )
        return task

    async with db.connection() as conn:
        return await once(conn, operator_id, key, request_hash, work)


async def create_refund(
    operator_id: str, payment_id: str, body: RefundIn, key: UUID, request_hash: str
) -> dict:
    """접수만 한다.

    남은 금액 = 승인액 - 완료 환불 - 처리 중 환불. 결제 줄을 잠그고 계산해 동시 환불을
    막는다. 환불 줄은 만드는 순간부터 남은 금액에서 빠진다.
    """

    async def work():
        p = await lock_payment(conn, payment_id)
        if (p.order_id, p.share_id) != (body.order_id, body.share_id):
            raise ApiError(
                422, "PAYMENT_ORDER_MISMATCH", "결제와 주문이 일치하지 않습니다."
            )
        if p.is_busy:
            raise ApiError(409, "PAYMENT_IN_PROGRESS", "처리 중인 거래가 있습니다.")
        if p.status != "APPROVED":
            raise ApiError(409, "REFUND_NOT_ALLOWED", "환불할 수 없는 결제입니다.")
        if (
            body.amount_krw != p.refundable
            if body.type == "FULL"
            else body.amount_krw >= p.refundable
        ):
            raise ApiError(
                400,
                "INVALID_REQUEST",
                f"남은 금액은 {p.refundable:,}원입니다. 전액 환불은 이 금액을, 부분"
                " 환불은 이보다 적은 금액을 적어 주세요.",
            )
        await _validate_case(conn, body.case_id)
        request_key = f"{operator_id}:{key}"
        task = _task(
            await fetch_one(
                conn,
                "insert into payment_tasks (payment_id, operator_id, case_id, kind,"
                " amount, requested_by_type, reason, request_key) values (%s, %s, %s,"
                f" 'REFUND', %s, 'OPERATOR', %s, %s) returning {TASK}",
                (
                    payment_id,
                    operator_id,
                    body.case_id,
                    body.amount_krw,
                    body.reason,
                    request_key,
                ),
            )
        )
        await conn.execute(
            "insert into refunds (payment_id, task_id, operator_id, amount, reason,"
            " refund_key) values (%s, %s, %s, %s, %s, %s)",
            (
                payment_id,
                task["task_id"],
                operator_id,
                body.amount_krw,
                body.reason,
                request_key,
            ),
        )
        await audit(
            conn,
            operator_id,
            "REFUND_REQUEST",
            "CHANGE",
            "PAYMENT",
            payment_id,
            reason=body.reason,
            after={"task_id": task["task_id"], "amount_krw": body.amount_krw},
        )
        return task

    async with db.connection() as conn:
        return await once(conn, operator_id, key, request_hash, work)


# --- 워커가 부르는 것 ---------------------------------------------------------


async def run_tasks() -> int:
    """밀린 재확인과 환불을 처리한다.

    결제사 취소는 작업 ID를 키로 쓰므로 다시 불러도 한 번만 취소된다.
    """
    async with db.connection() as conn:
        # 서버가 결제사를 부르다 죽으면 PENDING으로 남는다
        stuck = await (
            await conn.execute(
                "select payment_id from payments where status = 'PENDING' and"
                " requested_at < now() - make_interval(secs => %s)",
                (GRACE_SECONDS,),
            )
        ).fetchall()
    for (payment_id,) in stuck:
        await _mark_checking(payment_id)
    async with db.connection() as conn:
        tasks = await (
            await conn.cursor(row_factory=namedtuple_row).execute(
                "select t.task_id, t.payment_id, t.kind, t.status, t.amount,"
                " t.evidence->>'new_method_id' as new_method_id,"
                " coalesce(t.evidence->>'provider_ref', p.pg_ref) as ref from"
                " payment_tasks t join payments p using (payment_id) where t.status in"
                f" ('QUEUED', 'PROCESSING', 'CHECKING') and not ({REPORTED}) order by"
                " t.queued_at, t.task_id"
                " limit 100"
            )
        ).fetchall()
    for gone in retry_times.keys() - {t.task_id for t in tasks}:
        del retry_times[gone]
    for task in tasks:
        at, wait = retry_times.get(task.task_id, (0, 2.5))
        if not pg.FAKE:  # 결제사가 멈췄을 때 2초마다 두드리지 않는다
            if time.monotonic() < at:
                continue
            wait = min(wait * 2, 300)
            retry_times[task.task_id] = time.monotonic() + wait, wait
        # 한 건이 막혀도 나머지는 처리한다. 이 건은 다음 차례에 다시 한다
        try:
            if task.kind == "RECHECK":
                await recheck_payment(task.payment_id)
            else:
                await (
                    _replace_card if task.kind == "CARD_CHANGE" else _cancel_approval
                )(task)
        except Exception:
            log.exception("결제 작업 실패 %s", task.task_id)
    await corrections.close_corrections()
    return len(tasks)


async def _replace_card(task: Any) -> None:
    """카드 변경: 새 카드 승인 → 옛 승인 취소.

    새 카드가 실패하면 옛 결제가 그대로 남는다. 중간에 멈추면 다음 차례에 이어서 한다.
    """
    key = f"card-change:{task.task_id}"
    if task.status == "QUEUED":
        async with db.connection() as conn, conn.transaction():
            old = await lock_payment(conn, task.payment_id)
            share = await lock_share(conn, old.share_id)
            await conn.execute(
                "update payment_tasks set status = 'PROCESSING' where task_id = %s",
                (task.task_id,),
            )
            try:
                card = await get_card(conn, share.member_id, task.new_method_id)
            except ApiError as e:  # 접수한 뒤에 카드를 지웠다
                return await _fail_task(conn, task.task_id, e.message)
            new_id = await _insert_payment(
                conn, share, card, "REPLACEMENT", task.amount, key, task.payment_id
            )
        await _request_approval(new_id)
    async with db.connection() as conn:
        new = await fetch_one(
            conn,
            "select status, fail_reason from payments where idempotency_key = %s",
            (key,),
        )
        if new.status == "FAILED":
            await _fail_task(conn, task.task_id, new.fail_reason)
    if new.status == "APPROVED":
        await _cancel_approval(task)


async def _fail_task(conn: AsyncConnection, task_id: str, reason: str) -> None:
    await conn.execute(
        "update payment_tasks set status = 'FAILED', fail_reason = %s, completed_at ="
        " now() where task_id = %s",
        (reason, task_id),
    )


async def _cancel_approval(task: Any) -> None:
    if not task.ref:
        return await _finish_task(task, "FAILED", None, "결제사 승인 번호가 없습니다")
    async with db.connection() as conn, conn.transaction():
        await conn.execute(
            "update payment_tasks set status = 'PROCESSING' where task_id = %s and"
            " status = 'QUEUED'",
            (task.task_id,),
        )
        await conn.execute(
            "update refunds set status = 'PROCESSING' where task_id = %s and status ="
            " 'REQUESTED'",
            (task.task_id,),
        )
    try:
        ref = await pg.cancel_payment(task.ref, task.amount, task.task_id)
    except pg.DeclinedError as e:
        return await _finish_task(task, "FAILED", None, str(e))
    except Exception as e:
        log.warning("취소 결과를 모름 %s: %s", task.task_id, type(e).__name__)
        async with db.connection() as conn:
            await conn.execute(
                "update payment_tasks set status = 'CHECKING' where task_id = %s and"
                " completed_at is null",
                (task.task_id,),
            )
        return
    await _finish_task(task, "SUCCEEDED", ref)


async def _finish_task(
    task: Any, status: str, ref: str | None, fail_reason: str | None = None
) -> None:
    async with db.connection() as conn, conn.transaction():
        await lock_payment(conn, task.payment_id)
        done = await conn.execute(
            "update payment_tasks set status = %s, fail_reason = %s, completed_at ="
            " now() where task_id = %s and completed_at is null",
            (status, fail_reason, task.task_id),
        )
        if not done.rowcount:
            return
        await conn.execute(
            "update refunds set status = %s, processed_at = now() where task_id = %s",
            ("REFUNDED" if ref else "FAILED", task.task_id),
        )
        await conn.execute(
            "insert into transactions (payment_id, task_id, kind, amount, status,"
            " provider_ref, fail_reason) values (%s, %s, %s, %s, %s, %s, %s)",
            (
                task.payment_id,
                task.task_id,
                "REFUND" if task.kind == "REFUND" else "CANCEL",
                task.amount,
                status,
                ref,
                fail_reason,
            ),
        )
        if ref and task.kind == "REFUND":
            await _restore_benefits(conn, task)
        elif not ref and task.kind == "CARD_CHANGE":
            await _undo_card_change(conn, task)


async def _undo_card_change(conn: AsyncConnection, task: Any) -> None:
    await conn.execute(
        "with undo as (insert into payment_tasks (payment_id, kind, amount,"
        " requested_by_type, reason, request_key) select payment_id,"
        " 'DUPLICATE_CORRECTION', amount, 'SYSTEM', '옛 카드 취소 실패로 새 카드 승인"
        " 취소', 'card-change-undo:' || %(task)s from payments where idempotency_key ="
        " 'card-change:' || %(task)s and status = 'APPROVED' returning *) insert into"
        " refunds (payment_id, task_id, amount, reason, refund_key) select payment_id,"
        " task_id, amount, reason, request_key from undo",
        {"task": task.task_id},
    )


async def _restore_benefits(conn: AsyncConnection, task: Any) -> None:
    """분담금에 남은 청구액이 없으면 그때 쓴 쿠폰과 포인트도 돌려준다.

    이중 결제로 확인된 환불은 뺀다. 현장에서 낸 운임이 남아 있어 혜택은 쓴 것이 맞다.
    """
    refunded = await fetch_one(
        conn,
        "select s.share_id from payments s cross join"
        f" {views.build_money_sql('p.share_id = s.share_id')} w where s.payment_id = %s"
        " and w.approved = w.refunded and not exists (select 1 from payment_tasks t"
        " join payment_tasks r using (payment_id, case_id) join payments o using"
        " (payment_id) where o.share_id = s.share_id and r.kind = 'REFUND' and"
        f" r.status = 'SUCCEEDED' and {REPORTED})",
        (task.payment_id,),
    )
    if refunded:
        await benefits.restore_benefits(conn, refunded.share_id, task.task_id)
