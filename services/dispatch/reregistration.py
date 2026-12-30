"""끝난 외부 동승 제안의 대상 호출을 다음 세대에 한 번만 등록한다 (#291).

record_release는 대표 거절·무응답이나 신청 취소로 닫는 트랜잭션에서 부른다. 기사에게 넘기기 전이면 A가, 넘긴 뒤의 취소면 cancel이 부른다.
해제 직후 세대는 그때만 알 수 있어 dispatch_events에 남긴다.
reread는 그 커밋 뒤에 지금 값을 잠금 안에서 다시 읽어 plan에 넘긴다. 남은 기록이 없으면 현재 세대로 채우지 않는다.
register는 다시 판정한 뒤에만 register_open으로 등록한다. 중단된 것은 pending이 다시 찾는다.
plan은 #289 judge와 같은 값을 받아 대상마다 아래 judge를 적용한다. closed의 저장 확인값은 제안을 닫은 쪽이 넘긴다.

누구를 다시 찾을지는 #289가 정하고, 해제는 제안을 닫은 쪽이 한다. 등록하는 쪽은 잠금 안에서 읽은 값으로 다시 판정해야 한다.

proposal_id = 끝난 제안, target = #289 Target(call_id, dispatch_generation은 해제 직후 값)
call = {call_id, status, dispatch_generation, wait_limit_at, active_proposal_id, dispatch_job_id,
        has_member_hold, has_bay_hold, has_assignment}  # #289 calls의 값과 같은 모양
job = 호출에 지금 연결된 {job_id, request_body}, 없으면 None
"""
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from functools import partial
from typing import NamedTuple

from psycopg import AsyncConnection

from dispatch import repository as repo
from dispatch import recovery, registration, research_eligibility, search, service
from dispatch.basis import JobBasis
from dispatch.party_recovery import REMATCH_WINDOW

ENDED = ("CANCELED", "UNMATCHED", "COMPLETED", "NO_SHOW")
HOLDS = ("has_member_hold", "has_bay_hold", "has_assignment")
CANCELED = "CALL_CANCELED"
REASONS = (*research_eligibility.REFUSED, CANCELED)
# reason은 해제 직후 dispatch_generation, version은 끝난 제안의 것이다. 할 일이 아니라 기록이라 notified_at을 바로 채운다
RELEASED = "CALL_RELEASED"
RECORD = ("insert into dispatch_events (proposal_id, call_id, kind, actor, version, reason, created_at, notified_at)"
          " select p.proposal_id, c.call_id, %s, 'SYSTEM', p.version, c.dispatch_generation::text, clock_timestamp(), clock_timestamp()"
          " from proposals p join offer_parties o using (proposal_id) join calls c using (call_id)"
          " where p.proposal_id = %s and p.status = 'CLOSED' and p.close_reason = any(%s) and c.call_id = any(%s)"
          " and c.status in ('REQUESTED', 'UNMATCHED') and c.active_proposal_id is null and c.dispatch_job_id is null"
          " and not exists (select 1 from dispatch_events e where e.proposal_id = p.proposal_id and e.call_id = c.call_id"
          " and e.version = p.version and e.kind = %s)")
STORED = ("select e.call_id, e.reason from dispatch_events e join proposals p using (proposal_id)"
          " where e.proposal_id = %s and e.kind = %s and e.version = p.version")
PENDING = ("select distinct e.proposal_id from dispatch_events e join calls c using (call_id) join proposals p using (proposal_id)"
           " where p.close_reason = any(%s) and e.proposal_id > %s and e.kind = %s and e.reason = c.dispatch_generation::text and c.status = 'REQUESTED'"
           " and c.active_proposal_id is null and c.dispatch_job_id is null and c.wait_limit_at > clock_timestamp()"
           " order by e.proposal_id limit %s")
# 같은 제안·버전의 해제 기록이 처리 완료로 남아야 A의 종료가 끝난 것이다
CLOSED = ("select status, close_reason, version from proposals p where proposal_id = %s and status = 'CLOSED' and exists"
          " (select 1 from dispatch_events e where e.proposal_id = p.proposal_id and e.version = p.version"
          " and (e.kind = 'HOLD_RELEASE_REQUESTED' and e.notified_at is not null or e.kind = 'CLOSED'))")
