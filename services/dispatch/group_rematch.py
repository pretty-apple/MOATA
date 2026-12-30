"""기사가 취소한 원 운행의 저장 근거를 읽어 #292 판정·후보·상한 대조에 잇고, 그 조를 한 작업으로 등록한다 (#293). 워커는 pool 공급자를 받았을 때만 부른다.

다시 태워도 되는지는 #292가 판정한다. 여기서는 원 운행에 실제로 남은 값만 내주고 현재 값으로 채우지 않는다.
원 대기 마감은 수락한 제안의 작업 요청에 초 단위로 남아 있다. 해제 직후 세대는 기사 취소 거래가 record_release로 남긴다.
기록이 없으면 #292 판정이 BASIS_INSUFFICIENT다. 새 차는 시도 횟수가 아니라 운행이 한 번 성사될 때까지 찾는다.
"""
from collections.abc import Mapping
from datetime import datetime
from functools import partial
from typing import NamedTuple

from psycopg import AsyncConnection, Rollback

from dispatch import kept_pair, recovery, registration, search, service
from dispatch import repository as repo
from dispatch.basis import JobBasis
from matching.repository import KEPT_JOB

TRIP = "select trip_id, status, cancel_reason, final_proposal_id, ended_at from trips where trip_id = %s"
REASONS = "select reason from trip_events where trip_id = %s and event_type = 'DRIVER_CANCEL_REASON'"
PARTIES = """
    select y.call_id, y.accepted_proposal_id, y.current_rep_id, y.left_at, o.cap, c.agreed_cap,
           x.snapshot -> 'calls' -> y.call_id -> 'participants' as accepted_participants
      from trip_parties y join calls c using (call_id)
      join offer_parties o on o.proposal_id = y.accepted_proposal_id and o.call_id = y.call_id
      left join dispatch_context x on x.proposal_id = y.accepted_proposal_id
     where y.trip_id = %s order by y.call_id"""
RIDERS = """
    select y.call_id, p.participant_id, p.status, p.boarded_at, p.alighted_at, s.kind as dropoff_kind, s.sequence
      from trip_passengers p join trip_parties y using (trip_party_id)
      left join trip_stops s on s.stop_id = p.dropoff_stop_id and s.trip_id = y.trip_id
     where y.trip_id = %s order by y.call_id, p.participant_id"""
JOB = "select j.request_body from trips t join dispatch_context x on x.proposal_id = t.final_proposal_id join dispatch_jobs j using (job_id) where t.trip_id = %s"
LATEST = """
    select c.call_id, t.trip_id, t.cancel_reason from calls c join lateral (
      select trip_id, cancel_reason from trip_parties join trips using (trip_id) where call_id = c.call_id
      order by assigned_at desc, trip_no desc limit 1) t on true
     where c.call_id = any(%s)"""
EXCLUDED = "select call_lo, call_hi from dispatch_exclusions where call_lo = any(%s) and call_hi = any(%s)"

# #291과 같은 내부 기록이다. reason은 해제 직후 세대이고 할 일이 아니라 notified_at을 바로 채운다
RECORD = ("insert into dispatch_events (proposal_id, call_id, kind, actor, version, reason, created_at, notified_at)"
          " select p.proposal_id, c.call_id, 'CALL_RELEASED', 'SYSTEM', p.version, c.dispatch_generation::text,"
          " clock_timestamp(), clock_timestamp()"
          " from proposals p join offer_parties o using (proposal_id) join calls c using (call_id)"
          " where p.proposal_id = %s and c.call_id = any(%s) and c.status = 'REQUESTED'")
RELEASED = ("select e.call_id, c.dispatch_generation from dispatch_events e join trips t on t.final_proposal_id = e.proposal_id"
            " join calls c using (call_id) where t.trip_id = %s and e.kind = 'CALL_RELEASED' and e.reason::int <= c.dispatch_generation")
LIVE_JOBS = ("select job_id from dispatch_jobs where job_id = any(%s)"
             " and (request_body->>'deadline')::timestamptz > clock_timestamp()")

JOB_PREFIX = KEPT_JOB  # 이 머리로 시작하는 작업만 유지할 조를 제안까지 잇는다. 조가 되기 전의 일반 작업은 잇지 않는다

NOT_STORED = ("released_generation", "wait_limit_at")


class Origin(NamedTuple):
    reason: str | None  # 있으면 source는 없다
    source: dict | None  # #292 source에서 저장 근거로 확인한 부분
    missing: tuple[str, ...] = NOT_STORED  # #292 source에 더 있어야 하는데 저장 근거가 없는 호출별 값


