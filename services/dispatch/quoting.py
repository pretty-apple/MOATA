from datetime import datetime

from psycopg import AsyncConnection

from dispatch import repository as repo
from dispatch import rules, service

SEATS = 4


async def quote_for(conn: AsyncConnection, job_id: str, candidate_id: str, make_quote, alone: dict | None = None) -> dict:
    """make_quote의 일시 장애는 그대로 올린다. 다시 부르면 같은 근거로 재시도한다."""
    asked = await service.request_quote(conn, job_id, candidate_id, alone)
    if asked["outcome"] != "APPLIED":
        return asked
    request_id, basis = asked["data"]["quote_request_id"], asked["data"]["basis"]
    async with conn.transaction():
        saved = await _reuse(conn, job_id, candidate_id, request_id, basis)
    if saved:
        return saved
    async with conn.transaction():
        quote = await make_quote(conn, basis)
        now = await repo.clock(conn)
    if error := rules.check_quote(basis["candidate"], basis["parties"], quote, now):
        return service.rejected(error)
    async with conn.transaction():
        await repo.lock(conn)  # 계산하는 사이 같은 조건의 견적이 저장됐으면 그것을 쓴다
        if saved := await _reuse(conn, job_id, candidate_id, request_id, basis):
            return saved
        done = await service.record_quote(conn, request_id, quote)
    if done["outcome"] != "APPLIED":
        return done
    return service.result("APPLIED", {"quote_request_id": request_id, "quote_id": quote["quote_id"], "quote": quote})


async def _reuse(conn: AsyncConnection, job_id: str, candidate_id: str, request_id: str, basis: dict) -> dict | None:
    """내 요청과 회원까지 근거가 같은 유효 견적이 있으면 내 빈 요청을 지우고 그 견적을 돌려준다."""
    now = await repo.clock(conn)
    stored = await repo.rows(
        conn, "select q.quote_request_id, q.quote_id, q.quote_body from dispatch_quotes q join dispatch_quotes mine on mine.basis = q.basis"
        " where mine.quote_request_id = %s and q.job_id = %s and q.candidate_id = %s and q.quote_body is not null"
        " order by q.received_at desc", request_id, job_id, candidate_id)
    saved = next((q for q in stored if not rules.check_quote(basis["candidate"], basis["parties"], q["quote_body"], now)), None)
    if not saved:
        return None
    await conn.execute("delete from dispatch_quotes where quote_request_id = %s and quote_body is null", (request_id,))
    return service.result("REPLAY", {"quote_request_id": saved["quote_request_id"], "quote_id": saved["quote_id"], "quote": saved["quote_body"]})


async def _held(conn: AsyncConnection, job_id: str, candidate_id: str | None = None) -> dict | None:
    async with conn.transaction():
        return await repo.row(conn, "select c.proposal_id, c.candidate_id, p.status, p.expires_at from dispatch_context c"
                                    " join proposals p using (proposal_id) where c.job_id = %s"
                                    " and (%s::text is null or c.candidate_id = %s)", job_id, candidate_id, candidate_id)


async def _refuse_alone(conn: AsyncConnection, job_id: str) -> str | None:
    """단독은 지금 호출의 방식·차종·인원이 작업과 같아야 한다. 모범은 즉시 카드·무경유만 받는다."""
    async with conn.transaction():
        job = await repo.row(conn, "select request_body from dispatch_jobs where job_id = %s", job_id)
        if not job:
            return "JOB_NOT_FOUND"
        calls, parties = job["request_body"]["calls"], job["request_body"]["party_snapshots"]
        if len(calls) != 1 or parties[0]["mode"] not in ("SOLO", "PARTY_ONLY"):
            return "NOT_ALONE"
        if await repo.row(conn, "select 1 from calls where call_id = %s and scheduled_at is not null", calls[0]["call_id"]):
            return "RESERVATION_CALL"
        taxi, headcount = parties[0]["taxi_type"], parties[0]["headcount"]
        allowed = (rules.TAXI_TYPE, "DELUXE") if parties[0]["mode"] == "SOLO" else (rules.TAXI_TYPE,)
        if taxi not in allowed or headcount > SEATS:
            return "UNSUPPORTED_VEHICLE"
        if parties[0]["mode"] == "SOLO":
            call = await repo.row(conn, "select c.status, c.mode, c.payment_type, c.via is not null as has_via, k.taxi_type, k.headcount"
                                        " from calls c join call_conditions k using (call_id) where c.call_id = %s", calls[0]["call_id"])
            if not call or (call["mode"], call["taxi_type"], call["headcount"]) != ("SOLO", taxi, headcount):
                return "CALL_CHANGED"
            if taxi == "DELUXE":
                if call["status"] != "REQUESTED":
                    return "CALL_CHANGED"
                if call["payment_type"] != "CARD" or call["has_via"]:
                    return "UNSUPPORTED_CALL"
    return None


async def _replayed(conn: AsyncConnection, held: dict) -> dict:
    """확정됐거나 아직 살아 있는 확보만 다시 돌려준다."""
    async with conn.transaction():
        now = await repo.clock(conn)
    if not service.is_live(held["status"], held["expires_at"], now):
        return service.rejected("HOLD_LOST")
    return service.result("REPLAY", {"proposal_id": held["proposal_id"]})


async def hold_single(conn: AsyncConnection, job_id: str, build_alone, make_quote, supply: dict,
                      cost_until: datetime | None = None) -> dict:
    """build_alone(conn, job_id) -> (후보, 칸 ID) 또는 None. 확보 잠금 안에서 한 번 더 불러 근거가 그대로인지 본다.

    cost_until은 후보를 고른 비용의 유효기한이다. 주면 저장하는 순간까지 검사한다.
    """
    if held := await _held(conn, job_id):
        return await _replayed(conn, held)
    if error := await _refuse_alone(conn, job_id):
        return service.rejected(error)
    built = await build_alone(conn, job_id)
    if not built:
        return service.rejected("NO_CANDIDATE")
    candidate, bay_id = built
    quoted = await quote_for(conn, job_id, candidate["candidate_id"], make_quote, candidate)
    if quoted["outcome"] not in ("APPLIED", "REPLAY"):
        return quoted
    supply = {**supply, "recheck": lambda: build_alone(conn, job_id), "cost_until": cost_until}
    return await service.hold_alone(conn, job_id, candidate, bay_id, quoted["data"]["quote"], supply)


async def propose_pool(conn: AsyncConnection, job_id: str, candidate_id: str, make_quote, propose, supply: dict) -> dict:
    """propose(conn, job_id, candidate_id, quote_request_id, quote_id, supply). #106 propose(conn, Selected)에는 어댑터가 필요하다."""
    if held := await _held(conn, job_id, candidate_id):
        return service.result("REPLAY", {"proposal_id": held["proposal_id"]})
    quoted = await quote_for(conn, job_id, candidate_id, make_quote)
    if quoted["outcome"] not in ("APPLIED", "REPLAY"):
        return quoted
    data = quoted["data"]
    return await propose(conn, job_id, candidate_id, data["quote_request_id"], data["quote_id"], supply)