PAIR = "select call_id from offer_parties where proposal_id = %s order by call_id"
BAY_HOLD = "select 1 from reservations r join offer_parties o using (proposal_id) where o.call_id = %s and r.status <> 'RELEASED' limit 1"
ASSIGNMENT = ("select 1 from driver_requests d join offer_parties o using (proposal_id) where o.call_id = %s and d.closed_at is null"
              " union all select 1 from trip_parties y join trips t using (trip_id) where y.call_id = %s and y.left_at is null"
              " and t.status in ('ASSIGNED', 'IN_PROGRESS') limit 1")
JOBS = "select c.call_id, j.job_id, j.request_body from calls c join dispatch_jobs j on j.job_id = c.dispatch_job_id where c.call_id = any(%s)"
EXCLUDED = "select call_lo, call_hi from dispatch_exclusions where call_lo = any(%s) and call_hi = any(%s)"


class Step(NamedTuple):
    """action: REGISTER, REPLAY, STALE, EXPIRE, DONE, BLOCKED."""
    action: str
    reason: str | None = None
    generation: int | None = None
    job_id: str | None = None


class Plan(NamedTuple):
    blocked: str | None  # #289가 제안 전체를 다루지 않는 사유
    steps: dict[str, Step]
    skipped: dict[str, str]  # #289가 뺀 호출과 사유


def plan(closed: Mapping, calls: Mapping[str, Mapping], jobs: Mapping, excluded, groups: Mapping, now: datetime) -> Plan:
    """closed, calls, excluded, groups는 #289의 입력 그대로다. jobs = {호출: 지금 연결된 작업}."""
    found = research_eligibility.judge(closed, calls, excluded, groups, now)
    if found.blocked:
        return Plan(found.blocked, {}, {})

    def step(target):
        return judge(closed["proposal_id"], target, {**calls[target.call_id], "call_id": target.call_id}, jobs.get(target.call_id), now)
    steps, skipped = {t.call_id: step(t) for t in found.targets}, {}
    for call_id, reason in found.skipped.items():
        # 이미 등록한 인계가 다시 오면 #289는 세대가 지났다고 뺀다. 그때만 붙어 있는 작업을 재생한다
        again = reason == "STALE_GENERATION" and step(research_eligibility.Target(call_id, closed["released"][call_id], None, ()))
        if again and again.action == "REPLAY":
            steps[call_id] = again
        else:
            skipped[call_id] = reason
    return Plan(None, steps, skipped)


async def record_release(conn: AsyncConnection, proposal_id: str, call_ids: list[str]) -> None:
    """닫고 점유를 푼 트랜잭션 안에서, 이 제안이 쥐고 있던 호출을 넘겨 부른다. 다시 찾을 사유가 아니거나 취소했거나 아직 쥔 호출은 남기지 않는다."""
    await repo.change(conn, RECORD, RELEASED, proposal_id, list(REASONS), list(call_ids), RELEASED)


async def released_generations(conn: AsyncConnection, proposal_id: str) -> dict[str, int]:
    return {r["call_id"]: int(r["reason"]) for r in await repo.rows(conn, STORED, proposal_id, RELEASED)}


async def pending(conn: AsyncConnection, after: str = "", limit: int = 20) -> list[str]:
    """해제 직후 세대 그대로 기다리는 호출이 남은 제안. 등록 전에 멈췄던 것을 다시 찾는다."""
    async with conn.transaction():
        found = await repo.rows(conn, PENDING, list(REASONS), after, RELEASED, limit)
    return [r["proposal_id"] for r in found]


