"""예약한 호출의 예약료와 취소 수수료.

예약료는 운행이 끝나면 정산이 분담금에 넣는다. 취소하면 받지 않는다.
"""

from datetime import datetime

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

BOOKING_FEE_KRW = 2000


async def save_cancel_fee(
    conn: AsyncConnection,
    *,
    trip_party_id: str,
    ride_id: str,
    policy_id: str,
    fee: int,
    canceled_at: datetime,
) -> None:
    """배차 뒤 취소한 승객이 낼 수수료. 승객은 다른 분담금처럼 앱에서 결제한다.

    호출을 취소하는 트랜잭션 안에서 부른다. 한 호출에는 주문이 하나뿐이라 두 번 청구되지
    않는다. 정산은 끝난 운행만 보므로 취소한 운행을 다시 청구하지 않는다.
    """
    created = await conn.execute(
        "insert into orders (trip_party_id, policy_id, base_fare, final_fare, status,"
        " billed_at) values (%s, %s, %s, %s, 'BILLED', %s) returning order_id",
        (trip_party_id, policy_id, fee, fee, canceled_at),
    )
    order_id = (await created.fetchone())[0]
    basis = {"before_cap": fee, "cap": None, "payment_type": "CARD"}
    await conn.execute(
        "insert into order_shares (order_id, ride_id, amount, effective_amount,"
        " cancel_fee, basis, settlement_status) values (%s, %s, %s, %s, %s, %s,"
        " 'BILLED')",
        (order_id, ride_id, fee, fee, fee, Jsonb(basis)),
    )
