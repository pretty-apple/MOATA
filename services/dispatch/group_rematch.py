"""기사가 취소한 원 운행의 저장 근거를 읽어 #292 판정·후보·상한 대조에 잇는다 (#293). 읽기만 하며 워커에는 연결하지 않았다.

다시 태워도 되는지는 #292가 판정한다. 여기서는 원 운행에 실제로 남은 값만 내주고 현재 값으로 채우지 않는다.
원 대기 마감은 수락한 제안의 작업 요청에 초 단위로 남아 있다. 해제 직후 세대는 저장하는 곳이 없어 released로 따로 받고,
출처가 정해지기 전에는 #292 판정이 BASIS_INSUFFICIENT다.
"""
from collections.abc import Mapping
from datetime import datetime
from typing import NamedTuple

from psycopg import AsyncConnection

from dispatch import kept_pair, search
from dispatch import repository as repo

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


async def current(conn: AsyncConnection, call_ids: list[str]) -> dict:
    """#292에 넘길 지금 값. 부르는 쪽이 트랜잭션을 열고 repo.lock을 얻는다. 마감은 작업 요청과 같은 초 단위다."""
    calls = await repo.load_calls(conn, call_ids)
    state = {i: {"status": c["status"], "mode": c["mode"], "version": c["version"], "dispatch_generation": c["dispatch_generation"],
                 "wait_limit_at": c["wait_limit_at"] and c["wait_limit_at"].replace(microsecond=0), "agreed_cap": c["agreed_cap"],
                 "rep_id": c["rep_id"], "participant_ids": [x["participant_id"] for x in c["people"]],
                 "active_proposal_id": c["active_proposal_id"], "dispatch_job_id": c["dispatch_job_id"],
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
