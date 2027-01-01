"""dev의 배차 엔진을 순서대로 부르는 내부 경로. 라우터는 아직 이 모듈을 부르지 않고, start_solo는 워커에도 연결하지 않았다.

connect()는 새 연결을 주는 async context manager다(db.connection).
"""
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from functools import partial
from typing import NamedTuple
from uuid import UUID, uuid4

from psycopg import AsyncConnection

from dispatch import cancel, commands, engine_adapter, expiry, finalize, group_rematch, match_state, matching_port, party_flow, quoting, recovery
from dispatch import registration, search, service
from dispatch import reservation_quote, solo_candidate, solo_inputs, solo_resume, supply, views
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


HELD_BACK = """
    select j.job_id, c.call_id from dispatch_jobs j join calls c on c.dispatch_job_id = j.job_id
     where j.job_id > %s and j.request_body ? 'reservation' and c.status = 'REQUESTED' and c.active_proposal_id is null
       and clock_timestamp() < c.scheduled_at
     order by j.job_id limit %s"""


async def hold_reservations(connect, sources: "SoloSources | SoloPerCall | None", after: str = "", limit: int = 20) -> tuple[dict, str]:
    """등록해 둔 예약 작업(#343)을 견적·확보까지 잇는다 (#347). 기사 요청과 만료 정리는 기존 recovery 주기가 한다.

    sources는 즉시 단독과 같은 모양이지만 area.until이 승차 시각의 정차 끝까지 닿아야 한다.
    """
    if sources is None or None in sources or supply.source is None:
        return {}, after

    async def fetch(after, limit):
        async with connect() as conn, conn.transaction():
            return [(r["job_id"], r["call_id"]) for r in await repo.rows(conn, HELD_BACK, after, limit)]

    async def handle(item):
        job_id, call_id = item
        async with connect() as conn:
            made = await sources.build(conn, call_id) if isinstance(sources, SoloPerCall) else sources
            if made is None or None in made:
                return None

            async def make_quote(basis):
                async with conn.transaction():
                    return await quotes.make_quote(conn, basis)

            area = await made.area(call_id)
            given = await supply.load(conn, (area or {}).get("zone_ids") or [])
            return await reservation_quote.hold(conn, job_id, area, made.walks, made.legs, made.cost_version, make_quote, given, made.is_current)
    return await recovery.each(fetch, handle, lambda item: item[0], after, limit)


async def resume(connect, cost_version: str, after: str = "", limit: int = 20) -> tuple[dict, str]:
    """등록해 두고 제안까지 못 간 합승 작업을 이어 간다. 기사가 취소해 유지하는 조(#293)도 두 대표에게 다시 묻는다. 새 작업은 만들지 않는다."""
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
    if any(asked.get(i) != versions for i, versions in owned.items()) or not group_rematch.can_propose(groups, owned, job_id):
        return None
    selection = job["selection_body"]
    if not selection:
        return job if owned.keys() == asked.keys() else None
    kept = [chosen for chosen in selection["selected"]
            if {c["call_id"] for c in service.find_selected(job, chosen["candidate_id"])[0]["calls"]} <= owned.keys()]
    return {**job, "selection_body": {**selection, "selected": kept}} if kept else None


class SoloSources(NamedTuple):
    """즉시 단독의 공급자 한 벌. 하나라도 없으면 시작하지 않는다. 운영 조립은 시연값으로 채우지 않는다."""
    area: Callable[[str], Awaitable[dict | None]]  # 호출 → {zone_ids, until}
    walks: Callable
    legs: Callable
    cost_version: Callable
    seconds: int  # 작업 수명
    is_current: Callable  # async (비용 버전, 유효기한) → 확보를 저장하기 직전에도 쓸 수 있는지


class SoloPerCall(NamedTuple):
    """호출마다 공급자를 새로 만든다. 등록과 확보 직전에 build(conn, call_id)를 부르며 None이면 그 호출은 보류한다."""
    build: Callable  # async (conn, call_id) -> SoloSources | None. conn은 트랜잭션 밖이다
    cost_version: Callable  # 도착 시각 조회가 읽는 지금 비용 버전


DEMO_CALL = """
    select c.version, c.wait_limit_at, c.scheduled_at, st_y(c.origin::geometry) as lat, st_x(c.origin::geometry) as lng, k.zone_id
      from calls c join call_conditions k using (call_id) where c.call_id = %s"""
DEMO_ZONES = """
    select z.zone_id, z.event_venue_id, d.pickup_point_id, st_y(z.location::geometry) as lat, st_x(z.location::geometry) as lng
      from zones z join dispatch_pickup_policy d using (zone_id) where z.zone_id = any(%s)"""