def verify(found: dict) -> Origin:
    """found = {trip, driver_reasons, parties, riders, job_calls}. 위 조회의 결과이며 job_calls는 없을 수 있다."""
    trip, parties, riders = found["trip"], found["parties"], found["riders"]
    if not trip:
        return Origin("TRIP_NOT_FOUND", None)
    if (trip["status"], trip["cancel_reason"]) != ("CANCELED", "DRIVER_CANCELED"):
        return Origin("NOT_DRIVER_CANCELED", None)
    reasons = found["driver_reasons"]
    if len(reasons) != 1 or not (reasons[0] or "").strip():
        return Origin("CANCEL_REASON_MISSING", None)
    if len(parties) != 2:
        return Origin("NOT_PAIR", None)
    if any(p["left_at"] is None for p in parties):
        return Origin("NOT_RELEASED", None)
    if any(p["left_at"] != trip["ended_at"] for p in parties):  # 기사 취소는 남은 일행을 운행 종료와 같은 시각에 뺀다
        return Origin("LEFT_SEPARATELY", None)
    if any(p["accepted_proposal_id"] != trip["final_proposal_id"] for p in parties):
        return Origin("PROPOSAL_MISMATCH", None)
    if any(r["status"] in ("BOARDED", "ALIGHTED") or r["boarded_at"] or r["alighted_at"] for r in riders):
        return Origin("BOARDED", None)
    calls, stops = {}, {}
    for p in parties:
        own = [r for r in riders if r["call_id"] == p["call_id"]]
        people = sorted(r["participant_id"] for r in own)
        accepted = p["accepted_participants"]  # 저장한 JSON이라 모양부터 본다
        if (not people or not isinstance(accepted, list) or not all(isinstance(i, str) for i in accepted) or sorted(accepted) != people
                or any(r["sequence"] is None or r["dropoff_kind"] != "DROPOFF" for r in own)):
            return Origin("PASSENGERS_INCOMPLETE", None)
        if p["current_rep_id"] not in people:
            return Origin("REP_MISSING", None)
        if p["cap"] is None or p["agreed_cap"] is None:
            return Origin("CAP_MISSING", None)
        if p["cap"] != p["agreed_cap"]:
            return Origin("CAP_CHANGED", None)
        calls[p["call_id"]] = {"agreed_cap": p["cap"], "rep_id": p["current_rep_id"], "participant_ids": people, "left_at": p["left_at"],
                               "passengers": {r["participant_id"]: r["status"] for r in own}}
        for r in own:
            stops.setdefault(r["sequence"], []).append(r["participant_id"])
    source = {"trip_id": trip["trip_id"], "driver_cancel_reason": reasons[0],
              "dropoff_order": [sorted(stops[n]) for n in sorted(stops)], "calls": calls}
    if not (limits := _first_limits(found.get("job_calls"), calls)):
        return Origin(None, source)
    for call_id, limit in limits.items():
        calls[call_id]["wait_limit_at"] = limit
    return Origin(None, source, ("released_generation",))


def match(origin: Origin, released: Mapping | None, state: Mapping, riding: Mapping, supply: Mapping, now: datetime) -> kept_pair.Kept:
    """released = {호출: 해제 직후 세대}. 저장한 값만 받으며 현재 세대로 채우지 않는다. 같은 근거는 같은 후보 ID를 낸다."""
    return kept_pair.compose(_judge(origin, released, state, now), riding, supply, now)


def confirm(candidate: Mapping, origin: Origin, released: Mapping | None, state: Mapping, riding: Mapping, quote: Mapping | None,
            now: datetime) -> str | None:
    """확보하는 잠금 안에서 state를 다시 읽어 부른다. 거절 사유 또는 None."""
    return kept_pair.within_cap(candidate, _judge(origin, released, state, now), riding, quote, now)


def _judge(origin: Origin, released: Mapping | None, state: Mapping, now: datetime) -> kept_pair.Kept:
    if origin.reason:
        return kept_pair.Kept(origin.reason, None)
    released = released or {}
    origins = {i: c | ({"released_generation": released[i]} if i in released else {}) for i, c in origin.source["calls"].items()}
    return kept_pair.judge(origin.source | {"calls": origins}, state["calls"], state["kept"], state["latest"], state["excluded"], now)


def _first_limits(job_calls: list | None, calls: Mapping) -> dict | None:
    """두 호출 모두의 시간대 있는 마감. 하나라도 못 읽거나 같은 호출이 두 번 있으면 없다."""
    try:
        own = [c for c in job_calls if c["call_id"] in calls]
        sent = {c["call_id"]: datetime.fromisoformat(c["wait_limit_at"]) for c in own}
    except (KeyError, TypeError, ValueError):
        return None
    if len(own) != len(sent):
        return None
    return sent if len(sent) == len(calls) and all(at.utcoffset() is not None for at in sent.values()) else None