async def register(conn: AsyncConnection, proposal_id: str, request: dict, expected: dict, *, basis: JobBasis | None = None) -> dict:
    """request와 expected는 registration.prepare가 만든 것이다. 일반 동승의 다른 대기 호출이 함께 들어 있어도 된다.

    이 제안의 호출은 해제 직후 세대 그대로일 때만 등록한다. 모두 이미 다음 단계로 갔으면 REPLAY다.
    그때 다른 호출이 섞여 있으면 그 호출은 등록되지 않았으므로 성공으로 답하지 않고 PARTLY_REGISTERED로 거절한다.
    """
    async with conn.transaction():
        await repo.lock(conn)
        if await repo.row(conn, "select 1 from dispatch_jobs where job_id = %s", request.get("job_id")):
            return await service.register_job(conn, request, expected, basis=basis)
        found = await reread(conn, proposal_id)
        if found.blocked:
            return service.rejected(found.blocked)
        ids = {c["call_id"] for c in request["calls"]}
        ours = {i: s for i, s in found.steps.items() if i in ids}
        if ids & set(found.skipped):
            return service.rejected(found.skipped[min(ids & set(found.skipped))])
        if not ours:
            return service.rejected("NOT_A_TARGET")
        if all(s.action == "REPLAY" for s in ours.values()):
            if ids - set(ours):
                return service.rejected("PARTLY_REGISTERED")
            return service.result("REPLAY", {"job_ids": sorted({s.job_id for s in ours.values() if s.job_id})})
        for call_id, s in sorted(ours.items()):
            if s.action != "REGISTER":
                return service.rejected(s.reason or s.action)
            if expected[call_id][2] != s.generation:
                return service.rejected("STALE_GENERATION")
        if await _is_over_limit(conn, request, ids):
            return service.rejected("BASIS_CHANGED")
        return await registration.register_open(conn, request, expected, search.waiting_groups, basis=basis)


async def reread(conn: AsyncConnection, proposal_id: str, released: Mapping[str, int] | None = None) -> Plan:
    """부르는 쪽이 종료 커밋 뒤 새 트랜잭션을 열고 repo.lock을 얻는다. released를 안 주면 record_release가 남긴 것을 읽는다."""
    saved = await repo.rows(conn, CLOSED, proposal_id)
    if not saved:
        return Plan("CLOSE_NOT_SAVED", {}, {})
    if saved[0]["close_reason"] not in REASONS:
        return Plan("NOT_RESEARCH_REASON", {}, {})
    ids = [r["call_id"] for r in await repo.rows(conn, PAIR, proposal_id)]
    calls = {}
    for call_id, c in (await repo.load_calls(conn, ids)).items():
        calls[call_id] = {name: c[name] for name in ("status", "dispatch_generation", "wait_limit_at", "active_proposal_id", "dispatch_job_id")} | {
            "has_member_hold": bool(await repo.find_member_holders(conn, {call_id: c})),
            "has_bay_hold": bool(await repo.rows(conn, BAY_HOLD, call_id)),
            "has_assignment": bool(await repo.rows(conn, ASSIGNMENT, call_id, call_id))}
    jobs = {r["call_id"]: r for r in await repo.rows(conn, JOBS, ids)}
    excluded = [(r["call_lo"], r["call_hi"]) for r in await repo.rows(conn, EXCLUDED, ids, ids)]
    if released is None:
        released = await released_generations(conn, proposal_id)
    canceler = None
    if saved[0]["close_reason"] == CANCELED:
        gone = [i for i, c in calls.items() if c["status"] == "CANCELED"]
        if len(gone) == 1:
            canceler, = gone
            released = {**released, canceler: calls[canceler]["dispatch_generation"]}
    closed = saved[0] | {"proposal_id": proposal_id, "call_ids": ids, "canceled_call_id": canceler, "released": released}
    groups = await search.waiting_groups(conn)
    return plan(closed, calls, jobs, excluded, groups, await repo.clock(conn))


def judge(proposal_id: str, target, call: Mapping, job: Mapping | None, now: datetime) -> Step:
    try:
        return _judge(proposal_id, target, call, job, now)
    except (AttributeError, KeyError, TypeError, ValueError):
        return Step("BLOCKED", "BASIS_INSUFFICIENT")


