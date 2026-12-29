"""만료 정리. 한 건씩 짧은 트랜잭션으로 처리하고, 잠근 뒤 다시 확인하므로 여러 대가 같이 돌아도 한 번만 반영된다.

배차가 맡은 제안만 닫는다. 단독·일행 전용은 처음부터, 동승은 매칭이 넘긴 뒤부터다. 그 전의 동승 제안은 매칭이 닫으면서 release를 부른다.
"""
import logging

from psycopg import AsyncConnection

from dispatch import repository as repo

log = logging.getLogger("uvicorn.error")

# 확보한 뒤 호출의 대기 한도가 앞당겨졌으면 아직 지나지 않았어도 골라 마감을 함께 줄이고, 한도가 사라졌으면 바로 닫는다
SENT = f"select 1 from dispatch_events h where h.proposal_id = p.proposal_id and h.version = p.version and h.kind = '{repo.HANDOFF}'"
# 단독 예약은 저장한 한도가 접수·승차 시각에서 분 내림한 그대로일 때만 승차 시각까지 기다린다. 따로 앞당긴 한도는 그대로 지킨다
WAIT_UNTIL = """case when c.wait_limit_at is null then '-infinity'
                   when c.mode is distinct from 'SOLO' or c.scheduled_at is null then c.wait_limit_at
                   when k.wait_limit = floor(extract(epoch from c.scheduled_at - c.requested_at) / 60)
                    and c.wait_limit_at = c.requested_at + k.wait_limit * interval '1 minute' then c.scheduled_at
                   else least(c.wait_limit_at, c.scheduled_at) end"""
HELD = f"""
    with held as (
      select p.proposal_id, r.expires_at,
             x.rep_by is null or p.status = 'DRIVER_PENDING' and not exists ({SENT} and h.notified_at is null) as is_ours,
             not coalesce((select min(q.attempt_no) = 1 and max(q.attempt_no) = count(*)
                 and coalesce(min(q.attempt_no) filter (where q.closed_at is null) = max(q.attempt_no), true)
               from driver_requests q where q.proposal_id = p.proposal_id), x.rep_by is null)
               or x.rep_by is not null and not exists ({SENT})
               or p.status = 'DRIVER_PENDING' and exists (select 1 from driver_requests q
                 where q.proposal_id = p.proposal_id and q.decision = 'ACCEPTED') as is_torn,
             (select min(q.expires_at) from driver_requests q where q.proposal_id = p.proposal_id and q.closed_at is null and q.decision is null) as reply_by,
             case when p.status = 'REP_PENDING' then x.rep_by end as rep_by,
             least(x.secure_by, x.quote_until, p.pickup_at, (select min({WAIT_UNTIL})
               from offer_parties o join calls c using (call_id) left join call_conditions k using (call_id)
              where o.proposal_id = p.proposal_id)) as sooner
        from proposals p join dispatch_context x using (proposal_id) join reservations r using (proposal_id)
       where p.status in ('REP_PENDING', 'DRIVER_PENDING') and r.status = 'HELD'
    )
    select proposal_id from held where """
OVERDUE = "least(expires_at, sooner, rep_by) <= clock_timestamp()"
OURS_DUE = f"{HELD}is_ours and (is_torn or {OVERDUE} or reply_by <= clock_timestamp() or sooner < expires_at) order by least(expires_at, sooner, reply_by), proposal_id limit %s"


async def find_due(conn: AsyncConnection) -> set[str]:
    """기한이 지났는데 아직 차나 칸을 쥐고 있는 제안. 매칭이 닫을 제안도 들어 있다."""
    return {p["proposal_id"] for p in await repo.rows(conn, HELD + OVERDUE)}


async def find_late_requests(conn: AsyncConnection) -> set[str]:
    """기사의 응답 시간이 지났는데 아직 닫지 않은 요청이 있는 제안. 그 기사는 곧 풀리지만 조는 계속 차가 필요하다."""
    return {q["proposal_id"] for q in await repo.rows(conn, "select proposal_id from driver_requests where closed_at is null and decision is null"
                                                            " and expires_at <= clock_timestamp()")}


async def has_ours_due(conn: AsyncConnection) -> bool:
    """settle이 정리할 제안이 있는지."""
    return await repo.row(conn, OURS_DUE, 1) is not None


async def settle(conn: AsyncConnection, limit: int = 100) -> int:
    """기한이 지난 제안과 기사 요청을 닫는다. 이미 처리된 것은 세지 않는다."""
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
        p, now = await repo.load_current(conn, proposal_id)
        if not p or not repo.is_ours(p) or p["status"] not in repo.ACTIVE:
            return False
        if repo.is_torn(p):
            return await repo.close_proposal(conn, p, "RECHECK_FAILED", now, "HANDOFF_LOST")
        if any(c["wait_limit_at"] is None for c in p["calls"].values()):
            return await repo.close_proposal(conn, p, "RECHECK_FAILED", now, "MISSING_LIMIT")
        await repo.shorten(conn, p, now)
        if now >= p["expires_at"]:
            return await repo.close_proposal(conn, p, "RECHECK_FAILED", now, "HOLD_EXPIRED")
        attempt = repo.open_attempt_of(p)
        if not attempt or now < attempt["expires_at"]:
            return False
        await repo.close_attempt(conn, p, attempt, "TIMEOUT", now)
        await repo.note(conn, p, "DRIVER_TIMEOUT", "SYSTEM", now)
        return True
