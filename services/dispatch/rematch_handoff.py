"""상한 유지 재탐색 의뢰를 커밋 뒤에 등록하는 쪽(03)에 넘긴다 (#294).

의뢰는 따로 적지 않는다. 운행을 푼 트랜잭션이 남긴 값(REQUESTED, 작업 없음, 새 세대, PARTY_REMATCH로 끝난 운행)이 곧 의뢰다.
그래서 해제가 되돌아가면 의뢰도 없고, 등록이 실패하면 다음 차례에 다시 나온다. 작업이 붙으면 빠진다.
"""
from psycopg import AsyncConnection

from dispatch import recovery, search
from dispatch import repository as repo

PENDING = ("select c.call_id, c.dispatch_generation from calls c where c.call_id = any(%s) and c.call_id > %s"
           f" and exists (select 1 from {search.REMATCH_LAST}) order by c.call_id limit %s")


async def pending(conn: AsyncConnection, after: str = "", limit: int = 20) -> list[tuple[str, int]]:
    """등록을 기다리는 (호출, 세대). 지금 조합할 수 있는 호출만 나오므로 기한이 지났거나 작업이 맡은 것은 없다."""
    async with conn.transaction():
        await repo.lock(conn)  # 두 번 읽는 사이에 작업이 붙으면 남이 맡은 호출이 새 세대로 나간다. 등록도 이 잠금을 쥐고 붙인다
        waiting = (await search.waiting_groups(conn))["open"]
        return [(r["call_id"], r["dispatch_generation"]) for r in await repo.rows(conn, PENDING, waiting, after, limit)]


async def hand_off(connect, register, after: str = "", limit: int = 20) -> tuple[dict, str]:
    """({호출: 등록 결과}, 다음 시작점). register(call_id, generation)은 이번에 못 하면 None을 준다.

    register는 잠금 안에서 세대가 그대로인지 확인해야 한다(register_job의 expected). 하나가 실패해도 뒤의 건은 넘긴다.
    """
    async def fetch(after, limit):
        async with connect() as conn:
            return await pending(conn, after, limit)
    return await recovery.each(fetch, lambda item: register(*item), lambda item: item[0], after, limit)
