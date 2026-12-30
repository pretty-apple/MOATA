"""호출을 접수하거나 끝낼 때 결제 쪽이 할 일. 호출 담당 코드가 부른다.

받은 conn으로만 저장한다. 커밋, 새 연결, 결제사 호출을 하지 않는다. 그래서 오류를 잡지
않고 그대로 올리면 호출 저장까지 함께 취소된다. get_call_benefits와 change_benefits만
다르다. 승객 앱이 API로 바로 부르므로 스스로 연결을 연다.
"""

from uuid import UUID, uuid4

from psycopg import AsyncConnection

from core.db import db
from core.http import ApiError
from core.idempotency import once
from payments import benefits
from payments.locks import fetch_one
from payments.schemas import POINT_LIMIT, CallBenefitsIn
from payments.service import get_card

ACTIVE_CALLS = ("REQUESTED", "PROVISIONAL", "CONFIRMED", "BOARDED")


async def prepare_payment(
    conn: AsyncConnection,
    *,
    member_id: str,
    participant_id: str,
    payment_type: str,
    method_id: str | None,
    coupon_id: str | None,
    point_amount: int,
) -> dict:
    """본인 카드인지 확인해 참여자에게 저장하고, 쿠폰과 포인트를 예약한다.

    party_members를 저장한 뒤에 부른다. 같은 참여자로 다시 부르면 앞의 예약을 풀고
    새로 잡는다. 혜택은 앱으로 결제하는 같이 타기에만 쓸 수 있다.
    """
    is_card = payment_type == "CARD"
    if is_card and not method_id:
        raise ApiError(400, "INVALID_REQUEST", "결제수단을 골라 주세요.")
    if not 0 <= point_amount <= POINT_LIMIT:
        raise ApiError(
            400, "INVALID_REQUEST", f"포인트는 {POINT_LIMIT:,}P까지 쓸 수 있습니다."
        )
    # 카드 삭제와 다른 결제의 혜택 사용도 이 줄을 잠근다. 확인하고 저장하는 사이에
    # 카드가 지워지거나 같은 포인트를 두 번 잡는 일을 막는다
    await conn.execute(
        "select 1 from members where member_id = %s for no key update", (member_id,)
    )
    if is_card:
        await get_card(conn, member_id, method_id)
    else:  # 기사에게 직접 내므로 카드를 저장하지 않는다
        method_id = None
    saved = await fetch_one(
        conn,
        "update party_members m set method_id = %s from parties p where p.party_id ="
        " m.party_id and participant_id = %s and member_id = %s returning p.mode",
        (method_id, participant_id, member_id),
    )
    if not saved:
        raise LookupError(f"{participant_id}: 신청자의 참여 정보가 아닙니다")

    chosen = await _reserve(
        conn,
        member_id=member_id,
        participant_id=participant_id,
        can_use=is_card and saved.mode == "EXTERNAL_POOL",
        coupon_id=coupon_id,
        point_amount=point_amount,
    )
    return {"method_id": method_id, **chosen}


async def get_call_benefits(member_id: str, call_id: str) -> dict:
    """이 호출에 내가 잡아 둔 혜택과 바꿀 수 있는 한도.

    포인트 한도에는 지금 잡아 둔 포인트도 넣는다. 바꿀 때 먼저 풀기 때문이다.
    """
    async with db.connection() as conn:
        call = await fetch_one(
            conn,
            "select c.status, c.payment_type, c.mode, m.participant_id from calls c"
            " join party_members m using (party_id) where call_id = %s and member_id ="
            " %s and invite_status = 'ACCEPTED'",
            (call_id, member_id),
        )
        if not call:  # 남의 호출이 있는지도 알리지 않는다
            raise ApiError(404, "CALL_NOT_FOUND", "호출을 찾을 수 없습니다.")
        reserved = await benefits.list_call_benefits(conn, call.participant_id)
        balance = await benefits.get_point_balance(conn, member_id)
    point = sum(amount for kind, _, amount in reserved if kind == "POINT")
    return {
        "coupon_id": next((c for kind, c, _ in reserved if kind == "COUPON"), None),
        "point_amount": point,
        "usable_point_limit": min(balance + point, POINT_LIMIT),
        "is_applicable": _can_use(call),
        "is_changeable": call.status in ACTIVE_CALLS,
    }


