"""탐색 시점에 든 단독 예약을 예약 버전마다 배차 작업 한 건으로 남긴다 (#343). 후보·견적·칸·기사 요청은 하지 않는다.
작업이 만든 제안이 닫히면(기사 소진, 확보 만료, 확정 실패) 승차 시각 전까지 다음 회차 작업을 새로 남긴다 (#349).

워커는 advance를 부른다. register는 #341 판정의 window와 basis를 받는다. 예약 마감은 최신 승차 시각 T이고 탐색 구간은 [T-LEAD, T)만 받는다.
분 내림으로 저장한 wait_limit_at로 먼저 닫지 않으므로, 그 값으로 거절하는 service.register_job을 쓰지 않는다.
후보와 경로 비용이 없는 작업이며, 대기 만료 종료는 #337이 한다. 여기서는 마감이 지난 작업이 그 종료를 막지 않게 소유권만 푼다.
"""
import hashlib
from dataclasses import dataclass
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from psycopg import AsyncConnection, Rollback
from psycopg.types.json import Jsonb

from core.http import utc_z
from dispatch import recovery, service
from dispatch import repository as repo
from dispatch.basis import canonical
from dispatch.reservation_eligibility import judge

TAXI_TYPES = ("MEDIUM", "DELUXE")
LEAD = timedelta(minutes=10)  # 시연 설정. 신청 최소 시간과는 다른 값이다
# 아직 맡지 않은 호출에는 있을 수 없는 기록. 닫힌 제안이어도 수락이나 운행이 남아 있으면 모순이다.
# 수락한 뒤 확정하지 못한 제안(RECHECK_FAILED)은 수락 이력이 남는 것이 맞다
TAKEN = ("exists (select 1 from offer_parties o join proposals p using (proposal_id) where o.call_id = c.call_id"
         " and (p.status <> 'CLOSED' or p.close_reason is distinct from 'RECHECK_FAILED' and exists (select 1 from driver_requests r where r.proposal_id = p.proposal_id and r.decision = 'ACCEPTED')))"
         " or exists (select 1 from trip_parties t where t.call_id = c.call_id)")

# 이 예약 버전의 작업이 만들었다가 닫힌 제안 수. 작업 하나는 제안을 하나만 만들므로 끝난 회차 수와 같다
ENDED = ("(select count(*) from offer_parties o join proposals p using (proposal_id) join dispatch_context d using (proposal_id)"
         " where o.call_id = c.call_id and p.status = 'CLOSED' and (d.job_id = {0} or starts_with(d.job_id, {0} || '-r')))")
FIRST = "'rsv-' || c.call_id || '-v' || c.version"


@dataclass(frozen=True)
class Window:
    """이 예약 버전의 기사를 찾을 수 있는 [opens_at, closes_at)."""
    call_id: str
    version: int
    opens_at: datetime
    closes_at: datetime


async def register(conn: AsyncConnection, window: Window, basis: dict) -> dict:
    """APPLIED면 새 작업, REPLAY면 이어 갈 기존 작업이다. conn은 트랜잭션 밖이어야 한다.

    basis = {"dispatch_generation", "scheduled_at"}  # #341이 판정할 때의 값
    """
    first = f"rsv-{window.call_id}-v{window.version}"
    async with conn.transaction():
        await repo.lock(conn)
        ended = await repo.row(conn, f"select {ENDED.format('%s::text')} as n from calls c where c.call_id = %s", first, first, window.call_id)
        job_id = f"{first}-r{ended['n'] + 1}" if ended and ended["n"] else first
        saved = await repo.row(conn, "select request_body from dispatch_jobs where job_id = %s", job_id)
        calls, now = await repo.load_calls(conn, [window.call_id]), await repo.clock(conn)
        call = calls.get(window.call_id)
        if call and await repo.row(conn, f"select 1 from calls c where c.call_id = %s and ({TAKEN})", window.call_id):
            return service.rejected("STATE_MISMATCH")
        if saved:
            return _resume(job_id, saved["request_body"], call, window, now)
        if error := await _refuse(conn, call, window, basis, now):
            return service.rejected(error)
        request = await _request(conn, job_id, call, now)
        async with conn.transaction() as insert:
            await conn.execute("insert into dispatch_jobs (job_id, request_body, basis) values (%s, %s, %s)",
                               (job_id, Jsonb(request), Jsonb(repo.basis_of(calls))))
            if await repo.change(
                    conn, "update calls set dispatch_job_id = %s, dispatch_generation = dispatch_generation + 1"
                    " where call_id = %s and version = %s and dispatch_generation = %s and status = 'REQUESTED'"
                    " and scheduled_at = %s and dispatch_job_id is null and active_proposal_id is null and clock_timestamp() < scheduled_at",
                    job_id, window.call_id, window.version, basis["dispatch_generation"], basis["scheduled_at"]):
                return service.result("APPLIED", {"job_id": job_id})
            raise Rollback(insert)
        return service.rejected("WAIT_EXPIRED" if await repo.clock(conn) >= call["scheduled_at"] else "CALL_CHANGED")