async def record_release(conn: AsyncConnection, proposal_id: str, call_ids: list[str]) -> None:
    """기사 취소로 두 일행을 푼 트랜잭션 안에서 부른다. 다시 기다리게 된 호출만 남는다."""
    await repo.change(conn, RECORD, proposal_id, list(call_ids))


async def released_generations(conn: AsyncConnection, trip_id: str) -> dict[str, int]:
    """해제 기록이 있는 호출의 지금 세대. 앞선 시도가 실패하면 세대만 오르므로 소유가 없는지는 #292 판정이 따로 본다."""
    return {r["call_id"]: r["dispatch_generation"] for r in await repo.rows(conn, RELEASED, trip_id)}


async def current(conn: AsyncConnection, call_ids: list[str]) -> dict:
    """#292에 넘길 지금 값. 부르는 쪽이 트랜잭션을 열고 repo.lock을 얻는다. 마감은 작업 요청과 같은 초 단위다."""
    calls = await repo.load_calls(conn, call_ids)
    jobs = [c["dispatch_job_id"] for c in calls.values() if c["dispatch_job_id"]]
    live = {r["job_id"] for r in await repo.rows(conn, LIVE_JOBS, jobs)}  # 만료된 작업은 더 이상 소유가 아니다
    state = {i: {"status": c["status"], "mode": c["mode"], "version": c["version"], "dispatch_generation": c["dispatch_generation"],
                 "wait_limit_at": c["wait_limit_at"] and c["wait_limit_at"].replace(microsecond=0), "agreed_cap": c["agreed_cap"],
                 "rep_id": c["rep_id"], "participant_ids": [x["participant_id"] for x in c["people"]],
                 "active_proposal_id": c["active_proposal_id"], "dispatch_job_id": c["dispatch_job_id"] if c["dispatch_job_id"] in live else None,
                 "has_hold": bool(await repo.find_member_holders(conn, {i: c}))} for i, c in calls.items()}
    latest = {r["call_id"]: (r["trip_id"], r["cancel_reason"]) for r in await repo.rows(conn, LATEST, call_ids)}
    excluded = {(r["call_lo"], r["call_hi"]) for r in await repo.rows(conn, EXCLUDED, call_ids, call_ids)}
    return {"calls": state, "kept": (await search.waiting_groups(conn))["kept"], "latest": latest, "excluded": excluded}


async def read(conn: AsyncConnection, trip_id: str) -> Origin:
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read read only")
        trip = await repo.rows(conn, TRIP, trip_id)
        reasons = await repo.rows(conn, REASONS, trip_id)
        parties = await repo.rows(conn, PARTIES, trip_id)
        riders = await repo.rows(conn, RIDERS, trip_id)
        job = await repo.rows(conn, JOB, trip_id)
    return verify({"trip": trip[0] if trip else None, "driver_reasons": [r["reason"] for r in reasons], "parties": parties, "riders": riders,
                   "job_calls": job[0]["request_body"].get("calls") if job else None})


async def register(conn: AsyncConnection, trip_id: str, request: dict, expected: dict, *, basis: JobBasis | None = None) -> dict:
    """유지할 조 두 호출을 작업 한 건으로 남긴다. 한쪽이라도 어긋나면 둘 다 남기지 않는다. conn은 트랜잭션 밖이어야 한다.

    registration.register_open은 kept를 GROUP_CHANGED로 거절하므로 조는 여기로만 등록한다. 작업이 만료되거나 실패해 풀리면 새 job_id로
    다시 등록한다. 재생은 저장한 작업이 원 운행의 두 호출만 담고 두 호출이 지금도 그 작업에 연결돼 있을 때뿐이다.
    """
    origin = await read(conn, trip_id)
    try:
        sent = sorted(c["call_id"] for c in request["calls"])
        deadline = datetime.fromisoformat(request["deadline"])
    except (KeyError, TypeError, ValueError):
        return service.rejected("JOB_BASIS_MISMATCH")
    async with conn.transaction() as tx:
        await repo.lock(conn)
        saved = await repo.row(conn, "select request_body from dispatch_jobs where job_id = %s", request.get("job_id"))
        if origin.reason:
            return service.rejected(origin.reason)
        ids = sorted(origin.source["calls"])
        if sent != ids:
            return service.rejected("CALL_CHANGED")
        released = await released_generations(conn, trip_id)
        if saved:  # 같은 job_id라는 것만으로는 이 해제의 작업이 아니다
            if error := await _find_replay_problem(conn, trip_id, saved["request_body"], request["job_id"], ids, released):
                return service.rejected(error)
            return await service.register_job(conn, request, expected, basis=basis)
        kept = _judge(origin, released, await current(conn, ids), await repo.clock(conn))
        if kept.reason:
            return service.rejected(kept.reason)
        if deadline > kept.basis["wait_limit_at"]:  # 최초 마감은 늘리지 않는다
            return service.rejected("BASIS_CHANGED")
        done = await service.register_job(conn, request, expected, basis=basis)
        if done["outcome"] != "APPLIED" or deadline > await repo.clock(conn):
            return done
        raise Rollback(tx)
    return service.rejected("JOB_EXPIRED")


