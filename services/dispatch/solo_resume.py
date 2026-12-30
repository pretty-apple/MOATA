"""즉시 단독·일행 전용 호출을 어디서부터 이어 갈지 판정하고, 다시 시작한 뒤 후보를 고를 입력을 읽는다 (#278). 실행은 pipeline.start_solo가 맡는다.

판정은 잠금 없이 읽은 것이다. 등록·확보·기사 요청을 실행하는 쪽이 잠금 안에서 소유와 세대를 다시 확인해야 한다.
"""
from datetime import datetime
from typing import NamedTuple

from psycopg import AsyncConnection

from dispatch import repository as repo

CALL = """
    select call_id, status, mode, scheduled_at, wait_limit_at, dispatch_job_id, dispatch_generation, active_proposal_id
      from calls where call_id = %s"""
JOB = "select job_id, request_body from dispatch_jobs where job_id = %s"
PROPOSAL = """
    select p.proposal_id, p.status, p.expires_at from offer_parties o join proposals p using (proposal_id)
     where o.call_id = %s and p.proposal_id = %s"""
ATTEMPT = """
    select attempt_no, decision, closed_at, expires_at from driver_requests
     where proposal_id = %s order by attempt_no desc limit 1"""
TRIP = """
    select t.trip_id from trip_parties y join trips t using (trip_id)
     where y.call_id = %s and y.left_at is null and t.status in ('ASSIGNED', 'IN_PROGRESS')"""
PENDING = """
    select call_no, call_id from calls
     where mode in ('SOLO', 'PARTY_ONLY') and scheduled_at is null and status in ('REQUESTED', 'PROVISIONAL') and call_no > %s
     order by call_no limit %s"""

LOAD_INPUT = "select basis from dispatch_jobs where job_id = %s"

ENDED = ("CANCELED", "UNMATCHED", "COMPLETED", "NO_SHOW")


class Step(NamedTuple):
    """action: REGISTER, HOLD, REQUEST, WAIT_DRIVER, EXPIRE, ASSIGNED, ENDED, SKIP, BLOCKED."""
    action: str
    reason: str | None = None
    job_id: str | None = None
    generation: int | None = None
    proposal_id: str | None = None
    trip_id: str | None = None


def _deadline(job: dict | None, call: dict) -> datetime | None:
    """이 호출의 작업이 맞을 때만 마감을 돌려준다."""
    try:
        body = job["request_body"]
        only, = body["calls"]  # 단독 작업은 한 호출이다
        if not job["job_id"] == body["job_id"] == call["dispatch_job_id"] or only["call_id"] != call["call_id"]:
            return None
        deadline = datetime.fromisoformat(body["deadline"])
    except (KeyError, TypeError, ValueError):
        return None
    return deadline if deadline.utcoffset() is not None else None


def decide(found: dict, now: datetime) -> Step:
    """found = {call, job, proposal, attempt, trip_id}. 근거가 모자라거나 서로 어긋나면 BLOCKED다."""
    call = found["call"]
    if call["mode"] not in ("SOLO", "PARTY_ONLY") or call["scheduled_at"] is not None:
        return Step("SKIP", "NOT_IMMEDIATE_ALONE")
    status = call["status"]
    if status in ENDED:
        return Step("ENDED", status)
    if status in ("CONFIRMED", "BOARDED"):
        return Step("ASSIGNED", trip_id=found["trip_id"]) if found["trip_id"] else Step("BLOCKED", "TRIP_MISSING")
    if status == "PROVISIONAL":
        return _held(found, now)
    if not call["wait_limit_at"]:
        return Step("BLOCKED", "MISSING_LIMIT")
    if now >= call["wait_limit_at"]:
        return Step("EXPIRE", "WAIT_EXPIRED")
    if not call["dispatch_job_id"]:
        return Step("REGISTER")
    deadline = _deadline(found["job"], call)
    if deadline is None:
        return Step("BLOCKED", "JOB_MISMATCH")
    if now >= deadline:  # 마감이 지난 작업은 소유로 보지 않아 다시 등록할 수 있다
        return Step("REGISTER", "JOB_EXPIRED")
    return Step("HOLD", job_id=call["dispatch_job_id"], generation=call["dispatch_generation"])