async def advance(connect: Callable, after: str = "", limit: int = 20) -> tuple[dict, str]:
    """({호출: register의 결과 또는 SKIPPED}, 다음 시작점). 워커가 주기마다 부른다. 견적·확보는 하지 않는다.

    마감이 지난 작업을 먼저 풀고, 탐색 구간에 든 예약은 판정해 등록하며 이미 등록한 작업은 REPLAY로 다시 내준다.
    """
    async with connect() as conn:
        await release_expired(conn, limit)

    async def fetch(after, limit):
        async with connect() as conn, conn.transaction():
            return [r["call_id"] for r in await repo.rows(
                conn, "select c.call_id from calls c where c.call_id > %s and c.mode = 'SOLO' and c.status = 'REQUESTED'"
                " and c.active_proposal_id is null and clock_timestamp() >= c.scheduled_at - %s and clock_timestamp() < c.scheduled_at"
                " and (c.dispatch_job_id like 'rsv-%%' or c.dispatch_job_id is null and"
                f"   (select count(*) from dispatch_jobs j where j.job_id = {FIRST} or starts_with(j.job_id, {FIRST} || '-r')) <= {ENDED.format(FIRST)})"
                " order by c.call_id limit %s", after, LEAD, limit)]

    async def handle(call_id):
        async with connect() as conn:
            return await _advance(conn, call_id)
    return await recovery.each(fetch, handle, str, after, limit)


async def _advance(conn: AsyncConnection, call_id: str) -> dict | None:
    async with conn.transaction():
        found = await repo.row(
            conn, "select c.call_id, c.version, c.dispatch_generation, c.status, c.mode, k.taxi_type, c.scheduled_at, c.dispatch_job_id,"
            " c.active_proposal_id, exists (select 1 from offer_parties o join proposals p using (proposal_id)"
            "   where o.call_id = c.call_id and p.status <> 'CLOSED') as has_hold,"
            " exists (select 1 from trip_parties t where t.call_id = c.call_id) as has_assignment"
            " from calls c left join call_conditions k using (call_id) where c.call_id = %s", call_id)
        now = await repo.clock(conn)
    if not found or not found["scheduled_at"]:
        return None
    opens_at, closes_at = found["scheduled_at"] - LEAD, found["scheduled_at"]
    if found["dispatch_job_id"]:  # 재시작. 저장한 작업의 근거로 다시 확인한다
        return await register(conn, Window(call_id, found["version"], opens_at, closes_at), {})
    policy = {"call_id": call_id, "version": found["version"], "dispatch_generation": found["dispatch_generation"],
              "opens_at": opens_at, "closes_at": closes_at}
    judged = judge(found, policy, now)
    if judged.state != "OPEN":
        return {"outcome": "SKIPPED", "error": judged.reason or judged.state}
    return await register(conn, judged.window, judged.basis)


async def release_expired(conn: AsyncConnection, limit: int = 100) -> int:
    """마감이 지난 예약 작업에서 호출을 뺀다. 상태는 바꾸지 않는다.

    등록 뒤 버전·세대·승차 시각이 달라졌거나 닫히지 않은 제안, 기사 수락, 운행 기록이 있으면 추정하지 않고 둔다.
    """
    async with conn.transaction():
        await repo.lock(conn)
        found = await repo.rows(
            conn, "select c.call_id from calls c join dispatch_jobs j on j.job_id = c.dispatch_job_id"
            " where c.status = 'REQUESTED' and j.request_body ? 'reservation' and (j.request_body->>'deadline')::timestamptz <= clock_timestamp()"
            " and c.version = (j.request_body->'calls'->0->>'version')::int"
            " and c.dispatch_generation = (j.request_body->'reservation'->>'dispatch_generation')::int + 1"
            " and c.scheduled_at = (j.request_body->'reservation'->>'scheduled_at')::timestamptz"
            f" and c.active_proposal_id is null and not ({TAKEN}) order by c.call_id limit %s for update of c", limit)
        if found:
            await repo.leave_job(conn, [c["call_id"] for c in found])
    return len(found)


