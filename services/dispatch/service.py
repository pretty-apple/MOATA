"""배차 명령: 매칭 작업 등록 → 견적 → 임시 확보와 해제 → 기사 요청과 응답.

명령마다 트랜잭션 하나를 쓰고 결과를 {outcome, data, error}로 돌려준다. hold, is_held, release, request_first는 매칭의 트랜잭션 안에서 돈다.

부르는 쪽이 넘긴 자료는 첫 await 전에 한 번 복사해 그것만 쓴다. 기다리는 동안 원본이 바뀌어도 검사한 것과 저장하는 것이 같다.
"""
import json
import time
from copy import deepcopy
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.errors import ExclusionViolation, UniqueViolation
from psycopg.types.json import Jsonb

from core.http import ApiError, utc_z
from core.idempotency import once
from dispatch import expiry, rules
from dispatch import repository as repo
from dispatch.basis import JobBasis, canonical
from dispatch.conversion_rules import original_deadline
from dispatch.finalize import EvidenceStale, RecheckFailed, finalize_locked
from dispatch.selection import DROP_RESULT, PREPARE_PROPOSAL, evaluate_selection
from dispatch.supply import read_supply
from matching.engine import Candidate

CONFLICTS = {"dispatch_member_holds_pkey": "MEMBER_BUSY", "reservations_no_overlap": "RESELECT_RESOURCE"}

CLOCK_SLACK = 0.1  # 수신 시각을 구할 때 DB 시계 조회가 이보다 오래 걸리면 다시 잰다(초)

DROPPED = ("LATE_RESULT", "SELECTION_DEADLINE_EXCEEDED", "SELECTION_BUDGET_EXCEEDED")  # 서버가 직접 확인해 버린 결과로 남기는 사유


class Late(Exception):
    """쓰는 순간 마감이 지나 있었다. 이 명령이 쓴 것을 되돌린다. 값은 거절 사유다."""


def result(outcome: str, data: dict | None = None, error: str | None = None) -> dict:
    return {"outcome": outcome, "data": data, "error": error}


def rejected(error: str, data: dict | None = None) -> dict:
    return result("REJECTED", data, error)


def _copy_quote(quote):
    """끝까지 복사할 수 없는 견적은 저장할 수도 없다. None으로 두면 모양 검사에서 REQUOTE가 된다. 견적 말고 다른 자료의 오류는 감추지 않는다."""
    try:
        return deepcopy(quote)
    except (RecursionError, TypeError):
        return None


# --- 1단계 결과를 이어받는다

async def register_job(conn: AsyncConnection, request: dict, expected: dict[str, tuple[int, int, int]], *, basis: JobBasis | None = None) -> dict:
    """A에 보내기 직전에 원 요청을 남기고 호출의 작업 소유권을 옮긴다. expected = {호출: (version, route_version, dispatch_generation)}

    처음 등록하려면 요청을 만들 때의 근거가 있어야 한다. new_request가 준 객체에는 들어 있고, 복사본이면 basis로 넘긴다.
    근거가 없으면 지금 값으로 대신하지 않고 거절한다. 이미 등록한 요청을 다시 보낼 때는 근거가 필요 없다.
    """
    basis = getattr(request, "basis", None) if basis is None else basis
    found = getattr(request, "found", None)  # 즉시 단독의 후보 입력. 다시 시작해도 고를 수 있게 근거와 함께 남긴다
    # 기다리는 동안 부른 쪽이 고쳐도 검사한 것과 저장하는 것이 같도록, 처음에 떼어 낸 사본만 쓴다
    job_id, body, expected = request.get("job_id"), canonical(request), {i: tuple(v) for i, v in expected.items()}
    if not isinstance(job_id, str):
        return rejected("JOB_BASIS_MISMATCH")
    request = json.loads(body) if body else {}
    async with conn.transaction():
        await repo.lock(conn)
        saved = await repo.row(conn, "select request_body from dispatch_jobs where job_id = %s", job_id)
        if saved:
            return result("REPLAY", {"job_id": job_id}) if canonical(saved["request_body"]) == body else rejected("JOB_ID_REUSED")
        if basis is None:
            return rejected("JOB_BASIS_REQUIRED")
        was = basis.read(request) if isinstance(basis, JobBasis) else None
        if was is None:
            return rejected("JOB_BASIS_MISMATCH")
        calls, now = await repo.load_calls(conn, list(expected)), await repo.clock(conn)
        if sorted(expected) != sorted(c["call_id"] for c in request["calls"]) or sorted(expected) != sorted(calls):
            return rejected("CALL_CHANGED")
        for call_id, call in calls.items():
            if (call["version"], call["route_version"], call["dispatch_generation"]) != expected[call_id] or call["status"] != "REQUESTED":
                return rejected("CALL_CHANGED")
            if call["wait_limit_at"] is None:
                return rejected("MISSING_LIMIT")
            if now >= call["wait_limit_at"]:
                return rejected("WAIT_EXPIRED")
        # 요청과 expected를 따로 읽는 사이에 바뀐 것도 여기서 걸린다
        if any(was[i]["versions"] != list(expected[i]) for i in calls):
            return rejected("CALL_CHANGED")
        if error := _find_basis_change(was, calls):
            return rejected(error)
        # 회원 ID와 좌표는 A에 보내는 원 요청에 넣지 않고 따로 남긴다. 견적과 확보 전에 다시 대조한다
        stored = repo.basis_of(calls)
        if found:
            stored[found["call_id"]]["resume"] = found
        await conn.execute("insert into dispatch_jobs (job_id, request_body, basis) values (%s, %s, %s)", (job_id, Jsonb(request), Jsonb(stored)))
        await conn.execute("update calls set dispatch_job_id = %s, dispatch_generation = dispatch_generation + 1 where call_id = any(%s)",
                           (job_id, list(calls)))
        return result("APPLIED", {"job_id": job_id})


async def record_result(conn: AsyncConnection, match: dict, state: dict, started: float) -> dict:
    """A의 응답으로 B가 직접 고르고, 응답과 선택을 한 번만 남긴다. started는 응답이 서버에 닿았을 때의 time.monotonic()이다.

    고르는 동안에는 배차 잠금을 쥐지 않는다. 늦었거나 시간·탐색 한도 안에 고르지 못한 결과는 버린 것으로 남겨 다시 고르지 않는다.
    다른 작업의 응답이나 형식이 틀린 응답은 저장하지 않아, 뒤에 온 제대로 된 응답을 막지 않는다.
    """
    match, state = deepcopy((match, state))
    job_id = state["job_id"]
    async with conn.transaction():
        job = await repo.row(conn, "select * from dispatch_jobs where job_id = %s", job_id)
    if reply := _find_recorded(job, match):
        return reply
    done = evaluate_selection(match, {**state, "request": job["request_body"]}, elapsed=lambda: time.monotonic() - started)
    if done.selection["action"] == DROP_RESULT and done.diagnostics[0].reason not in DROPPED:
        return rejected(done.diagnostics[0].reason)
    async with conn.transaction():
        await repo.lock(conn)
        job = await repo.row(conn, "select * from dispatch_jobs where job_id = %s for update", job_id)
        if reply := _find_recorded(job, match):
            return reply
        calls = await repo.load_calls(conn, [c["call_id"] for c in job["request_body"]["calls"]])
        if any(c["dispatch_job_id"] != job_id for c in calls.values()):  # 작업 ID는 한 번만 등록되므로 같으면 세대도 같다
            return rejected("STALE_JOB")
        await conn.execute("update dispatch_jobs set result_body = %s, selection_body = %s, received_at = %s where job_id = %s",
                           (Jsonb(match), Jsonb(done.selection), state["now"], job_id))
        return result("APPLIED", done.selection)


