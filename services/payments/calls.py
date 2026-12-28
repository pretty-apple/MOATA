"""호출을 접수하거나 끝낼 때 결제 쪽이 할 일. 호출 담당 코드가 부른다.

받은 conn으로만 저장한다. 커밋, 새 연결, 결제사 호출을 하지 않는다. 그래서 오류를 잡지
않고 그대로 올리면 호출 저장까지 함께 취소된다.
"""

from uuid import uuid4

from psycopg import AsyncConnection

from core.http import ApiError
from payments import benefits
from payments.locks import fetch_one
from payments.schemas import POINT_LIMIT
from payments.service import get_card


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

    await release_benefits(conn, participant_id)
    coupon_amount = 0
    if coupon_id or point_amount:
        if not is_card or saved.mode != "EXTERNAL_POOL":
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
        "method_id": method_id,
        "coupon_id": coupon_id or None,
        "coupon_amount_krw": coupon_amount,
        "point_amount": point_amount,
    }


async def release_benefits(conn: AsyncConnection, participant_id: str) -> None:
    """호출이 취소되거나 매칭 없이 끝났을 때 예약한 혜택을 돌려준다.

    여러 번 불러도 한 번만 돌려준다. 정산이 끝나 분담금으로 옮긴 혜택은 건드리지 않는다.
    """
    await benefits.release_call_benefits(conn, [participant_id])


def _not_applicable(message: str) -> ApiError:
    return ApiError(422, "BENEFIT_NOT_APPLICABLE", message)
