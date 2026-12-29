from datetime import datetime, timedelta
from itertools import pairwise

from backoffice.schemas import PoolQuery
from backoffice.service import RODE, _at, _matching
from core.audit import audit
from core.db import db
from core.http import ApiError
from core.pages import read_page, trip_no
from matching.repository import DECISION

TIME_LIMIT = "5s"
POOL = "pool_id, trip_id, driver_id, status, call_ids, proposed_at, matched_at"
# shortcut: 볼 때마다 제안 전체를 훑는다. 제안이 10만 건을 넘으면 합승 번호를 저장하는 칸을 만든다
POOLS = """from (
    with recursive events as materialized (select proposal_id, min(event_no) as first_no, min(created_at) as created_at from dispatch_events group by proposal_id),
    offers as materialized (select proposal_id, array_agg(call_id order by call_id) as call_ids from offer_parties group by proposal_id),
    chain as (
      select p.proposal_id, p.proposal_id as root_id, array[coalesce(e.first_no, 0)] as path, e.created_at
      from proposals p left join events e using (proposal_id) where p.kind <> 'CHANGE' or p.prior_proposal_id is null
      union all
      select p.proposal_id, c.root_id, c.path || coalesce(e.first_no, 0), e.created_at
      from chain c join proposals p on p.prior_proposal_id = c.proposal_id and p.kind = 'CHANGE' left join events e on e.proposal_id = p.proposal_id),
    pools as (
      select c.root_id, array_agg(c.proposal_id) as proposal_ids, min(c.created_at) as proposed_at, (array_agg(c.proposal_id order by c.path desc, c.proposal_id desc))[1] as last_id,
        (array_agg(t.trip_id order by t.assigned_at desc, t.trip_no desc) filter (where t.trip_id is not null))[1] as trip_id
      from chain c left join offers o using (proposal_id) left join trips t on t.final_proposal_id = c.proposal_id
      group by c.root_id having max(cardinality(o.call_ids)) >= 2)
    select 'pool_' || regexp_replace(q.root_id, '^prop_', '') as pool_id, q.proposal_ids, p.proposal_id, t.trip_id, t.trip_no, s.driver_id, q.proposed_at,
      t.assigned_at as matched_at, coalesce(o.call_ids, '{}') as call_ids,
      case when t.status in ('ASSIGNED', 'IN_PROGRESS') then 'MATCHED' when t.status = 'COMPLETED' then 'COMPLETED' when t.status is not null then 'CLOSED'
        when p.status = 'CONFIRMED' then 'MATCHED' when p.status = 'CLOSED' then 'CLOSED' else 'PROPOSED' end as status
    from pools q left join trips t using (trip_id) join proposals p on p.proposal_id = coalesce(t.final_proposal_id, q.last_id)
    left join shifts s on s.shift_id = coalesce(t.shift_id, p.shift_id) left join offers o on o.proposal_id = p.proposal_id) l"""


def _view(row: tuple) -> dict:
    return {"pool_id": row[0], "trip_id": row[1], "driver_id": row[2], "status": row[3], "call_ids": row[4], "proposed_at": _at(row[5]), "matched_at": _at(row[6])}


async def search_pools(query: PoolQuery) -> dict:
    where, values = _matching(("status = %s", query.status), ("proposed_at >= %s", query.start), ("proposed_at < %s", query.to))
    if keyword := (query.keyword or "").replace(" ", ""):
        where += """ and (%s in (pool_id, trip_id) or trip_no::text = %s
            or proposal_ids && array(select o.proposal_id from offer_parties o join calls c using (call_id) where %s in (c.call_id, c.policy_id) or c.call_no::text = %s))"""
        values += [keyword, trip_no(keyword), keyword, keyword.lstrip("0")]
    async with db.connection() as conn, conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        await conn.execute("set local jit = off")
        await conn.execute(f"set local statement_timeout = '{TIME_LIMIT}'")
        return await read_page(conn, query.page, query.size, POOL, f"{POOLS} where true{where}", values, "proposed_at desc nulls last, pool_id", _view)


def _shared(rides: list[tuple[str, datetime | None, datetime | None]]) -> dict:
    result = dict.fromkeys(("shared_started_at", "shared_ended_at", "shared_seconds"))
    if any(at is None for ride in rides for at in ride[1:]):
        return result
    times = sorted({at for ride in rides for at in ride[1:]})
    together = [(start, end) for start, end in pairwise(times) if len({party for party, on, off in rides if on <= start and end <= off}) >= 2]
    if not together:
        return result
    seconds = sum((end - start for start, end in together), timedelta()).total_seconds()
    return {"shared_started_at": _at(together[0][0]), "shared_ended_at": _at(together[-1][1]), "shared_seconds": int(seconds)}


async def read_pool(operator_id: str, pool_id: str) -> dict:
    async with db.connection() as conn, conn.transaction():
        await conn.execute("set transaction isolation level repeatable read")
        await conn.execute("set local jit = off")
        await conn.execute(f"set local statement_timeout = '{TIME_LIMIT}'")
        row = await (await conn.execute(f"select {POOL}, proposal_id {POOLS} where pool_id = %s", (pool_id,))).fetchone()
        if not row:
            raise ApiError(404, "POOL_NOT_FOUND", "합승 이력을 찾을 수 없습니다.")
        await audit(conn, operator_id, "TRIP_READ", None, "POOL", pool_id)
        offers = await (await conn.execute(
            f"select o.call_id, {DECISION}, o.replied_at, c.policy_id from offer_parties o join proposals p using (proposal_id) join calls c using (call_id)"
            " where o.proposal_id = %s order by o.call_id", (row[7],))).fetchall()
        rides = await (await conn.execute(
            f"select y.trip_party_id, p.boarded_at, p.alighted_at from trip_parties y join trips t using (trip_id) join trip_passengers p using (trip_party_id)"
            f" where y.trip_id = %s and {RODE} and p.status <> 'NO_SHOW'", (row[1],))).fetchall()
    return {**_view(row), "consents": [{"call_id": o[0], "decision": o[1], "replied_at": _at(o[2]) if o[1] else None} for o in offers],
            **_shared(rides), "policy_id": offers[0][3] if offers else None}