def _find_recorded(job: dict | None, match: dict) -> dict | None:
    if not job:
        return rejected("JOB_NOT_FOUND")
    if job["result_body"] is None:
        return None
    return result("REPLAY", job["selection_body"]) if job["result_body"] == match else rejected("RESULT_ALREADY_RECORDED")


# --- 2단계 임시 확보

def held(p: dict) -> dict:
    return {"proposal_id": p["proposal_id"], "version": p["version"], "proposal_status": p["status"], "quote_id": p["quote_id"],
            "bay_id": p["snapshot"]["bay_id"], "seat_count": p["snapshot"]["seat_count"], "respond_by": p["rep_by"] and utc_z(p["rep_by"]),
            "held_at": utc_z(p["held_at"]), "hold_expires_at": utc_z(p["reservation"]["expires_at"])}


def find_selected(job: dict, candidate_id: str) -> tuple[dict, str] | None:
    """저장해 둔 선택에서 후보와 칸을 찾는다."""
    selection = job["selection_body"]
    if not selection or selection["action"] != PREPARE_PROPOSAL:
        return None
    chosen = next((s for s in selection["selected"] if s["candidate_id"] == candidate_id), None)
    return chosen and (next(c for c in job["result_body"]["candidates"] if c["candidate_id"] == candidate_id), chosen["bay_id"])


def _is_alone(job: dict, candidate: dict) -> bool:
    return len(candidate["calls"]) == len(job["request_body"]["calls"]) == 1


def _find_job_change(job: dict, calls: dict) -> str | None:
    """작업을 등록한 뒤 참여자 자리의 회원이나 하차 위치가 바뀌었는지. 근거 없이 등록된 옛 작업은 쓰지 않는다."""
    return _find_basis_change(job["basis"], calls) if job["basis"] is not None else "JOB_OUTDATED"


def _find_basis_change(was: dict, calls: dict) -> str | None:
    basis = repo.basis_of(calls)
    if any(basis[i]["members"] != was[i]["members"] for i in calls):
        return "PARTY_CHANGED"
    return "ROUTE_CHANGED" if any(basis[i]["dropoffs"] != was[i]["dropoffs"] for i in calls) else None


def _as_of(job: dict, calls: dict) -> str | None:
    return job["request_body"]["as_of"] if len(calls) == 2 else None


def _quote_basis(job: dict, candidate: dict, calls: dict) -> dict:
    """견적을 물은 조건. 작업·호출 버전·경로·비용 버전·승차 시각·차종·정책·참여자 중 하나라도 다르면 다른 견적이 필요하다."""
    taxi = next(iter(calls.values()))["limits"]["taxi_type"]  # 합승은 check_group이 한 차종만 받는다
    return {"job_id": job["job_id"], "route_cost_version": job["request_body"]["route_cost_version"], "taxi_type": taxi,
            "candidate": candidate, "parties": rules.fare_parties(calls)}


async def request_quote(conn: AsyncConnection, job_id: str, candidate_id: str, alone: dict | None = None) -> dict:
    """E에 견적을 묻기 직전에 물은 조건을 남긴다. 돌려준 quote_request_id로 record_quote를 부른다. alone은 hold_alone에 넘길 후보다."""
    alone = deepcopy(alone)
    async with conn.transaction():
        await repo.lock(conn)
        job = await repo.row(conn, "select * from dispatch_jobs where job_id = %s for update", job_id)
        if not job:
            return rejected("JOB_NOT_FOUND")
        found = find_selected(job, candidate_id)
        candidate = (alone if _is_alone(job, alone) else None) if alone else found and found[0]
        if not candidate or candidate["candidate_id"] != candidate_id:
            return rejected("NOT_SELECTED")
        calls, now = await repo.load_calls(conn, [c["call_id"] for c in candidate["calls"]]), await repo.clock(conn)
        if error := await _check_calls(conn, job, candidate, calls, now):
            return await _member_busy(conn, calls) if error == "MEMBER_BUSY" else rejected(error)
        if error := _find_job_change(job, calls):
            return rejected(error)
        request_id, basis = f"qr_{uuid4().hex}", _quote_basis(job, candidate, calls)
        kept = {**basis, "members": {i: repo.members_of(c) for i, c in calls.items()}}  # 회원 ID는 남겨 두기만 하고 E에 보낼 조건에는 넣지 않는다
        await conn.execute("insert into dispatch_quotes (quote_request_id, job_id, candidate_id, basis, requested_at) values (%s, %s, %s, %s, %s)",
                           (request_id, job_id, candidate_id, Jsonb(kept), now))
        return result("APPLIED", {"quote_request_id": request_id, "basis": basis})


async def record_quote(conn: AsyncConnection, quote_request_id: str, quote: dict) -> dict:
    """E의 회신을 물었던 요청에 묶는다. 다른 요청에 이미 묶인 견적이나 다른 경로의 견적은 받지 않는다. 금액이 맞는지는 확보할 때 검사한다."""
    quote = _copy_quote(quote)
    async with conn.transaction():
        await repo.lock(conn)
        asked_for = await repo.row(conn, "select * from dispatch_quotes where quote_request_id = %s for update", quote_request_id)
        if not asked_for or not rules.is_quote_form(quote, asked_for["basis"]["candidate"]):
            return rejected("REQUOTE")
        if asked_for["quote_body"] is not None:
            return result("REPLAY", {"quote_id": asked_for["quote_id"]}) if asked_for["quote_body"] == quote else rejected("REQUOTE")
        candidate = asked_for["basis"]["candidate"]
        if any(quote.get(k) != candidate[k] for k in ("candidate_id", "route_plan_id", "route_plan_version")):
            return rejected("REQUOTE")
        if await repo.row(conn, "select 1 from dispatch_quotes where quote_id = %s", quote["quote_id"]):
            return rejected("REQUOTE")
        await conn.execute("update dispatch_quotes set quote_id = %s, quote_body = %s, received_at = clock_timestamp() where quote_request_id = %s",
                           (quote["quote_id"], Jsonb(quote), quote_request_id))
        return result("APPLIED", {"quote_id": quote["quote_id"]})