def _judge(proposal_id, target, call, job, now) -> Step:
    released, generation = target.dispatch_generation, call["dispatch_generation"]
    if not proposal_id or call["call_id"] != target.call_id or type(released) is not int or type(generation) is not int:
        return Step("BLOCKED", "BASIS_INSUFFICIENT")
    status, proposal, job_id, limit = call["status"], call["active_proposal_id"], call["dispatch_job_id"], call["wait_limit_at"]
    if status in ENDED:
        return Step("DONE", status)
    if proposal == proposal_id:
        return Step("BLOCKED", "NOT_DETACHED")
    if generation < released:
        return Step("BLOCKED", "BASIS_INSUFFICIENT")
    moved = generation > released  # 해제한 뒤에는 누가 가져가든 세대가 오른다
    if status in ("CONFIRMED", "BOARDED") or proposal is not None:
        return Step("REPLAY", "HELD" if proposal else "ASSIGNED", generation) if moved else Step("BLOCKED", "OWNER_MISMATCH")
    if status != "REQUESTED":
        return Step("BLOCKED", "OWNER_MISMATCH")
    if limit is None:
        return Step("BLOCKED", "MISSING_LIMIT")
    if now >= limit:
        return Step("EXPIRE", "WAIT_EXPIRED")
    if not moved:
        if job_id is not None:
            return Step("BLOCKED", "OWNER_MISMATCH")
        if any(call[name] is not False for name in HOLDS):
            return Step("BLOCKED", "HELD")
        return Step("REGISTER", generation=generation)
    if job_id is None:
        return Step("STALE", "GENERATION_PASSED")
    deadline = _deadline(job, job_id, call["call_id"])
    if deadline is None:
        return Step("BLOCKED", "JOB_MISMATCH")
    return Step("STALE", "JOB_EXPIRED") if now >= deadline else Step("REPLAY", generation=generation, job_id=job_id)


def _deadline(job, job_id: str, call_id: str) -> datetime | None:
    """호출에 연결된 작업이 맞고 그 호출을 담고 있을 때만 마감을 돌려준다."""
    try:
        body = job["request_body"]
        if not job["job_id"] == body["job_id"] == job_id or call_id not in [c["call_id"] for c in body["calls"]]:
            return None
        deadline = datetime.fromisoformat(body["deadline"])
    except (KeyError, TypeError, ValueError):
        return None
    return deadline if deadline.utcoffset() is not None else None


# 커밋 뒤 등록 회차. 워커가 pool 공급자를 받았을 때만 돈다.
# supply(대상 호출) -> (함께 넣을 호출, places, costs, 응답 제한 초) 또는 이번에 못 하면 None. 잠금 밖에서 부른다
Supply = Callable[[list[str]], Awaitable[tuple | None]]
# #294 상한 유지 재탐색이 남긴 값. 창은 상대 취소 +5분과 최초 대기 마감 가운데 이른 쪽이다. 만료된 작업은 맡은 것으로 보지 않는다
REMATCH = ("select c.status, c.dispatch_generation, c.active_proposal_id, c.wait_limit_at, t.cancel_reason,"
           " exists (select 1 from dispatch_jobs j where j.job_id = c.dispatch_job_id"
           "   and (j.request_body->>'deadline')::timestamptz > clock_timestamp()) as is_owned,"
           " (select max(o.left_at) from trip_parties o join calls x using (call_id)"
           "   where o.trip_id = t.trip_id and o.call_id <> c.call_id and x.status = 'CANCELED') as canceled_at"
           " from calls c join lateral (select trip_id, cancel_reason from trip_parties join trips using (trip_id)"
           "   where call_id = c.call_id order by assigned_at desc, trip_no desc limit 1) t on true where c.call_id = %s")
FIRST_LIMIT = "select min(wait_limit_at) as until from calls where call_id = any(%s)"


async def run_released(connect, supply: Supply, after: str = "", limit: int = 20) -> tuple[dict, str]:
    """({제안: 등록 결과}, 다음 시작점). 남은 해제 기록에서 다시 찾으므로 재시작 뒤에 그대로 돌린다."""
    async def fetch(after, limit):
        async with connect() as conn:
            return await pending(conn, after, limit)
    return await recovery.each(fetch, partial(register_released, connect, supply), str, after, limit)