def demo_sources(sheet: Mapping, costs: Callable, cost_version: Callable, seconds: int) -> SoloPerCall:
    """시연 전용. 부르는 쪽이 명시해 넘긴 읽기 전용 자료만 쓰며, 없거나 지금 DB와 다르면 그 호출을 보류한다.

    sheet = {call_id: {version, origin: {lat, lng}, event_venue_id, valid_until, walk_limit_seconds?,
             spots: [{zone_id, pickup_point_id, lat, lng, status: OK|NO_ROUTE, walk_seconds, source: ROUTE}]}}
    costs(최초 대기 마감) -> legs, cost_version, is_current를 가진 것(#288 traffic_source). 호출마다 새로 만든다.
    """
    async def build(conn: AsyncConnection, call_id: str) -> SoloSources | None:
        entry = sheet.get(call_id)
        if not entry:
            return None
        async with conn.transaction():
            call = await repo.row(conn, DEMO_CALL, call_id)
            ids = [s.get("zone_id") for s in entry.get("spots") or []]
            zones = {z["zone_id"]: z for z in await repo.rows(conn, DEMO_ZONES, ids)}
            now = await repo.clock(conn)
        spots = _demo_spots(entry, call, zones, now)
        if not spots:
            return None
        cost = costs(call["wait_limit_at"])
        area = {"zone_ids": [s["zone_id"] for s in spots], "until": min(entry["valid_until"], call["wait_limit_at"])}
        return SoloSources(partial(_demo_area, area), partial(_demo_walks, (call["lat"], call["lng"]), spots), cost.legs,
                           cost.cost_version, seconds, cost.is_current)
    return SoloPerCall(build, cost_version)


def _demo_spots(entry: Mapping, call: dict | None, zones: dict, now: datetime) -> list | None:
    """자료가 지금 호출·구역과 맞을 때만 쓸 지점을 준다. 직접 고른 구역은 그곳만, 자동 탐색은 탐색 한도 안만 남긴다."""
    try:
        if not call or not call["wait_limit_at"] or entry["version"] != call["version"] or not now < entry["valid_until"]:
            return None
        if (entry["origin"]["lat"], entry["origin"]["lng"]) != (call["lat"], call["lng"]):
            return None
        spots = list(entry["spots"])
        if len({s["pickup_point_id"] for s in spots}) != len(spots):
            return None
        for spot in spots:
            zone = zones.get(spot["zone_id"])
            if not zone or (zone["event_venue_id"], zone["pickup_point_id"], zone["lat"], zone["lng"]) != (
                    entry["event_venue_id"], spot["pickup_point_id"], spot["lat"], spot["lng"]):
                return None
            is_walk = type(spot.get("walk_seconds")) is int and spot["walk_seconds"] >= 0
            if spot["source"] != "ROUTE" or not (spot["status"] == "NO_ROUTE" or spot["status"] == "OK" and is_walk):
                return None
        if call["zone_id"]:
            return [s for s in spots if s["zone_id"] == call["zone_id"]]
        limit = entry.get("walk_limit_seconds")
        if limit is not None and not (type(limit) is int and limit > 0):
            return None
        limit = min(solo_inputs.SEARCH_WALK_SECONDS, limit or solo_inputs.SEARCH_WALK_SECONDS)
        return [s for s in spots if s["status"] == "NO_ROUTE" or s["walk_seconds"] <= limit]
    except (AttributeError, KeyError, TypeError):
        return None


async def _demo_area(area: dict, call_id: str) -> dict:
    return area


async def _demo_walks(origin_was: tuple, spots: list, origin: dict, places: list[dict]) -> list[dict]:
    """물은 좌표가 자료와 다른 지점은 답하지 않는다. 답이 빠지면 수집이 보류한다."""
    known = {s["pickup_point_id"]: s for s in spots}
    if (origin["lat"], origin["lng"]) != origin_was:
        return []
    found = [(p, known.get(p["pickup_point_id"])) for p in places]
    return [{k: s.get(k) for k in ("pickup_point_id", "status", "walk_seconds", "source")}
            for p, s in found if s and (p["lat"], p["lng"]) == (s["lat"], s["lng"])]


async def start_solo(connect, sources: SoloSources | SoloPerCall | None, after: int | str = 0, limit: int = 20) -> tuple[dict, int | str]:
    """저장만 됐거나 등록만 된 즉시 단독·일행 전용 호출을 확보까지 잇는다. 기사 요청과 만료 정리는 기존 recovery 주기가 한다."""
    if sources is None or None in sources or supply.source is None:
        return {}, after

    async def fetch(after, limit):
        async with connect() as conn:
            return await solo_resume.pending(conn, after or 0, limit)

    async def handle(item):
        async with connect() as conn:
            return await _solo_step(conn, item[1], sources)
    return await recovery.each(fetch, handle, lambda item: item[0], after, limit)