async def hold(conn: AsyncConnection, proposal_id: str, job_id: str, candidate_id: str, quote: dict | None, supply: dict,
               shown: dict | None) -> dict:
    """매칭이 만든 동승 제안에 호출·사람·칸을 묶는다. 특정 기사는 잡지 않는다. quote는 record_quote로 남긴 것이어야 한다.

    부르는 쪽이 같은 트랜잭션에서 repo.lock을 먼저 얻고 제안과 두 일행의 행을 넣은 뒤 부른다. APPLIED가 아니면 그 트랜잭션을 되돌려야 한다.
    shown은 두 대표에게 보일 경로(매칭의 Candidate를 JSON으로 바꾼 것)다. 그대로 남겨 두고 동의·요청·확정 때마다 제안에 적힌 것과 대조한다. 제안의 마감과 알림은 부르는 쪽이 쓴다. 같은 작업과 후보로 이미 확보했으면 REPLAY로 먼저 만든 제안을 준다.
    """
    quote, (supply, shown) = _copy_quote(quote), deepcopy((supply, shown))
    return await _try_hold(conn, job_id, candidate_id, lambda job: find_selected(job, candidate_id), quote, supply, True, proposal_id, shown)


async def hold_alone(conn: AsyncConnection, job_id: str, candidate: dict, bay_id: str, quote: dict | None, supply: dict) -> dict:
    """단독·일행 전용 한 호출. 대표 동의 없이 바로 기사를 찾는다. 경로와 칸은 호출부가 검증해 넘긴다."""
    quote, (candidate, supply) = _copy_quote(quote), deepcopy((candidate, supply))
    return await _hold(conn, job_id, candidate["candidate_id"], lambda job: (candidate, bay_id) if _is_alone(job, candidate) else None, quote, supply)


async def _blocked(conn: AsyncConnection, error: str, holders: set[str]) -> dict:
    """holders가 쥐고 있어 확보할 수 없다. 모두 정리만 남은 만료 제안이면 곧 풀리므로 결론을 미룬다."""
    return result("DEFERRED", error="CLEANUP_PENDING") if holders and holders <= await expiry.find_due(conn) else rejected(error)


async def _member_busy(conn: AsyncConnection, calls: dict) -> dict:
    return await _blocked(conn, "MEMBER_BUSY", set() if await repo.is_double_booked(conn, calls) else await repo.find_member_holders(conn, calls))


async def _check_cars(conn: AsyncConnection, need: dict, supply: dict, now: datetime) -> dict | None:
    """이미 확보한 조까지 모두 다른 차를 탈 수 있으면 None. 만료 제안만 정리하면 탈 수 있을 때는 결론을 미룬다."""
    needs, drivers = await repo.load_needs(conn, now), await repo.load_drivers(conn)
    edges, unknown = repo.find_edges([need, *needs], drivers, supply, now)
    if rules.can_cover(edges):
        return None
    if any(unknown.values()):
        return result("DEFERRED", error="ETA_UNKNOWN")
    if cars := await _load_cars_after_cleanup(conn, now):
        needs, drivers = cars
        edges, unknown = repo.find_edges([need, *needs], drivers, supply, now)
        if any(unknown.values()) or rules.can_cover(edges):
            return result("DEFERRED", error="CLEANUP_PENDING")
    return rejected("RESELECT_RESOURCE")


async def _load_cars_after_cleanup(conn: AsyncConnection, now: datetime, except_id: str | None = None) -> tuple[list[dict], list[dict]] | None:
    """기한이 지난 제안과 기사 요청을 정리하고 나면 차가 필요할 다른 조와, 그때의 기사. 정리할 것이 없으면 None."""
    due, late = await expiry.find_due(conn), await expiry.find_late_requests(conn)
    if not due | late:
        return None
    needs = [n for n in await repo.load_needs(conn, now, except_id, late) if n["proposal_id"] not in due]
    return needs, [{**d, "asked_by": None} if d["asked_by"] in due | late else d for d in await repo.load_drivers(conn)]


async def _hold(conn, job_id, candidate_id, pick, quote, supply) -> dict:
    """만료됐지만 아직 정리되지 않은 제안이 차나 칸을 쥐고 있으면, 따로 정리해 저장하고 처음부터 다시 읽는다."""
    for _ in range(2):  # 그래도 남으면 이번에는 미루고 다음 주기에 이어 간다
        if (reply := await _try_hold(conn, job_id, candidate_id, pick, quote, supply, False)) is not None:
            return reply
        await expiry.settle(conn)
    return await _try_hold(conn, job_id, candidate_id, pick, quote, supply, True)


def _is_shown_right(shown: dict | None, candidate: dict) -> bool:
    """대표에게 보일 경로가 읽을 수 있는 형식이고 고른 후보의 것인지. 아니면 확보해도 다음 확인에서 바뀐 것으로 보고 닫게 된다."""
    try:
        c = Candidate.model_validate(shown)
    except ValueError:
        return False
    return (c.candidate_id, c.route_plan_id, c.route_plan_version, c.pickup_point_id, c.headcount, c.pickup_at) == (
        *(candidate[k] for k in ("candidate_id", "route_plan_id", "route_plan_version", "pickup_point_id", "seat_count")),
        datetime.fromisoformat(candidate["route_plan"]["pickup_at"]))


def _is_same_offer(p: dict | None, offers: dict[str, tuple], pickup_at: datetime, now: datetime) -> bool:
    """매칭이 만든 제안이 지금 확보하려는 후보·견적과 같고, 아직 아무도 답하지 않은 살아 있는 제안인지."""
    if not p or (p["status"], p["pickup_at"]) != ("REP_PENDING", pickup_at) or now >= p["expires_at"]:
        return False
    is_new = all(o["decision"] is None and o["replied_at"] is None for o in p["offers"].values())
    return is_new and {i: tuple(o[k] for k in rules.OFFER) for i, o in p["offers"].items()} == offers


def is_live(status: str, expires_at: datetime, now: datetime) -> bool:
    """확정됐거나 아직 살아 있는 확보인지. 만료 정각은 끝난 것이다."""
    return status == "CONFIRMED" or status != "CLOSED" and now < expires_at


def _apply_by(job: dict, until: datetime, supply: dict) -> datetime:
    """단독 확보를 저장할 수 있는 끝. 확보 마감은 늘리거나 줄이지 않는다."""
    if not supply.get("recheck"):
        return until
    return min(until, datetime.fromisoformat(job["request_body"]["deadline"]), *filter(None, [supply.get("cost_until")]))


def _choice(candidate: dict, bay_id: str) -> tuple:
    """견적이 묶인 선택. 승차 시각은 지금 시각을 따라 밀리므로 넣지 않고 저장 조건이 따로 본다."""
    return (bay_id, candidate["zone_id"], candidate["pickup_point_id"], candidate["seat_count"], candidate["calls"],
            candidate["route_plan"]["legs"])


