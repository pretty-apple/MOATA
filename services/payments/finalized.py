"""본인 분담금이 확정됐다는 이벤트(실시간 통신 명세서 4.4 settlement.finalized).

일행 전체가 아니라 본인에게만 보낸다. 금액은 넣지 않고 앱이 영수증을 다시 읽는다.
"""

from psycopg import AsyncConnection

from core.outbox import add_event
from payments.locks import fetch_one


async def add_finalized_event(conn: AsyncConnection, share_id: str) -> None:
    """분담금을 청구 상태로 바꾸는 트랜잭션 안에서 부른다. 보류했으면 부르지 않는다."""
    share = await fetch_one(
        conn,
        "select tp.trip_id, s.order_id from order_shares s join orders using (order_id)"
        " join trip_parties tp using (trip_party_id) where s.share_id = %s",
        (share_id,),
    )
    await add_event(
        conn,
        "settlement.finalized",
        "SHARE",
        share_id,
        {"trip_id": share.trip_id, "order_id": share.order_id, "share_id": share_id},
    )
