from datetime import datetime

from psycopg import AsyncConnection, Rollback

from dispatch import repository as repo
from dispatch import search, service
from dispatch.basis import JobBasis


async def prepare(conn: AsyncConnection, job_id: str, call_ids: list[str], places: dict, costs: dict, seconds: int) -> tuple[search.MatchRequest, dict]:
    expected = await search.expected_versions(conn, call_ids)
    if not call_ids or len(set(call_ids)) != len(call_ids) or set(expected) != set(call_ids):
        raise ValueError("CALL_NOT_FOUND")
    return await search.new_request(conn, job_id, call_ids, places, costs, seconds), expected


async def register_open(conn: AsyncConnection, request: dict, expected: dict, waiting_groups, *, basis: JobBasis | None = None) -> dict:
    """waiting_groups(conn) -> {"open": [호출], "kept": [[호출, 호출]]}는 #106 search.waiting_groups다."""
    async with conn.transaction() as tx:
        await repo.lock(conn)
        if await repo.row(conn, "select 1 from dispatch_jobs where job_id = %s", request.get("job_id")):
            return await service.register_job(conn, request, expected, basis=basis)
        if error := await _recheck(conn, request, waiting_groups):
            return service.rejected(error)
        done = await service.register_job(conn, request, expected, basis=basis)
        if done["outcome"] != "APPLIED" or not await _is_expired(conn, request):
            return done
        raise Rollback(tx)
    return service.rejected("JOB_EXPIRED")


async def _is_expired(conn: AsyncConnection, request: dict) -> bool:
    return datetime.fromisoformat(request["deadline"]) <= await repo.clock(conn)


async def _recheck(conn: AsyncConnection, request: dict, waiting_groups) -> str | None:
    call_ids, now = {c["call_id"] for c in request["calls"]}, await repo.clock(conn)
    if not call_ids:
        return "CALL_CHANGED"
    if await _is_expired(conn, request):
        return "JOB_EXPIRED"
    groups = await waiting_groups(conn)
    if not call_ids <= set(groups["open"]) or any(call_ids & set(pair) for pair in groups["kept"]):
        return "GROUP_CHANGED"
    if await repo.row(conn, "select 1 from calls c join dispatch_jobs j on j.job_id = c.dispatch_job_id"
                            " where c.call_id = any(%s) and (j.request_body->>'deadline')::timestamptz > %s", list(call_ids), now):
        return "CALL_OWNED"
    return None