async def _try_hold(conn, job_id, candidate_id, pick, quote, supply, is_last, proposal_id=None, shown=None) -> dict | None:
    async with conn.transaction():
        await repo.lock(conn)
        job = await repo.row(conn, "select * from dispatch_jobs where job_id = %s for update", job_id)
        if not job:
            return rejected("JOB_NOT_FOUND")
        saved = await repo.row(conn, "select proposal_id from dispatch_context where job_id = %s and candidate_id = %s", job_id, candidate_id)
        if saved:
            found = await repo.load_proposal(conn, saved["proposal_id"])
            if supply.get("recheck") and not is_live(found["status"], found["expires_at"], await repo.clock(conn)):
                return rejected("HOLD_LOST")
            return result("REPLAY", held(found))
        picked = pick(job)
        if not picked:
            return rejected("NOT_SELECTED")
        candidate, bay_id = picked
        calls = await repo.load_calls(conn, [c["call_id"] for c in candidate["calls"]])
        offered = await repo.load_offers(conn, proposal_id) if proposal_id else None
        await repo.lock_drivers(conn, [], True)  # 특정 차를 잡지는 않지만, 바뀌는 중인 기사를 있는 것으로 세지 않는다
        place, now = await repo.load_place(conn, candidate["zone_id"], bay_id), await repo.clock(conn)
        error = await _check_calls(conn, job, candidate, calls, now)
        if error and error != "MEMBER_BUSY":
            return rejected(error)
        # 단독은 견적을 받는 동안 비용 기한이나 작업 마감이 지났을 수 있어 잠금 안에서 다시 고른다. 근거가 낡았으면 예외가 오른다
        if recheck := supply.get("recheck"):
            if not (again := await recheck()):
                return rejected("NO_CANDIDATE")
            if _choice(*again) != _choice(candidate, bay_id):
                return rejected("REQUOTE")
        if not is_last and await expiry.has_ours_due(conn):
            return None
        if error:
            return await _member_busy(conn, calls)
        if supply["route_cost_version"] is None:
            return result("DEFERRED", error="ROUTE_COST_UNKNOWN")
        if supply["route_cost_version"] != job["request_body"]["route_cost_version"]:
            return rejected("STALE_COST")
        linked = rules.is_quote_form(quote, candidate) and await repo.row(conn, "select quote_request_id, basis from dispatch_quotes where job_id = %s and candidate_id = %s"
                                                " and quote_id = %s and quote_body = %s", job_id, candidate_id, quote["quote_id"], Jsonb(quote))
        if not linked or linked["basis"] != {
                **_quote_basis(job, candidate, calls), "members": {i: repo.members_of(c) for i, c in calls.items()}}:
            return rejected("REQUOTE")
        if error := _find_job_change(job, calls):
            return rejected(error)
        if error := rules.check_quote(candidate, rules.fare_parties(calls), quote, now):
            return rejected(error)

        pickup_at, seats = datetime.fromisoformat(candidate["route_plan"]["pickup_at"]), candidate["seat_count"]
        if proposal_id and not _is_shown_right(shown, candidate):
            return rejected("OFFER_MISMATCH")
        # 매칭은 확보한 뒤에 경로를 적으므로 아직 비어 있을 수 있다. 이미 적혀 있으면 그것과도 같아야 한다
        if proposal_id and offered and offered["route_plan"] and not repo.is_same_route(offered["route_plan"], shown):
            return rejected("OFFER_MISMATCH")
        if proposal_id and not _is_same_offer(offered, rules.offers_of(calls, quote, candidate["route_plan"], pickup_at), pickup_at, now):
            return rejected("OFFER_MISMATCH")
        if not place or not place["policy"] or place["policy"]["pickup_point_id"] != candidate["pickup_point_id"]:
            return rejected("POLICY_MISSING")
        sent = {c["call_id"]: c for c in job["request_body"]["calls"] if c["call_id"] in calls}
        walks = {i: next(x["walk_seconds"] for x in c["pickup_candidates"] if x["pickup_point_id"] == candidate["pickup_point_id"]) for i, c in sent.items()}
        if error := rules.check_limits(calls, walks, candidate["route_plan"], now):
            return rejected(error)
        end_at = pickup_at + timedelta(seconds=place["policy"]["stop_seconds"])
        if await repo.find_block(conn, place, pickup_at, end_at, now):
            return rejected("RESELECT_RESOURCE")
        secure_by = pickup_at - timedelta(seconds=place["policy"]["cutoff_lead_seconds"])
        quote_until = datetime.fromisoformat(quote["valid_until"])
        waits = [*(c["wait_limit_at"] for c in calls.values()), *(datetime.fromisoformat(c["wait_limit_at"]) for c in sent.values())]
        until = rules.hold_until(now, *waits, secure_by, quote_until, pickup_at)
        if now >= until:
            return rejected("HOLD_EXPIRED")

        # 살아 있는 제안이 쥔 칸은 정리를 기다려도 나지 않는다. 차를 따지며 결론을 미루기 전에 답한다
        holders = await repo.find_bay_holders(conn, bay_id, pickup_at, end_at)
        if holders and not holders <= await expiry.find_due(conn):
            return rejected("RESELECT_RESOURCE")

        is_pool = proposal_id is not None
        need = {"proposal_id": proposal_id or "", "zone_id": place["zone_id"], "pickup_at": pickup_at, "seat_count": seats, "is_pool": is_pool,
                "taxi_type": next(iter(calls.values()))["limits"]["taxi_type"], "tried": await repo.find_refused(conn, list(calls))}
        if reply := await _check_cars(conn, need, supply, now):
            return reply

        plan = {"candidate_id": candidate_id, "route_plan_id": candidate["route_plan_id"], "version": candidate["route_plan_version"], **candidate["route_plan"]}
        snapshot = {"shown": shown, "quote": quote, "quote_request_id": linked["quote_request_id"], "route_plan": plan, "route_cost_version": supply["route_cost_version"],
                    "policy_revision": place["policy"]["revision"], "stop_seconds": place["policy"]["stop_seconds"], "location": place["location"],
                    "pickup_point_id": candidate["pickup_point_id"], "bay_id": bay_id, "seat_count": seats, "as_of": _as_of(job, calls),
                    "calls": {i: {"version": c["version"], "party_id": c["party_id"], "party_route_version": c["route_version"], "policy_id": c["policy_id"],
                                  "rep_id": c["rep_id"], "participants": [x["participant_id"] for x in c["people"]],
                                  "members": repo.members_of(c), "walk_seconds": walks[i],
                                  "requested_at": c["requested_at"].isoformat(), "wait_limit": c["limits"]["wait_limit"],
                                  "dropoffs": repo.dropoffs_of(c)}
                              for i, c in calls.items()}}
        p = {**(offered or {"proposal_id": None, "version": 1, "status": "DRIVER_PENDING"}), "pickup_at": pickup_at, "route_plan": plan,
             "zone_id": place["zone_id"], "held_at": now, "rep_by": rules.rep_until(now, until) if is_pool else None, "secure_by": secure_by,
             "quote_id": quote["quote_id"], "quote_until": quote_until, "snapshot": snapshot, "calls": calls, "place": place, "bay_id": bay_id,
             "job_id": job_id, "candidate_id": candidate_id, "end_at": end_at,
             "leave_by": pickup_at - timedelta(seconds=max(walks.values())),
             "apply_by": _apply_by(job, until, supply), "reservation": {"expires_at": until}}
        # 견적을 받고 검사하는 동안 비용이 교체되거나 끝났을 수 있다. 저장 직전에 공급자에게 한 번 더 묻는다
        if (is_current := supply.get("is_current")) and not await is_current():
            return rejected("STALE_COST")
        try:
            async with conn.transaction():
                await _save_hold(conn, p, quote, now)
        except Late as e:
            return rejected(str(e))
        except (UniqueViolation, ExclusionViolation) as e:
            if e.diag.constraint_name not in CONFLICTS:
                raise
            if CONFLICTS[e.diag.constraint_name] == "MEMBER_BUSY":
                return await _member_busy(conn, calls)
            return await _blocked(conn, "RESELECT_RESOURCE", await repo.find_bay_holders(conn, bay_id, pickup_at, end_at))
        return result("APPLIED", held(p))


