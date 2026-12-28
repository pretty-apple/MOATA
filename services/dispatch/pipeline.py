"""dev의 배차 엔진을 순서대로 부르는 내부 경로. 워커와 라우터는 아직 이 모듈을 부르지 않는다.

connect()는 새 연결을 주는 async context manager다(db.connection).
"""
from contextlib import asynccontextmanager
from functools import partial
from uuid import UUID

from psycopg import AsyncConnection

from dispatch import cancel, commands, engine_adapter, expiry, finalize, match_state, matching_port, quoting, recovery, registration, search, service
from dispatch import supply, views
from dispatch import repository as repo
from dispatch.selection import PREPARE_PROPOSAL
from fares import quotes
from matching import proposals

PROPOSE = engine_adapter.proposer(matching_port.Selected, matching_port.propose)


def link_dispatch() -> None:
    """안 부른 프로세스에서는 대표 동의가 503이다."""
    proposals.connect_dispatch(matching_port.DispatchPort())


def configure_eta(estimate, cost_version: str | None) -> None:
    supply.source = engine_adapter.eta_source(estimate, cost_version)


@asynccontextmanager
async def process(estimate=None, cost_version: str | None = None):
    """API·워커 프로세스의 수명 동안 연결하고, 끝날 때 되돌린다."""
    link_dispatch()
    configure_eta(estimate, cost_version)
    try:
        yield
    finally:
        proposals.connect_dispatch(None)
        supply.source = None


async def offer(connect, job_id: str, call_ids: list[str], places: dict, costs: dict, seconds: int = 5) -> dict:
    """대기 호출 → 작업 등록 → 매칭·선택 → 견적 → 제안과 확보. 같은 job_id로 다시 부르면 저장한 것에서 이어 간다."""
    if supply.source is None:
        return service.rejected("ROUTE_COST_UNKNOWN")
    async with connect() as conn:
        job = await _job(conn, job_id)
        if job and not _is_same_input(job["request_body"], call_ids, places, costs):
            return service.rejected("JOB_ID_REUSED")
        if not job:
            request, expected = await registration.prepare(conn, job_id, call_ids, places, costs, seconds)
            done = await registration.register_open(conn, request, expected, search.waiting_groups)
            if done["outcome"] != "APPLIED":
                return done
            job = await _job(conn, job_id)
        return await _advance(conn, job_id, job)


async def _advance(conn: AsyncConnection, job_id: str, job: dict) -> dict:
    request = job["request_body"]
    zones = await _zones(conn, request)
    selection = job["selection_body"]
    if not selection:
        async def state():
            return await match_state.load_state(conn, job_id, await supply.load(conn, zones))
        done = await matching_port.find_matches(conn, request, state)
        if done["outcome"] not in ("APPLIED", "REPLAY"):
            return done
        selection = done["data"]
    if selection["action"] != PREPARE_PROPOSAL:
        return service.result("APPLIED", {"selection": selection, "proposals": []})
    replies = [await quoting.propose_pool(conn, job_id, chosen["candidate_id"], quotes.make_quote, PROPOSE, await supply.load(conn, zones))
               for chosen in selection["selected"]]
    return service.result("APPLIED", {"selection": selection, "proposals": replies})


def _is_same_input(request: dict, call_ids: list[str], places: dict, costs: dict) -> bool:
    stored = {c["call_id"]: c["pickup_candidates"] for c in request["calls"]}
    riders = {p["participant_id"]: p["dropoff_id"] for s in request["party_snapshots"] for p in s["participants"]}
    return (sorted(call_ids) == sorted(stored) and all(places.get(i) == stored[i] for i in stored)
            and (costs["route_cost_version"], costs["route_costs"]) == (request["route_cost_version"], request["route_costs"])
            and all(costs["dropoff_ids"].get(i) == d for i, d in riders.items()))


async def _job(conn: AsyncConnection, job_id: str) -> dict | None:
    async with conn.transaction():
        return await repo.row(conn, "select request_body, result_body, selection_body from dispatch_jobs where job_id = %s", job_id)


async def _zones(conn: AsyncConnection, request: dict) -> list[str]:
    points = [p["pickup_point_id"] for c in request["calls"] for p in c["pickup_candidates"]]
    async with conn.transaction():
        return [z["zone_id"] for z in await repo.rows(
            conn, "select zone_id from dispatch_pickup_policy where pickup_point_id = any(%s) order by zone_id", points)]


