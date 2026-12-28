"""배차 명령: 매칭 작업 등록 → 견적 → 임시 확보와 해제.

명령마다 트랜잭션 하나를 쓰고 결과를 {outcome, data, error}로 돌려준다. hold, is_held, release는 매칭의 트랜잭션 안에서 돈다.

부르는 쪽이 넘긴 자료는 첫 await 전에 한 번 복사해 그것만 쓴다. 기다리는 동안 원본이 바뀌어도 검사한 것과 저장하는 것이 같다.
"""
import json
import time
from copy import deepcopy
from datetime import datetime, timedelta
from uuid import uuid4

from psycopg import AsyncConnection
from psycopg.errors import ExclusionViolation, UniqueViolation
from psycopg.types.json import Jsonb

from core.http import utc_z
from dispatch import expiry, rules
from dispatch import repository as repo
from dispatch.basis import JobBasis, canonical
from dispatch.selection import DROP_RESULT, PREPARE_PROPOSAL, evaluate_selection
from matching.engine import Candidate

CONFLICTS = {"dispatch_member_holds_pkey": "MEMBER_BUSY", "reservations_no_overlap": "RESELECT_RESOURCE"}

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
        await conn.execute("insert into dispatch_jobs (job_id, request_body, basis) values (%s, %s, %s)", (job_id, Jsonb(request), Jsonb(repo.basis_of(calls))))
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
    return {"job_id": job["job_id"], "route_cost_version": job["request_body"]["route_cost_version"], "taxi_type": rules.TAXI_TYPE,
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
    shown은 두 대표에게 보일 경로(매칭의 Candidate를 JSON으로 바꾼 것)다. 그대로 남겨 두고 응답을 받을 때마다 제안에 적힌 것과 대조한다. 제안의 마감과 알림은 부르는 쪽이 쓴다. 같은 작업과 후보로 이미 확보했으면 REPLAY로 먼저 만든 제안을 준다.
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
    edges, is_unknown = repo.find_edges([need, *needs], drivers, supply, now)
    if rules.can_cover(edges):
        return None
    if is_unknown:
        return result("DEFERRED", error="ETA_UNKNOWN")
    if due := await expiry.find_due(conn):
        freed = [{**d, "asked_by": None} if d["asked_by"] in due else d for d in drivers]
        edges, is_unknown = repo.find_edges([need, *(n for n in needs if n["proposal_id"] not in due)], freed, supply, now)
        if is_unknown or rules.can_cover(edges):
            return result("DEFERRED", error="CLEANUP_PENDING")
    return rejected("RESELECT_RESOURCE")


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


async def _try_hold(conn, job_id, candidate_id, pick, quote, supply, is_last, proposal_id=None, shown=None) -> dict | None:
    async with conn.transaction():
        await repo.lock(conn)
        job = await repo.row(conn, "select * from dispatch_jobs where job_id = %s for update", job_id)
        if not job:
            return rejected("JOB_NOT_FOUND")
        saved = await repo.row(conn, "select proposal_id from dispatch_context where job_id = %s and candidate_id = %s", job_id, candidate_id)
        if saved:
            return result("REPLAY", held(await repo.load_proposal(conn, saved["proposal_id"])))
        picked = pick(job)
        if not picked:
            return rejected("NOT_SELECTED")
        candidate, bay_id = picked
        calls = await repo.load_calls(conn, [c["call_id"] for c in candidate["calls"]])
        offered = await repo.load_offers(conn, proposal_id) if proposal_id else None
        await repo.lock_drivers(conn)  # 특정 차를 잡지는 않지만, 바뀌는 중인 기사를 있는 것으로 세지 않는다
        place, now = await repo.load_place(conn, candidate["zone_id"], bay_id), await repo.clock(conn)
        error = await _check_calls(conn, job, candidate, calls, now)
        if error and error != "MEMBER_BUSY":
            return rejected(error)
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
        need = {"proposal_id": proposal_id or "", "zone_id": place["zone_id"], "pickup_at": pickup_at, "seat_count": seats, "is_pool": is_pool}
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
             "reservation": {"expires_at": until}}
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
        limits = call["limits"]
        if not limits or not limits["wait_limit"] or call["wait_limit_at"] != call["requested_at"] + timedelta(minutes=limits["wait_limit"]):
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
        " and %s >= clock_timestamp()", pid, list(p["calls"]), p["job_id"], until, p["leave_by"])
    if changed != len(p["calls"]):
        now = await repo.clock(conn)
        if now >= until:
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


async def release(conn: AsyncConnection, proposal_id: str, reason: str) -> dict[str, str]:
    """매칭이 닫는 동승 제안의 칸·사람·호출을 푼다. 부르는 쪽의 트랜잭션 안에서 돈다. {풀려난 호출: 다음 상태}이고, 이미 풀렸으면 비어 있다."""
    await repo.lock(conn)
    p, now = await repo.load_proposal(conn, proposal_id), await repo.clock(conn)
    return await repo.release(conn, p, reason, now) if p else {}


async def is_held(conn: AsyncConnection, proposal_id: str) -> bool:
    """확보한 회원·칸·조건이 지금도 그대로이고 기한 안인지. 매칭이 닫을 제안이라 앞당겨진 한도에 맞춰 마감도 줄인다. 다른 것은 풀지 않는다."""
    await repo.lock(conn)
    p, now = await repo.load_proposal(conn, proposal_id), await repo.clock(conn)
    if not p or p["status"] not in repo.ACTIVE:
        return False
    await repo.shorten(conn, p, now)
    if now >= p["expires_at"] or p["status"] == "DRIVER_PENDING" and not repo.has_consent(p):
        return False
    return await repo.find_change(conn, p, now) is None