async def _has_agreed_limit(conn, call) -> bool:
    """대기 마감이 접수 때 동의한 한도인지. 방식 전환으로 생긴 호출은 원호출의 최초 마감을 물려받으므로 부모를 따라가 대조한다."""
    limits = call["limits"]
    if not limits or not limits["wait_limit"]:
        return False
    history, seen, child = [], {call["call_id"]}, call
    while child["parent_call_id"] and child["parent_call_id"] not in seen:  # 끝난 호출은 바뀌지 않아 잠그지 않는다
        parent = await repo.row(conn, "select call_id, parent_call_id, party_id, status, requested_at, wait_limit_at from calls where call_id = %s",
                                child["parent_call_id"])
        parent["limits"] = await repo.row(conn, "select wait_limit, headcount from call_conditions where call_id = %s", parent["call_id"])
        parent["people"] = await repo.rows(conn, "select member_id from party_members where party_id = %s and invite_status = 'ACCEPTED'", parent["party_id"])
        parent["ended"] = await repo.row(
            conn, "select call_id, before_status, after_status, reason, occurred_at from call_events where call_id = %s and after_status = %s"
            " and before_status is distinct from after_status order by occurred_at desc, event_no desc limit 1", parent["call_id"], parent["status"])
        history.append(parent)
        seen.add(parent["call_id"])
        if not parent["ended"] or parent["ended"]["reason"] != "MODE_CHANGED":
            break
        child = parent
    if history and history[0]["ended"] and history[0]["ended"]["reason"] == "MODE_CHANGED":
        return original_deadline(call, history) is not None
    return call["wait_limit_at"] == call["requested_at"] + timedelta(minutes=limits["wait_limit"])


async def _check_calls(conn, job, candidate, calls, now) -> str | None:
    """작업 소유권과, A에 보낸 일행이 지금도 그대로인지."""
    refs = {c["call_id"]: c for c in candidate["calls"]}
    sent = {c["call_id"]: c for c in job["request_body"]["calls"]}
    snapshots = {p["party_id"]: p for p in job["request_body"]["party_snapshots"]}
    if set(refs) != set(calls) or not set(refs) <= set(sent):
        return "CALL_CHANGED"
    for call_id, call in calls.items():
        if call["dispatch_job_id"] != job["job_id"] or call["status"] != "REQUESTED" or call["active_proposal_id"]:
            return "STALE_JOB"
        if call["version"] != refs[call_id]["version"] or call["policy_id"] != sent[call_id]["policy_id"]:
            return "CALL_CHANGED"
        if not await _has_agreed_limit(conn, call):
            return "MISSING_LIMIT"
        if now >= min(call["wait_limit_at"], datetime.fromisoformat(sent[call_id]["wait_limit_at"])):
            return "WAIT_EXPIRED"
        if not rules.is_ready({call_id: call}, _as_of(job, calls), now):
            return "NOT_READY"
        party = snapshots.get(call["party_id"])
        if (not party or call["route_version"] != refs[call_id]["party_route_version"] or party["rep_id"] != call["rep_id"]
                or sorted(x["participant_id"] for x in party["participants"]) != [x["participant_id"] for x in call["people"]]):
            return "PARTY_CHANGED"
    if error := rules.check_group(calls, candidate["seat_count"]):
        return error
    if len(calls) == 2 and await repo.row(conn, "select 1 from dispatch_exclusions where call_lo = %s and call_hi = %s", *sorted(calls)):
        return "EXCLUDED_PAIR"
    return "MEMBER_BUSY" if await repo.is_busy(conn, calls) else None


