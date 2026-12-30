"""호출 방식을 바꾸다 멈췄을 때 결제 쪽 근거를 확인한다. 배차의 복구 코드가 부른다.

승인이나 취소를 요청하지 않는다. 결과를 모르는 결제가 있으면 결제사에 그 거래를 묻기만
하므로, 응답을 잃은 뒤에 여러 번 불러도 두 번 승인되지 않는다.
"""

import logging
from collections.abc import Awaitable, Callable

from psycopg import AsyncConnection
from psycopg.pq import TransactionStatus

from payments.benefits import list_call_benefits
from payments.service import recheck_payment

log = logging.getLogger("uvicorn.error")

PAYMENTS = """select p.payment_id, p.status from payments p join order_shares using
      (share_id) join trip_passengers using (ride_id) join party_members using
      (participant_id) join calls c using (party_id)
    where c.call_id = any(%s) and p.status <> 'FAILED' order by p.payment_id"""
PEOPLE = """select c.call_id, c.payment_type, m.participant_id, m.method_id, exists
      (select 1 from payment_methods k where k.method_id = m.method_id and k.member_id
       = m.member_id) as is_own_card
    from calls c join party_members m using (party_id)
    where c.call_id = any(%s) and (m.invite_status = 'ACCEPTED' or c.call_id = %s)"""


async def check_switched_payment(
    conn: AsyncConnection,
    old_call_id: str,
    new_call_id: str,
    recheck: Callable[[str], Awaitable[None]] = recheck_payment,
) -> str:
    """후속 호출의 배차를 이어 가도 되는지. 트랜잭션 밖에서 부른다.

    MATCHED: 두 호출에 남은 결제가 없고, 앞 호출의 혜택이 모두 풀렸고, 새 호출의
    참여자마다 본인 카드가 저장돼 있다. NOT_REQUIRED: 기사에게 직접 내는 호출이다.
    UNCLEAR: 어느 하나라도 확인하지 못했다.
    """
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("결제사에 묻는 동안 잠금을 쥐지 않게 트랜잭션 밖에서 부른다")
    both = [old_call_id, new_call_id]
    # 배차 전의 호출에는 결제가 없어야 한다. 있으면 결제사에 물어 결과부터 정한다
    for payment_id, status in await _fetch(conn, PAYMENTS, both):
        if status == "APPROVED":
            return "UNCLEAR"
        try:
            await recheck(payment_id)
        except Exception as e:
            log.warning("전환 결제 확인 실패 %s: %s", payment_id, type(e).__name__)
            return "UNCLEAR"
    async with conn.transaction():
        if await _fetch(conn, PAYMENTS, both):
            return "UNCLEAR"
        people = await _fetch(conn, PEOPLE, both, old_call_id)
        # 바꾼 뒤의 혼자 타기와 일행끼리에는 혜택을 쓸 수 없다. 어느 쪽에도 남으면 안 된다
        if any([await list_call_benefits(conn, person[2]) for person in people]):
            return "UNCLEAR"
    new = [person for person in people if person[0] == new_call_id]
    if not new:
        return "UNCLEAR"
    if new[0][1] != "CARD":
        return "UNCLEAR" if any(person[3] for person in new) else "NOT_REQUIRED"
    # 접수한 뒤에 지운 카드도 본인 카드면 된다. 다른 호출도 카드를 지웠다고 배차를 멈추지 않는다
    return "MATCHED" if all(person[4] for person in new) else "UNCLEAR"


async def _fetch(conn: AsyncConnection, query: str, *values) -> list[tuple]:
    async with conn.transaction():
        return await (await conn.execute(query, values)).fetchall()