async def _find_replay_problem(conn: AsyncConnection, trip_id: str, body: Mapping, job_id: str, ids: list[str],
                               released: Mapping) -> str | None:
    if sorted(c["call_id"] for c in body["calls"]) != ids:
        return "JOB_ID_REUSED"
    if set(ids) - set(released):
        return "BASIS_INSUFFICIENT"
    latest = {r["call_id"]: r["trip_id"] for r in await repo.rows(conn, LATEST, ids)}
    found = await repo.rows(conn, "select call_id, dispatch_job_id from calls where call_id = any(%s)", ids)
    if latest != {i: trip_id for i in ids} or {r["call_id"]: r["dispatch_job_id"] for r in found} != {i: job_id for i in ids}:
        return "BASIS_CHANGED"
    return None


# 커밋 뒤 등록 회차

async def run_kept(connect, supply, after: str = "", limit: int = 20) -> tuple[dict, str]:
    """({원 운행: 등록 결과}, 다음 시작점). 저장된 값에서 다시 찾으므로 재시작 뒤에 그대로 돌린다. supply는 reregistration.Supply다."""
    async def fetch(after, limit):
        async with connect() as conn:
            return await pending(conn, after, limit)
    return await recovery.each(fetch, partial(register_kept, connect, supply), str, after, limit)


async def pending(conn: AsyncConnection, after: str = "", limit: int = 20) -> list[str]:
    """다시 태울 조가 기다리는 원 운행. 답이 오는 중인 조는 kept에 없다."""
    async with conn.transaction():
        ids = [i for pair in (await search.waiting_groups(conn))["kept"] for i in pair]
        trips = {r["trip_id"] for r in await repo.rows(conn, LATEST, ids)}
    return sorted(i for i in trips if i > after)[:limit]


async def register_kept(connect, supply, trip_id: str) -> dict | None:
    async with connect() as conn:
        origin = await read(conn, trip_id)
        if origin.reason:
            return None
        ids = sorted(origin.source["calls"])
        async with conn.transaction():
            await repo.lock(conn)
            kept = _judge(origin, await released_generations(conn, trip_id), await current(conn, ids), await repo.clock(conn))
    if kept.reason or (supplied := await supply(ids)) is None:
        return None
    call_ids, places, costs, seconds = supplied  # 공급자가 다른 대기 호출을 함께 줘도 조에는 넣지 않는다
    if not set(ids) <= set(call_ids) or (costs := in_order(costs, kept.basis["dropoff_order"])) is None:
        return None
    # 시도가 실패해 풀릴 때마다 세대가 올라 새 작업이 된다
    job_id = f"{JOB_PREFIX}{trip_id}-" + "-".join(str(kept.basis["calls"][i]["dispatch_generation"]) for i in ids)
    async with connect() as conn:
        async with conn.transaction():
            left = int((kept.basis["wait_limit_at"] - await repo.clock(conn)).total_seconds())
        if (seconds := min(seconds, left)) <= 0:
            return None
        request, expected = await registration.prepare(conn, job_id, ids, places, costs, seconds)
        return await register(conn, trip_id, request, expected, basis=request.basis)


def in_order(costs: Mapping, dropoff_order: list[list[str]]) -> dict | None:
    """원 하차 순서를 거스르는 구간을 뺀 비용. 매칭은 비용이 없는 순서를 고르지 않는다. 하차지가 원 정차와 다르게 묶이면 None."""
    places = [{costs["dropoff_ids"].get(who) for who in stop} for stop in dropoff_order]
    turn = {place: n for n, stop in enumerate(places) for place in stop}
    if None in turn or any(len(stop) != 1 for stop in places) or len(turn) != len(places):
        return None
    return {**costs, "route_costs": [c for c in costs["route_costs"]
                                     if not (c["from"] in turn and c["to"] in turn and turn[c["to"]] < turn[c["from"]])]}


def can_propose(groups: Mapping, call_ids, job_id: str) -> bool:
    """이 작업의 호출을 지금 제안해도 되는지. groups는 waiting_groups(conn, job_id)다."""
    return set(call_ids) <= set(groups["open"]) or job_id.startswith(JOB_PREFIX) and sorted(call_ids) in groups["kept"]