async def _save_hold(conn, p, quote, now) -> None:
    if not p["proposal_id"]:
        await _save_alone(conn, p, quote)
    pid, until = p["proposal_id"], p["reservation"]["expires_at"]
    apply_by = p.get("apply_by", until)
    await conn.execute(
        "insert into dispatch_context (proposal_id, job_id, candidate_id, zone_id, held_at, rep_by, secure_by, quote_id, quote_until, snapshot)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (pid, p["job_id"], p["candidate_id"], p["zone_id"], now, p["rep_by"], p["secure_by"], p["quote_id"], p["quote_until"], Jsonb(p["snapshot"])))
    for member_id, call_id in sorted((x["member_id"], i) for i, c in p["calls"].items() for x in c["people"]):
        await conn.execute("insert into dispatch_member_holds (member_id, proposal_id, call_id) values (%s, %s, %s)", (member_id, pid, call_id))
    await conn.execute("insert into reservations (bay_id, proposal_id, start_at, end_at, seat_count, status, expires_at) values (%s, %s, %s, %s, %s, 'HELD', %s)",
                       (p["bay_id"], pid, p["pickup_at"], p["end_at"], p["snapshot"]["seat_count"], until))
    changed = await repo.change(
        conn, "update calls set status = 'PROVISIONAL', active_proposal_id = %s, dispatch_job_id = null, dispatch_generation = dispatch_generation + 1"
        " where call_id = any(%s) and status = 'REQUESTED' and dispatch_job_id = %s and active_proposal_id is null and %s > clock_timestamp()"
        " and %s >= clock_timestamp()", pid, list(p["calls"]), p["job_id"], apply_by, p["leave_by"])
    if changed != len(p["calls"]):
        now = await repo.clock(conn)
        if now >= apply_by:
            raise Late("HOLD_EXPIRED")
        raise Late("PICKUP_UNREACHABLE") if now > p["leave_by"] else repo.DispatchLost(pid)
    await repo.note(conn, p, "HELD", "SYSTEM", now)
    for call_id in p["calls"]:
        await repo.note_call(conn, call_id, "REQUESTED", "PROVISIONAL", None, "SYSTEM", now)


async def _save_alone(conn, p, quote) -> None:
    """대표 동의가 필요 없는 단독·일행 전용 제안."""
    pid = p["proposal_id"] = (await repo.row(
        conn, "insert into proposals (pickup_at, expires_at, status, route_plan, entrance) values (%s, %s, %s, %s, %s) returning proposal_id",
        p["pickup_at"], p["reservation"]["expires_at"], p["status"], Jsonb(p["route_plan"]), p["place"]["entrance"]))["proposal_id"]
    [(call_id, offer)] = rules.offers_of(p["calls"], quote, p["route_plan"], p["pickup_at"]).items()
    p["offers"] = {call_id: await repo.row(
        conn, f"insert into offer_parties (proposal_id, call_id, {', '.join(rules.OFFER)}) values (%s, %s, %s, %s, %s, %s, %s, %s) returning *", pid, call_id, *offer)}


async def release(conn: AsyncConnection, proposal_id: str, reason: str, canceled: repo.Canceled | None = None) -> dict[str, str]:
    """매칭이 닫는 동승 제안의 칸·사람·호출을 푼다. 부르는 쪽의 트랜잭션 안에서 돈다. {풀려난 호출: 다음 상태}이고, 이미 풀렸으면 비어 있다."""
    await repo.lock(conn)
    p, now = await repo.load_proposal(conn, proposal_id), await repo.clock(conn)
    return await repo.release(conn, p, reason, now, canceled=canceled) if p else {}


async def is_held(conn: AsyncConnection, proposal_id: str) -> bool:
    """확보한 회원·칸·조건이 지금도 그대로이고 기한 안인지. 매칭이 닫을 제안이면 앞당겨진 한도에 맞춰 마감도 줄인다. 다른 것은 풀지 않는다."""
    await repo.lock(conn)
    p, now = await repo.load_current(conn, proposal_id)
    if not p or p["status"] not in repo.ACTIVE:
        return False
    if not repo.is_ours(p):
        await repo.shorten(conn, p, now)
    return await _find_broken(conn, p, now) is None


# --- 3단계 기사 요청

def _closed(p: dict) -> dict:
    """이미 끝났거나 방금 닫은 제안. 종료 사유를 오류 이름에 맞춘다."""
    reason = p["close_reason"]
    return rejected(reason if reason == "RECHECK_FAILED" else "PROPOSAL_CLOSED", {"proposal_status": p["status"], "close_reason": reason})


def _replay(receipt: dict, is_same: bool) -> dict:
    if not is_same:
        return rejected("DECISION_CONFLICT")
    return result("REPLAY", {**(receipt["data"] or {}), "duplicate": True}, receipt["error"])


async def _find_broken(conn: AsyncConnection, p: dict, now: datetime, cost_version: str | None = None) -> str | None:
    """전체 확보가 끝났거나 확보한 조건이 깨졌으면 그 이유."""
    if now >= p["expires_at"]:
        return "HOLD_EXPIRED"
    if repo.is_torn(p):
        return "HANDOFF_LOST"
    if p["status"] == "DRIVER_PENDING" and not repo.has_consent(p):
        return "CONSENT_MISSING"
    return await repo.find_change(conn, p, now, cost_version)


def asked(p: dict, attempt: dict) -> dict:
    saved = p["snapshot"]
    return {"proposal_id": p["proposal_id"], "version": p["version"], "attempt_no": attempt["attempt_no"], "proposal_status": p["status"],
            "requested_at": utc_z(attempt["requested_at"]), "respond_by": utc_z(attempt["expires_at"]), "quote_id": p["quote_id"],
            "estimated_income_krw": saved["quote"]["estimated_income_krw"], "passenger_count": saved["seat_count"],
            "pickup": {"zone_id": p["zone_id"], "pickup_point_id": saved["pickup_point_id"], "bay_id": saved["bay_id"], "pickup_at": utc_z(p["pickup_at"])}}


async def request_first(conn: AsyncConnection, proposal_id: str, version: int, supply: dict) -> dict:
    """두 대표가 동의한 제안의 첫 기사 요청. 매칭이 인계 완료를 남기는 트랜잭션 안에서 돈다. 제안을 닫지 않고, 거절이면 매칭이 닫는다."""
    supply = read_supply(supply)
    async with conn.transaction():
        await repo.lock(conn)
        p, now = await repo.load_current(conn, proposal_id, is_asking=True)
        if not p or (p["version"], p["status"]) != (version, "DRIVER_PENDING"):
            raise repo.DispatchLost(proposal_id)
        if p["attempts"]:
            current = repo.open_attempt_of(p)
            if not current or [a["attempt_no"] for a in p["attempts"]] != [1]:  # 인계가 끝나지 않았는데 이미 다음 차례다. 새로 묻지 않고 닫는다
                return rejected("RECHECK_FAILED", {"detail": "HANDOFF_LOST"})
            return result("REPLAY", asked(p, current))
        await repo.shorten(conn, p, now)
        if detail := await _find_broken(conn, p, now, supply["route_cost_version"]):
            return rejected("RECHECK_FAILED", {"detail": detail})
        return await _ask(conn, p, supply, now)


async def open_attempt(conn: AsyncConnection, proposal_id: str, version: int, last_no: int, supply: dict) -> dict:
    """다음 기사 한 명에게 요청한다. last_no는 부르는 쪽이 본 마지막 차례다. 워커 둘이 같이 불러도 한 건만 열린다.

    동승 제안의 첫 요청은 여기서 열지 않는다. 매칭의 인계(request_first)로만 시작한다.
    """
    supply = read_supply(supply)
    async with conn.transaction():
        await repo.lock(conn)
        p, now = await repo.load_current(conn, proposal_id, is_asking=True)
        if not p:
            return rejected("PROPOSAL_NOT_FOUND")
        if p["version"] != version:
            return rejected("STALE_VERSION")
        if p["status"] != "DRIVER_PENDING":
            return rejected("PROPOSAL_CLOSED", {"proposal_status": p["status"], "close_reason": p["close_reason"]})
        if not repo.is_ours(p):
            return rejected("NOT_HANDED_OVER")
        if repo.is_torn(p):
            await repo.close_proposal(conn, p, "RECHECK_FAILED", now, "HANDOFF_LOST")
            return _closed(p)
        current = repo.open_attempt_of(p)
        if last_no != len(p["attempts"]):  # 그사이 다른 워커가 차례를 넘겼다. 들고 온 자료도 옛것이라 읽기만 한다
            return result("REPLAY", current and asked(p, current))
        await repo.shorten(conn, p, now)
        if detail := await _find_broken(conn, p, now, supply["route_cost_version"]):
            await repo.close_proposal(conn, p, "RECHECK_FAILED", now, detail)
            return _closed(p)
        if current and now < current["expires_at"]:
            return result("REPLAY", asked(p, current))
        if current:
            await repo.close_attempt(conn, p, current, "TIMEOUT", now)
            await repo.note(conn, p, "DRIVER_TIMEOUT", "SYSTEM", now)
        reply = await _ask(conn, p, supply, now)
        if reply["outcome"] == "REJECTED":
            await repo.close_proposal(conn, p, reply["error"], await repo.clock(conn), (reply["data"] or {}).get("detail"))
            return _closed(p)
        return reply


async def _ask(conn: AsyncConnection, p: dict, supply: dict, now: datetime) -> dict:
    """조건을 다시 확인한 제안의 다음 차례를 연다. 거절은 제안을 닫을 사유(NO_DRIVER, RECHECK_FAILED)이고 닫는 일은 부르는 쪽이 한다."""
    pid, version, attempt_no = p["proposal_id"], p["version"], len(p["attempts"]) + 1
    if attempt_no > rules.MAX_ATTEMPTS:
        return rejected("NO_DRIVER")
    if supply["route_cost_version"] is None:
        return result("DEFERRED", error="ROUTE_COST_UNKNOWN")
    drivers = await repo.load_drivers(conn)
    driver, error = _pick_driver(p, await repo.load_needs(conn, now, pid), drivers, supply, now)
    if error == "NO_DRIVER":
        cars = await _load_cars_after_cleanup(conn, now, pid)
        is_final = not cars or _pick_driver(p, *cars, supply, now)[1] == "NO_DRIVER"
        return rejected("NO_DRIVER") if is_final else result("DEFERRED", error="CLEANUP_PENDING")
    if error:
        return result("DEFERRED", error=error)
    try:
        async with conn.transaction():
            attempt = await _save_attempt(conn, p, attempt_no, driver, supply)
    except Late as e:  # 고른 뒤 저장하는 사이 이 차를 쓸 수 없게 됐다. 다음 주기에 새 자료로 다시 고른다
        return result("DEFERRED", error=str(e))
    if not attempt:
        now = await repo.clock(conn)
        if now < p["expires_at"] and now <= repo.leave_by_of(p):
            raise repo.DispatchLost(pid)
        return rejected("RECHECK_FAILED", {"detail": "HOLD_EXPIRED" if now >= p["expires_at"] else "PICKUP_UNREACHABLE"})
    now = attempt["requested_at"]
    p["attempts"].append(attempt)
    await repo.note(conn, p, "DRIVER_REQUESTED", "SYSTEM", now)
    for call_id in p["offers"]:
        await repo.emit(conn, "dispatch.searching", "CALL", call_id,
                        {"proposal_id": pid, "version": version, "attempt_no": attempt_no, "call_status": "PROVISIONAL"}, pid, version, attempt_no)
    await repo.emit(conn, "dispatch.requested", "SHIFT", attempt["shift_id"], request_view(p, attempt), pid, version, attempt_no)
    return result("APPLIED", asked(p, attempt))


async def _save_attempt(conn: AsyncConnection, p: dict, attempt_no: int, driver: dict, supply: dict) -> dict | None:
    """요청 시각과 응답 마감을 저장하는 순간의 시각 하나로 정한다. 그때 이미 늦었으면 아무것도 넣지 않는다."""
    attempt = await repo.row(
        conn, "with t as materialized (select clock_timestamp() as at)"
        " insert into driver_requests (proposal_id, attempt_no, shift_id, driver_id, vehicle_id, requested_at, expires_at)"
        " select %s, %s, %s, %s, %s, t.at, least(t.at + %s, %s) from proposals, t where proposal_id = %s and version = %s and status = 'DRIVER_PENDING'"
        " and t.at < %s and t.at <= %s returning *",
        p["proposal_id"], attempt_no, driver["shift_id"], driver["driver_id"], driver["vehicle_id"], rules.DRIVER_REPLY, p["expires_at"],
        p["proposal_id"], p["version"], p["expires_at"], repo.leave_by_of(p))
    if attempt:
        found, reasons = rules.rank_drivers(repo.need_of(p), [driver], supply, set(), attempt["requested_at"])
        if not found:
            raise Late(reasons[driver["shift_id"]])
    return attempt


def request_view(p: dict, attempt: dict) -> dict:
    """D06에 보이는 내용. 하차지와 경유지는 구역까지만 순서대로 준다."""
    people = {x["participant_id"]: x for c in p["calls"].values() for x in c["people"]}
    return {"proposal_id": p["proposal_id"], "version": p["version"], "attempt_no": attempt["attempt_no"], "respond_by": utc_z(attempt["expires_at"]),
            "pickup": repo.pickup_of(p["place"]), "pickup_at": utc_z(p["pickup_at"]), "entrance_name": p["entrance"],
            "passenger_count": p["snapshot"]["seat_count"], "dropoff_areas": [repo.area_of(people[s["alight"][0]]["dropoff_address"]) for s in p["route_plan"]["stops"]],
            "via_areas": [repo.area_of(c["via_address"]) for c in p["calls"].values() if c.get("via")],
            "estimated_income_krw": p["snapshot"]["quote"]["estimated_income_krw"]}


def _pick_driver(p: dict, needs: list[dict], drivers: list[dict], supply: dict, now: datetime) -> tuple[dict | None, str | None]:
    """needs는 차가 필요한 다른 조다."""
    ranked, reasons = rules.rank_drivers(repo.need_of(p), drivers, supply, {a["driver_id"] for a in p["attempts"]} | p["refused"], now)
    others, unknown = repo.find_edges(needs, drivers, supply, now)
    for driver in ranked:
        if rules.can_spare(others, unknown, driver["shift_id"]):  # 건너뛴 차는 차례로 세지 않는다
            return driver, None
    if "ETA_UNKNOWN" in reasons.values() or ranked and any(unknown.values()):
        return None, "ETA_UNKNOWN"
    return None, "DRIVER_RESERVED" if ranked else "NO_DRIVER"


# --- 4단계 기사 응답과 확정

async def reply_driver(conn: AsyncConnection, driver_id: str, proposal_id: str, body: dict, key: UUID, request_hash: str, supply: dict,
                       started: float | None = None, with_shift: bool = False) -> dict:
    """body = {version, attempt_no, decision(ACCEPTED|REJECTED), decline_reason}. 수락하면 같은 트랜잭션에서 확정까지 끝낸다.

    거절은 이 차례만 닫고 확보는 그대로 둔다. 다음 차례는 open_attempt가 연다.
    위치나 도착 시각이 잠금 뒤 값과 다르거나, 이 차례가 열린 뒤에 온 답인지 가릴 수 없으면 EvidenceStale이다. 아무것도 저장하지 않았으므로 다시 조회해 같은 키로 부른다.
    """
    body, supply = deepcopy(body), read_supply(supply)
    arrived = await _received_at(conn, started)
    decision = {"ACCEPTED": "ACCEPTED", "REJECTED": "DECLINED"}[body["decision"]]

    async def work():
        await repo.lock(conn)
        p, now = await repo.load_current(conn, proposal_id)
        attempt, done = await _check_reply(conn, p, driver_id, body["version"], body["attempt_no"], decision, now, *arrived)
        if done:
            return done
        try:
            reply = await (_accept(conn, p, attempt, now, supply) if decision == "ACCEPTED" else _decline(conn, p, attempt, now, body["decline_reason"]))
        except Late:
            if not (late := await _close_if_late(conn, p, attempt, await repo.clock(conn))):
                raise repo.DispatchLost(proposal_id) from None
            return late
        if with_shift and not reply["error"]:  # 처음 반영한 직후의 근무 상태를 영수증과 키 결과에 함께 남긴다
            shift = await repo.row(conn, "select duty_status, state_version from shifts where shift_id = %s", attempt["shift_id"])
            outcome = reply["data"]["proposal_status"] if decision == "ACCEPTED" else decision
            reply["data"] = {"trip_id": None, **reply["data"], "proposal_id": proposal_id, "decision": decision, "result": outcome, **shift}
        await conn.execute("update driver_requests set reply_receipt = %s where proposal_id = %s and attempt_no = %s",
                           (Jsonb({"data": reply["data"], "error": reply["error"]}), proposal_id, attempt["attempt_no"]))
        return reply
    return await once(conn, driver_id, key, request_hash, work)


async def _received_at(conn: AsyncConnection, started: float | None) -> tuple[datetime, datetime]:
    """잠금을 기다리기 전에 구한 수신 시각의 (가장 이른, 가장 늦은) 값. 조회만으로 트랜잭션이 열린 채 남지 않게 따로 끝낸다.

    started는 요청이 서버에 닿았을 때의 time.monotonic()이다. 그 뒤 인증·연결 대기·길찾기 조회에 쓴 시간을 빼서 도착한 시각을 DB 시계로 구한다.
    DB가 조회의 어느 순간에 시계를 읽었는지는 알 수 없어, 조회에 걸린 만큼 구간이 된다. 오래 걸렸으면 다시 재서 가장 좁은 것을 쓴다.
    """
    found = None
    for _ in range(3):
        async with conn.transaction():
            before = time.monotonic()
            now = await repo.clock(conn)
            after = time.monotonic()
        if started is None:
            return now, now
        if not found or after - before < found[0]:
            found = after - before, now - timedelta(seconds=after - started), now - timedelta(seconds=before - started)
        if found[0] <= CLOCK_SLACK:
            break
    return found[1:]


async def _check_reply(conn, p, driver_id, version, attempt_no, decision, now, earliest, arrived) -> tuple[dict | None, dict | None]:
    """잠근 제안에 이 기사가 이 차례의 답을 새로 남겨도 되는지. (답할 차례, None)이거나, 더 할 일이 없으면 (차례, 돌려줄 결과)다."""
    if not p:
        raise ApiError(404, "PROPOSAL_NOT_FOUND", "배정 제안을 찾을 수 없습니다.")
    attempt = next((a for a in p["attempts"] if a["attempt_no"] == attempt_no), None)
    if driver_id not in {a["driver_id"] for a in p["attempts"]} or (attempt and attempt["driver_id"] != driver_id):
        raise ApiError(403, "NOT_REQUESTED_DRIVER", "이 배정 요청을 받은 기사만 응답할 수 있습니다.")
    if version != p["version"]:
        return attempt, rejected("STALE_VERSION")
    if not attempt:
        return None, rejected("STALE_ATTEMPT")
    if attempt["decision"]:
        return attempt, _replay(attempt["reply_receipt"], attempt["decision"] == decision)
    if attempt["closed_at"]:
        return attempt, rejected("ATTEMPT_EXPIRED") if attempt["close_reason"] == "TIMEOUT" else _closed(p)
    if min(now, arrived) < attempt["requested_at"]:  # 요청을 저장하기 전에 도착했다. 이 차례의 답이 아니므로 아무것도 바꾸지 않는다
        return attempt, rejected("STALE_ATTEMPT")
    if earliest < attempt["requested_at"]:  # 차례가 열리기 전인지 후인지 가릴 수 없다. 결정도 키도 남기지 않고 다시 받는다
        raise EvidenceStale("RECEIVED_AT")
    if not repo.is_ours(p):  # 인계가 끝난 것으로 남지 않았다. 매칭이 다시 넘기면 같은 키로 이어 간다
        raise repo.DispatchLost(p["proposal_id"])
    if repo.is_torn(p):  # 거절도 받지 않는다. 이어 갈 다음 차례를 정할 수 없다
        await repo.close_proposal(conn, p, "RECHECK_FAILED", now, "HANDOFF_LOST")
        return attempt, _closed(p)
    await repo.shorten(conn, p, now)
    return attempt, await _close_if_late(conn, p, attempt, max(now, arrived))


async def _close_if_late(conn, p, attempt, now) -> dict | None:
    """전체 확보나 이 차례가 끝났으면 닫는다. 같은 시각이면 전체 확보 만료가 이긴다."""
    if now >= p["expires_at"]:
        await repo.close_proposal(conn, p, "RECHECK_FAILED", now, "HOLD_EXPIRED")
        return _closed(p)
    if now < attempt["expires_at"]:
        return None
    await repo.close_attempt(conn, p, attempt, "TIMEOUT", now)
    await repo.note(conn, p, "DRIVER_TIMEOUT", "SYSTEM", now)
    return rejected("ATTEMPT_EXPIRED")


async def _answer(conn, p, attempt, now, decision, reason=None) -> None:
    if await repo.change(conn, "update driver_requests set decision = %s, decline_reason = %s, replied_at = %s, closed_at = %s, close_reason = %s"
                               " where proposal_id = %s and attempt_no = %s and decision is null and closed_at is null and expires_at > clock_timestamp()"
                               " and exists (select 1 from proposals p where p.proposal_id = driver_requests.proposal_id and p.version = %s"
                               " and p.status = 'DRIVER_PENDING' and p.expires_at > clock_timestamp())",
                         decision, reason, now, now, decision, p["proposal_id"], attempt["attempt_no"], p["version"]) != 1:
        raise Late
    attempt |= {"decision": decision, "closed_at": now}
    await repo.note(conn, p, f"DRIVER_{decision}", "DRIVER", now, reason)


async def _decline(conn, p, attempt, now, reason) -> dict:
    await _answer(conn, p, attempt, now, "DECLINED", reason)
    await repo.tell_request_closed(conn, p, attempt, "DECLINED")
    return result("APPLIED", {"attempt_no": attempt["attempt_no"], "attempt_status": "DECLINED", "proposal_status": p["status"],
                              "retry_pending": attempt["attempt_no"] < rules.MAX_ATTEMPTS})


async def _accept(conn, p, attempt, now, supply) -> dict:
    await _answer(conn, p, attempt, now, "ACCEPTED")
    try:
        async with conn.transaction():
            return result("APPLIED", await finalize_locked(conn, p, attempt, supply))
    except RecheckFailed as e:  # 확정하며 쓴 것만 되돌렸다. 수락 이력은 남기고 확보를 푼다
        now = await repo.clock(conn)
        await repo.close_proposal(conn, p, "RECHECK_FAILED", now, e.detail)
        await repo.tell_request_closed(conn, p, attempt, "RECHECK_FAILED")
        return _closed(p)