async def change_benefits(
    member_id: str, call_id: str, body: CallBenefitsIn, key: UUID, request_hash: str
) -> dict:
    """호출한 뒤 쓸 쿠폰과 포인트를 바꾼다. 비우면 예약을 푼다.

    여기서는 잡아 두기만 한다. 실제로 쓰는 것은 결제할 때 한 번이다.
    """

    async def work():
        # 운행 종료도 호출 줄을 고치므로, 확인하고 저장하는 사이에 끝나지 않는다
        call = await fetch_one(
            conn,
            "select status, payment_type, mode, party_id from calls where call_id = %s"
            " for no key update",
            (call_id,),
        )
        mine = call and await fetch_one(
            conn,
            "select participant_id from party_members where party_id = %s and"
            " member_id = %s and invite_status = 'ACCEPTED'",
            (call.party_id, member_id),
        )
        if not mine:  # 남의 호출이 있는지도 알리지 않는다
            raise ApiError(404, "CALL_NOT_FOUND", "호출을 찾을 수 없습니다.")
        if call.status == "COMPLETED":  # 정산이 예약을 분담금으로 옮긴다
            raise ApiError(
                409, "BENEFIT_LOCKED", "결제 확인 중에는 혜택을 바꿀 수 없습니다."
            )
        if call.status not in ACTIVE_CALLS:
            raise _not_applicable("이 호출에 쓸 수 없는 혜택입니다.")
        await conn.execute(
            "select 1 from members where member_id = %s for no key update",
            (member_id,),
        )
        chosen = await _reserve(
            conn,
            member_id=member_id,
            participant_id=mine.participant_id,
            can_use=_can_use(call),
            coupon_id=body.coupon_id,
            point_amount=body.point_amount,
        )
        return {**chosen, "status": "RESERVED"}

    async with db.connection() as conn:
        return await once(conn, member_id, key, request_hash, work)


async def _reserve(
    conn: AsyncConnection,
    *,
    member_id: str,
    participant_id: str,
    can_use: bool,
    coupon_id: str | None,
    point_amount: int,
) -> dict:
    """앞의 예약을 풀고 새로 잡는다. 부르는 쪽이 회원 줄을 먼저 잠근다."""
    await release_benefits(conn, participant_id)
    coupon_amount = 0
    if coupon_id or point_amount:
        if not can_use:
            raise _not_applicable("앱으로 결제하는 같이 타기에만 쓸 수 있습니다.")
        chosen = []
        if coupon_id:
            coupon_amount = await benefits.get_available_coupon_amount(
                conn, member_id, coupon_id
            )
            if not coupon_amount:
                raise _not_applicable("쓸 수 없는 쿠폰입니다.")
            chosen.append(("COUPON", coupon_id, coupon_amount))
        if point_amount:
            if point_amount > await benefits.get_point_balance(conn, member_id):
                raise _not_applicable("포인트가 모자랍니다.")
            chosen.append(("POINT", None, point_amount))
        await benefits.reserve_benefits(
            conn,
            member_id,
            None,
            f"{participant_id}:{uuid4().hex}",
            chosen,
            participant_id,
        )
    return {
        "coupon_id": coupon_id or None,
        "coupon_amount_krw": coupon_amount,
        "point_amount": point_amount,
    }


async def release_benefits(conn: AsyncConnection, participant_id: str) -> None:
    """호출이 취소되거나 매칭 없이 끝났을 때 예약한 혜택을 돌려준다.

    여러 번 불러도 한 번만 돌려준다. 정산이 끝나 분담금으로 옮긴 혜택은 건드리지 않는다.
    """
    await benefits.release_call_benefits(conn, [participant_id])


def _can_use(call) -> bool:
    """앱으로 결제하는 같이 타기인지."""
    return call.payment_type == "CARD" and call.mode == "EXTERNAL_POOL"


def _not_applicable(message: str) -> ApiError:
    return ApiError(422, "BENEFIT_NOT_APPLICABLE", message)