async def _solo_step(conn: AsyncConnection, call_id: str, suppliers: SoloSources | SoloPerCall) -> dict | None:
    """저장된 상태에서 다음 한 걸음. 등록했으면 확보까지 간다."""
    async def current() -> SoloSources | None:
        made = await suppliers.build(conn, call_id) if isinstance(suppliers, SoloPerCall) else suppliers
        return None if made is None or None in made else made

    step = await solo_resume.read(conn, call_id)
    if step.action == "REGISTER":
        if step.reason == "JOB_EXPIRED":
            await _drop_expired_job(conn, call_id)
        if not (sources := await current()):
            return None
        ready = await registration.prepare_solo(
            conn, f"job_solo_{uuid4().hex}", call_id, area=await sources.area(call_id), walks=sources.walks, legs=sources.legs,
            cost_version=sources.cost_version, seconds=sources.seconds)
        if ready["outcome"] != "READY":
            return ready
        ready["request"].found = ready["found"]
        done = await registration.register_solo(conn, ready["request"], ready["expected"], sources.cost_version)
        if done["outcome"] != "APPLIED":
            return done
        step = await solo_resume.read(conn, call_id)
    if step.action != "HOLD":
        return None
    async with conn.transaction():
        found = await solo_resume.load_input(conn, step.job_id)
    if not found:
        return None  # 남긴 근거가 없으면 지어내지 않는다. 작업 마감 뒤에 다시 모은다
    if not (sources := await current()):
        return None
    try:
        version = await sources.cost_version()
    except Exception:
        version = None
    if not (isinstance(version, str) and version.strip()):
        return None  # 지금 버전을 모르면 작업을 그대로 두고 확보하지 않는다
    if version != found["route_cost_version"]:
        await _drop_stale_job(conn, call_id, step.job_id)  # 다음 회차에 새 비용으로 다시 모은다
        return None
    if not await _is_walk_unchanged(conn, sources, call_id, found):
        await _drop_stale_job(conn, call_id, step.job_id)  # 다음 회차에 지금 보행 자료로 다시 모은다
        return None
    job = await _job(conn, step.job_id)
    until = datetime.fromisoformat(found["valid_until"])
    async def is_current() -> bool:
        # 저장 직전이라 배차 잠금 안이다. 보행 공급이 외부 호출이 되면 잠금 밖으로 옮겨야 한다
        return await sources.is_current(version, until) and await _is_walk_unchanged(conn, sources, call_id, found)

    given = {**await supply.load(conn, await _zones(conn, job["request_body"])), "is_current": is_current}
    build = (party_flow if "party" in found else solo_candidate).builder(found)
    return await quoting.hold_single(conn, step.job_id, build, quotes.make_quote, given, cost_until=until)


async def _is_walk_unchanged(conn: AsyncConnection, sources: SoloSources, call_id: str, found: Mapping) -> bool:
    """저장한 승차 지점이 지금의 구역·기한·보행 답과 그대로인가. 하나라도 다르거나 답이 없으면 False다."""
    chosen = found["pickups"]
    async with conn.transaction():
        call = await repo.row(conn, DEMO_CALL, call_id)
        zones = await repo.rows(conn, DEMO_ZONES, [p["zone_id"] for p in chosen])
        now = await repo.clock(conn)
    area = await sources.area(call_id)
    if not call or not area or not now < area["until"] or any(p["zone_id"] not in area["zone_ids"] for p in chosen):
        return False
    places = [{k: z[k] for k in ("pickup_point_id", "lat", "lng")} for z in zones]
    told = {r.get("pickup_point_id"): (r.get("status"), r.get("walk_seconds"), r.get("source"))
            for r in await sources.walks({"lat": call["lat"], "lng": call["lng"]}, places)}
    return all(told.get(p["pickup_point_id"]) == ("OK", p["walk_seconds"], p["walk_source"]) for p in chosen)


async def _drop_stale_job(conn: AsyncConnection, call_id: str, job_id: str) -> None:
    async with conn.transaction():
        await repo.lock(conn)
        if await repo.row(conn, "select 1 from calls where call_id = %s and dispatch_job_id = %s and status = 'REQUESTED'", call_id, job_id):
            await repo.leave_job(conn, [call_id])


async def _drop_expired_job(conn: AsyncConnection, call_id: str) -> None:
    """마감이 지난 작업이 붙어 있으면 등록이 거절하므로 먼저 뗀다. 잠금 안에서 다시 확인한다."""
    async with conn.transaction():
        await repo.lock(conn)
        if await repo.row(conn, "select 1 from calls c join dispatch_jobs j on j.job_id = c.dispatch_job_id"
                                " where c.call_id = %s and c.status = 'REQUESTED'"
                                " and (j.request_body->>'deadline')::timestamptz <= clock_timestamp()", call_id):
            await repo.leave_job(conn, [call_id])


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