async def resume(connect, cost_version: str, after: str = "", limit: int = 20) -> tuple[dict, str]:
    """등록해 두고 제안까지 못 간 일반 합승 작업을 이어 간다. 새 작업은 만들지 않는다."""
    async def fetch(after, limit):
        async with connect() as conn, conn.transaction():
            return [r["job_id"] for r in await repo.rows(
                conn, "select j.job_id from dispatch_jobs j where j.job_id > %s and j.basis is not null"
                " and (j.request_body->>'deadline')::timestamptz > clock_timestamp() and j.request_body->>'route_cost_version' = %s"
                " and jsonb_array_length(j.request_body->'calls') > 1"
                " and (j.selection_body is null or j.selection_body->>'action' = %s)"
                " and exists (select 1 from calls c where c.dispatch_job_id = j.job_id and c.status = 'REQUESTED')"
                " and not exists (select 1 from calls c where c.dispatch_job_id = j.job_id"
                "   and (c.scheduled_at is not null or c.mode <> 'EXTERNAL_POOL')) order by j.job_id limit %s",
                after, cost_version, PREPARE_PROPOSAL, limit)]

    async def handle(job_id):
        if supply.source is None:
            return None
        async with connect() as conn:
            job = await _job(conn, job_id)
            ours = await _still_ours(conn, job_id, job)
            return await _advance(conn, job_id, ours) if ours else None
    return await recovery.each(fetch, handle, str, after, limit)


async def _still_ours(conn: AsyncConnection, job_id: str, job: dict) -> dict | None:
    """이어 갈 수 있는 작업. 선택이 있으면 두 호출을 아직 맡은 후보만 남긴다."""
    asked = {c["call_id"]: (c["version"], c["party_route_version"]) for c in job["request_body"]["calls"]}
    async with conn.transaction():
        owned = {r["call_id"]: (r["version"], r["route_version"]) for r in await repo.rows(
            conn, "select c.call_id, c.version, p.route_version from calls c join parties p using (party_id)"
            " where c.dispatch_job_id = %s and c.status = 'REQUESTED'", job_id)}
    groups = await search.waiting_groups(conn, job_id)
    if any(asked.get(i) != versions for i, versions in owned.items()) or not owned.keys() <= set(groups["open"]):
        return None
    selection = job["selection_body"]
    if not selection:
        return job if owned.keys() == asked.keys() else None
    kept = [chosen for chosen in selection["selected"]
            if {c["call_id"] for c in service.find_selected(job, chosen["candidate_id"])[0]["calls"]} <= owned.keys()]
    return {**job, "selection_body": {**selection, "selected": kept}} if kept else None


def recovery_ports(connect) -> recovery.Ports:
    async def close_expired():
        async with connect() as conn:
            return await proposals.close_expired(conn)

    async def settle():
        async with connect() as conn:
            return await expiry.settle(conn) + await cancel.close_expired_waiting(conn)

    async def pending_handoffs(after, limit):
        async with connect() as conn, conn.transaction():
            return [r["proposal_id"] for r in await repo.rows(
                conn, "select distinct proposal_id from dispatch_events where kind = %s and notified_at is null and proposal_id > %s"
                " order by proposal_id limit %s", repo.HANDOFF, after, limit)]

    async def pending_follow_ups(after, limit):
        async with connect() as conn, conn.transaction():
            found = await repo.rows(
                conn, "select p.proposal_id, p.version, coalesce(max(q.attempt_no), 0) as last_no from proposals p"
                " join dispatch_context x using (proposal_id) left join driver_requests q using (proposal_id)"
                " where p.status = 'DRIVER_PENDING' and p.proposal_id > %s"
                " and not exists (select 1 from driver_requests o where o.proposal_id = p.proposal_id and o.closed_at is null and o.decision is null)"
                " and not exists (select 1 from dispatch_events e where e.proposal_id = p.proposal_id and e.kind = %s and e.notified_at is null)"
                " group by p.proposal_id, p.version order by p.proposal_id limit %s", after, repo.HANDOFF, limit)
        return [(r["proposal_id"], r["version"], r["last_no"]) for r in found]

    async def collect_supply(proposal_id):
        async with connect() as conn:
            return await supply.load(conn, proposal_id=proposal_id)

    return recovery.Ports(close_expired, settle, pending_handoffs, collect_supply,
                          engine_adapter.consume_port(connect, proposals.consume_next), pending_follow_ups,
                          engine_adapter.open_port(connect, service.open_attempt))


async def driver_current(connect, driver_id: str) -> dict:
    async with connect() as conn:
        return await views.driver_current(conn, driver_id, engine_adapter.request_viewer(service.request_view), views.trip_view)


async def driver_respond(connect, driver_id: str, proposal_id: str, body: dict, key: UUID, request_hash: str, started: float) -> dict:
    async def collect_supply(proposal_id, driver_id):
        async with connect() as other:
            return await supply.load(other, proposal_id=proposal_id, driver_id=driver_id)

    async with connect() as conn:
        return await commands.respond(conn, driver_id, proposal_id, body, key, request_hash, reply_driver=partial(service.reply_driver, with_shift=True),
                                      collect_supply=collect_supply, stale=finalize.EvidenceStale, started=started)


async def assignment(connect, member_id: str, call_id: str) -> dict:
    async with connect() as conn:
        return await views.assignment(conn, member_id, call_id)