async def register_released(connect, supply: Supply, proposal_id: str) -> dict | None:
    async with connect() as conn:
        async with conn.transaction():
            await repo.lock(conn)
            found = await reread(conn, proposal_id)
    targets = sorted(i for i, s in found.steps.items() if s.action == "REGISTER")
    if found.blocked or not targets or (supplied := await supply(targets)) is None:
        return None
    call_ids, places, costs, seconds = supplied
    others = (found.steps.keys() | found.skipped.keys()) - set(targets)
    call_ids = [i for i in call_ids if i not in others]  # 빠졌거나 이미 다른 작업이 맡은 상대를 도로 넣으면 매번 거절된다
    if not set(targets) <= set(call_ids):
        return None
    job_id = f"JOB-RE-{proposal_id}-" + "-".join(f"{i}.{found.steps[i].generation}" for i in targets)
    async with connect() as conn:
        if (seconds := await _bound_seconds(conn, call_ids, seconds)) <= 0:
            return None
        request, expected = await registration.prepare(conn, job_id, call_ids, places, costs, seconds)
        return await register(conn, proposal_id, request, expected, basis=request.basis)


async def _bound_seconds(conn: AsyncConnection, call_ids: list[str], seconds: int) -> int:
    """함께 넣는 호출까지 어느 대기 한도도, 재탐색 창도 넘지 않는 응답 제한."""
    async with conn.transaction():
        limit, now = await _first_limit(conn, call_ids), await repo.clock(conn)
    return min(seconds, int((limit - now).total_seconds())) if limit else seconds


async def _first_limit(conn: AsyncConnection, call_ids: list[str]) -> datetime | None:
    found = await repo.row(conn, FIRST_LIMIT, call_ids)
    return min((at for at in (found["until"], await search.rematch_until(conn, call_ids)) if at), default=None)


async def _is_over_limit(conn: AsyncConnection, request: Mapping, call_ids) -> bool:
    """제한 초를 정한 뒤 요청을 만들기까지 기다린 만큼 마감이 밀렸을 수 있어 등록하는 잠금 안에서 다시 본다."""
    limit = await _first_limit(conn, list(call_ids))
    return limit is not None and datetime.fromisoformat(request["deadline"]) > limit


async def register_rematch(connect, supply: Supply, call_id: str, generation: int) -> dict | None:
    """#294 rematch_handoff.hand_off의 register는 partial(register_rematch, connect, supply)다. 지금 못 하면 None."""
    async with connect() as conn:
        async with conn.transaction():
            await repo.lock(conn)
            until = await _rematch_until(conn, call_id, generation)
    if until is None or (supplied := await supply([call_id])) is None:
        return None
    call_ids, places, costs, seconds = supplied
    if call_id not in call_ids:
        return None
    async with connect() as conn:
        if (seconds := await _bound_seconds(conn, call_ids, seconds)) <= 0:
            return None
        request, expected = await registration.prepare(conn, f"JOB-RM-{call_id}-{generation}", call_ids, places, costs, seconds)
        async with conn.transaction():
            await repo.lock(conn)
            until = await _rematch_until(conn, call_id, generation)
            if until is None or expected[call_id][2] != generation or await _is_over_limit(conn, request, call_ids):
                return None
            return await registration.register_open(conn, request, expected, search.waiting_groups, basis=request.basis)


async def _rematch_until(conn: AsyncConnection, call_id: str, generation: int) -> datetime | None:
    """해제 직후 그대로이고 창 안이면 창의 끝. 부르는 쪽이 배차 잠금을 쥔다."""
    found = await repo.row(conn, REMATCH, call_id)
    if (not found or found["cancel_reason"] != "PARTY_REMATCH" or found["canceled_at"] is None or found["wait_limit_at"] is None
            or found["status"] != "REQUESTED" or found["dispatch_generation"] != generation
            or found["is_owned"] or found["active_proposal_id"] is not None):
        return None
    calls = await repo.load_calls(conn, [call_id])
    if (await repo.find_member_holders(conn, calls) or await repo.rows(conn, BAY_HOLD, call_id)
            or await repo.rows(conn, ASSIGNMENT, call_id, call_id)):
        return None
    until = min(found["canceled_at"] + REMATCH_WINDOW, found["wait_limit_at"])
    return until if await repo.clock(conn) < until else None