def _resume(job_id: str, request: dict, call: dict | None, window: Window, now: datetime) -> dict:
    if not call or call["dispatch_job_id"] != job_id:
        return service.rejected("ALREADY_REGISTERED")
    fixed = request["reservation"]
    if ((call["status"], call["version"], call["dispatch_generation"]) != ("REQUESTED", window.version, fixed["dispatch_generation"] + 1)
            or call["scheduled_at"] != datetime.fromisoformat(fixed["scheduled_at"])):
        return service.rejected("CALL_CHANGED")
    if now >= datetime.fromisoformat(request["deadline"]):
        return service.rejected("JOB_EXPIRED")
    return service.result("REPLAY", {"job_id": job_id})


async def _refuse(conn: AsyncConnection, call: dict | None, window: Window, basis: dict, now: datetime) -> str | None:
    if not call or (call["version"], call["status"]) != (window.version, "REQUESTED"):
        return "CALL_CHANGED"
    if not call["scheduled_at"]:
        return "NOT_RESERVATION"
    if call["mode"] != "SOLO":
        return "NOT_SOLO"
    party = await repo.row(conn, "select party_status from parties where party_id = %s", call["party_id"])
    limits, people = call["limits"], call["people"]
    if (party["party_status"] != "ACTIVE" or [p["role"] for p in people] != ["REPRESENTATIVE"] or people[0]["status"] != "ACTIVE"
            or not people[0]["dropoff"] or not limits or None in (limits["ready_at"], limits["headcount"], limits["wait_limit"], call["wait_limit_at"])):
        return "DATA_MISSING"
    if limits["taxi_type"] not in TAXI_TYPES:
        return "UNSUPPORTED_VEHICLE"
    if call["dispatch_job_id"] or call["active_proposal_id"]:
        return "CALL_OWNED"
    scheduled_at = call["scheduled_at"]
    if (call["dispatch_generation"], scheduled_at) != (basis.get("dispatch_generation"), basis.get("scheduled_at")):
        return "CALL_CHANGED"
    # 접수·변경이 저장하는 값(reservations/service.py)과 같아야 한다. 어긋난 기록은 고쳐 읽지 않는다
    minutes = int((scheduled_at - call["requested_at"]).total_seconds() // 60)
    if (limits["wait_limit"], call["wait_limit_at"]) != (minutes, call["requested_at"] + timedelta(minutes=minutes)):
        return "LIMIT_MISMATCH"
    if (window.opens_at, window.closes_at) != (scheduled_at - LEAD, scheduled_at):
        return "STALE_WINDOW"
    if now >= scheduled_at:
        return "WAIT_EXPIRED"
    return "SEARCH_NOT_OPEN" if now < window.opens_at else None


async def _request(conn: AsyncConnection, job_id: str, call: dict, now: datetime) -> dict:
    """좌표와 회원 ID는 싣지 않는다. 장소는 바뀌었는지 볼 수 있게 요약값으로 굳힌다."""
    places = await repo.row(
        conn, "select c.origin::text as origin, c.via::text as via, m.dropoff::text as dropoff from calls c"
        " join party_members m on m.party_id = c.party_id and m.invite_status = 'ACCEPTED' where c.call_id = %s", call["call_id"])
    limits, rep = call["limits"], call["rep_id"]
    return {
        "contract_version": "0.1", "job_id": job_id, "as_of": utc_z(now), "deadline": _exact(call["scheduled_at"]),
        "route_cost_version": None, "route_costs": [], "excluded_combinations": [],
        "calls": [{"call_id": call["call_id"], "version": call["version"], "party_id": call["party_id"], "requested_at": utc_z(call["requested_at"]),
                   "wait_limit_at": utc_z(call["wait_limit_at"]), "policy_id": call["policy_id"], "party_route_version": call["route_version"],
                   "pickup_candidates": []}],
        "party_snapshots": [{"party_id": call["party_id"], "rep_id": rep, "route_version": call["route_version"], "mode": call["mode"],
                             "taxi_type": limits["taxi_type"], "headcount": limits["headcount"], "ready_at": utc_z(limits["ready_at"]),
                             "wait_limit_seconds": limits["wait_limit"] * 60,
                             "participants": [{"participant_id": x["participant_id"], "invite_seq": x["invite_seq"], "dropoff_id": "STOP-1"}
                                              for x in call["people"]]}],
        "reservation": {"scheduled_at": _exact(call["scheduled_at"]), "dispatch_generation": call["dispatch_generation"],
                        "zone_id": limits["zone_id"], "places": hashlib.sha256(canonical(places).encode()).hexdigest()},
    }


def _exact(at: datetime) -> str:
    """초 아래를 자르지 않는다. 자르면 승차 시각 직전에 닫히거나 풀린다."""
    return at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