def _held(found: dict, now: datetime) -> Step:
    proposal, attempt = found["proposal"], found["attempt"]
    pid = found["call"]["active_proposal_id"]
    if not proposal or proposal["proposal_id"] != pid:
        return Step("BLOCKED", "PROPOSAL_MISSING")
    if proposal["status"] != "DRIVER_PENDING":  # 단독·일행 전용은 대표 동의를 받지 않는다
        return Step("BLOCKED", "PROPOSAL_STATE")
    if now >= proposal["expires_at"]:
        return Step("EXPIRE", "HOLD_EXPIRED", proposal_id=pid)
    # 확보 뒤에 대기 한도가 사라지거나 앞당겨지면 만료 정리가 닫거나 마감을 줄인다(expiry.HELD)
    limit = found["call"]["wait_limit_at"]
    if not limit or limit < proposal["expires_at"] or now >= limit:
        reason = "MISSING_LIMIT" if not limit else "WAIT_EXPIRED" if now >= limit else "WAIT_SHORTENED"
        return Step("EXPIRE", reason, proposal_id=pid)
    if not attempt:
        return Step("REQUEST", proposal_id=pid)
    if attempt["decision"] == "ACCEPTED":
        return Step("BLOCKED", "ACCEPTED_NOT_CONFIRMED", proposal_id=pid)
    if attempt["closed_at"] is not None or attempt["decision"] is not None:
        return Step("REQUEST", proposal_id=pid)
    if now >= attempt["expires_at"]:
        return Step("EXPIRE", "REQUEST_EXPIRED", proposal_id=pid)
    return Step("WAIT_DRIVER", proposal_id=pid)


async def read(conn: AsyncConnection, call_id: str) -> Step:
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read read only")
        calls = await repo.rows(conn, CALL, call_id)
        if not calls:
            return Step("BLOCKED", "CALL_NOT_FOUND")
        call = calls[0]
        found = {"call": call, "job": None, "proposal": None, "attempt": None, "trip_id": None}
        if call["dispatch_job_id"]:
            found["job"] = next(iter(await repo.rows(conn, JOB, call["dispatch_job_id"])), None)
        if pid := call["active_proposal_id"]:
            found["proposal"] = next(iter(await repo.rows(conn, PROPOSAL, call_id, pid)), None)
            found["attempt"] = next(iter(await repo.rows(conn, ATTEMPT, pid)), None)
        if call["status"] in ("CONFIRMED", "BOARDED"):
            found["trip_id"] = next((r["trip_id"] for r in await repo.rows(conn, TRIP, call_id)), None)
        return decide(found, await repo.clock(conn))


async def pending(conn: AsyncConnection, after: int, limit: int) -> list[tuple[int, str]]:
    """아직 배정 전인 즉시 단독·일행 전용 호출을 접수 순서로 limit개. 다음에는 마지막 call_no를 after로 준다."""
    async with conn.transaction():
        return [(r["call_no"], r["call_id"]) for r in await repo.rows(conn, PENDING, after, limit)]


async def load_input(conn: AsyncConnection, job_id: str) -> dict | None:
    """service.register_job이 남긴, solo_candidate나 party_flow의 builder에 넘길 입력. 남긴 적이 없거나 모양이 다르면 None이며 지금 값으로 만들지 않는다."""
    job = await repo.row(conn, LOAD_INPUT, job_id)
    basis = job and job["basis"]
    if not isinstance(basis, dict) or len(basis) != 1:
        return None
    (call_id, kept), = basis.items()
    found = kept.get("resume")
    return found if isinstance(found, dict) and found.get("call_id") == call_id else None
