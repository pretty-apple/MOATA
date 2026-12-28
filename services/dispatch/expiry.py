"""만료 정리. 한 건씩 짧은 트랜잭션으로 처리하고, 잠근 뒤 다시 확인하므로 여러 대가 같이 돌아도 한 번만 반영된다.

배차가 직접 만든 제안(단독·일행 전용)만 닫는다. 대표 동의를 받는 동승 제안은 매칭이 닫으면서 release를 부른다.
"""
import logging

from psycopg import AsyncConnection

from dispatch import repository as repo

log = logging.getLogger("uvicorn.error")

# 확보한 뒤 호출의 대기 한도가 앞당겨졌으면 아직 지나지 않았어도 골라 마감을 함께 줄이고, 한도가 사라졌으면 바로 닫는다
HELD = """
    with held as (
      select p.proposal_id, x.rep_by is null as is_ours, r.expires_at, case when p.status = 'REP_PENDING' then x.rep_by end as rep_by,
             least(x.secure_by, x.quote_until, p.pickup_at, (select min(coalesce(c.wait_limit_at, '-infinity'))
               from offer_parties o join calls c using (call_id) where o.proposal_id = p.proposal_id)) as sooner
        from proposals p join dispatch_context x using (proposal_id) join reservations r using (proposal_id)
       where p.status in ('REP_PENDING', 'DRIVER_PENDING') and r.status = 'HELD'
    )
    select proposal_id from held where """
OVERDUE = "least(expires_at, sooner, rep_by) <= clock_timestamp()"
OURS_DUE = f"{HELD}is_ours and ({OVERDUE} or sooner < expires_at) order by least(expires_at, sooner), proposal_id limit %s"


async def find_due(conn: AsyncConnection) -> set[str]:
    """기한이 지났는데 아직 차나 칸을 쥐고 있는 제안. 매칭이 닫을 제안도 들어 있다."""
    return {p["proposal_id"] for p in await repo.rows(conn, HELD + OVERDUE)}


async def has_ours_due(conn: AsyncConnection) -> bool:
    """settle이 정리할 제안이 있는지."""
    return await repo.row(conn, OURS_DUE, 1) is not None


async def settle(conn: AsyncConnection, limit: int = 100) -> int:
    """기한이 지난 제안을 닫는다. 이미 처리된 것은 세지 않는다."""
    async with conn.transaction():
        found = await repo.rows(conn, OURS_DUE, limit)
    count = 0
    for key in found:
        try:
            count += await _expire(conn, key["proposal_id"])
        except repo.DispatchLost:
            log.exception("배차 제안 %s를 정리하지 못함", key["proposal_id"])
    return count


async def _expire(conn: AsyncConnection, proposal_id: str) -> bool:
    async with conn.transaction():
        await repo.lock(conn)
        p, now = await repo.load_proposal(conn, proposal_id), await repo.clock(conn)
        if not p or p["rep_by"] or p["status"] not in repo.ACTIVE:
            return False
        if any(c["wait_limit_at"] is None for c in p["calls"].values()):
            return await repo.close_proposal(conn, p, "RECHECK_FAILED", now, "MISSING_LIMIT")
        await repo.shorten(conn, p, now)
        return now >= p["expires_at"] and await repo.close_proposal(conn, p, "RECHECK_FAILED", now, "HOLD_EXPIRED")
