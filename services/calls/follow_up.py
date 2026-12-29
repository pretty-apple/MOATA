"""끝난 호출을 이어서 다시 부른 호출(calls.parent_call_id). 원호출 하나에 하나만 둔다.

예약 신청과 즉시 호출 접수가 함께 쓴다. 둘 다 회원 줄을 잠근 뒤 find_follow_up을 다시
불러, 동시에 와도 먼저 저장한 하나만 남기고 늦은 쪽에는 그 하나를 돌려준다.
"""

from collections.abc import Collection

from psycopg import AsyncConnection

from core.http import ApiError
from dispatch.repository import row


async def find_follow_up(
    conn: AsyncConnection,
    member_id: str,
    parent_call_id: str,
    statuses: Collection[str],
    *,
    must_be_reserved: bool = False,
) -> str | None:
    """이미 이어진 호출의 ID. 아직 없으면 None.

    내가 대표로 부른 호출이 아니거나 이어 부를 수 없는 상태면 400이다. 둘을 나누면 남의
    호출이 있는지가 드러난다.
    """
    parent = await row(
        conn,
        "select c.status, c.scheduled_at, n.call_id as follow_up_id from calls c join"
        " party_members m using (party_id) left join calls n on n.parent_call_id ="
        " c.call_id where c.call_id = %s and m.member_id = %s and m.role ="
        " 'REPRESENTATIVE'",
        parent_call_id,
        member_id,
    )
    if (
        not parent
        or parent["status"] not in statuses
        or must_be_reserved
        and parent["scheduled_at"] is None
    ):
        raise ApiError(400, "INVALID_REQUEST", "다시 부를 수 없는 호출입니다.")
    return parent["follow_up_id"]


def follow_up_exists() -> ApiError:
    """이어진 호출이 있지만 이 회원에게 보여 줄 수 없을 때."""
    return ApiError(409, "FOLLOW_UP_CALL_EXISTS", "이미 다시 호출했습니다.")
