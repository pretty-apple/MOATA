"""예약 작업의 견적 요청, 발급 뒤 재검사, 제안·칸·회원 점유 저장 (#347). 기사 요청은 하지 않는다.

견적 기록(record_quote), 차 수 확인(_check_cars), 확보 저장(_save_hold)은 즉시 호출의 것을 그대로 쓴다.
hold_alone은 분 내림 대기 마감과 작업에 적힌 보행 값을 읽어 예약에는 쓸 수 없으므로 검사만 여기서 한다.
area·walks·legs·cost_version은 reservation_inputs와 같은 명시적 공급이고 make_quote(basis)는 E의 견적이다.
supply는 hold_alone의 것과 같은 차 도착 공급이다. is_current(비용 버전, 유효기한)는 주면 저장 직전 잠금 안에서 부른다.
"""
from collections.abc import Awaitable, Callable
from copy import deepcopy
from datetime import datetime, timedelta
from uuid import uuid4

from psycopg import AsyncConnection
from psycopg.errors import ExclusionViolation, UniqueViolation
from psycopg.types.json import Jsonb

from core.http import utc_z
from dispatch import quoting, reservation_inputs, rules, service
from dispatch import repository as repo
from dispatch.reservation_hold import Facts, decide, stamp

async def hold(conn: AsyncConnection, job_id: str, area: dict, walks, legs, cost_version,
               make_quote: Callable[[dict], Awaitable[dict]], supply: dict, is_current: Callable | None = None) -> dict:
    """APPLIED면 새 확보, REPLAY면 먼저 만든 확보다. conn은 트랜잭션 밖이어야 한다."""
    supply = deepcopy(supply)
    if done := await _replayed(conn, job_id):
        return done
    found, built = await _choose(conn, job_id, area, walks, legs, cost_version)
    if not built:  # 먼저 본 뒤에 다른 실행이 확보했을 수 있다
        return await _replayed(conn, job_id) or found
    # 저장하지 못할 것이 분명하면 묻지 않는다. 주기마다 견적 행만 쌓인다
    if supply["route_cost_version"] != found["route_cost_version"]:
        return service.rejected("STALE_COST")
    asked = await ask(conn, job_id, built[0], found["route_cost_version"])
    if asked["outcome"] != "APPLIED":
        return await _replayed(conn, job_id) or asked
    quote = asked["data"]["quote"]
    if quote is None:
        quote = await make_quote(asked["data"]["basis"])
        recorded = await service.record_quote(conn, asked["data"]["quote_request_id"], quote)
        if recorded["outcome"] not in ("APPLIED", "REPLAY"):  # 같은 요청에 다른 실행의 견적이 먼저 묶였으면 그 견적으로 잇는다
            again = await ask(conn, job_id, built[0], found["route_cost_version"])
            if again["outcome"] != "APPLIED" or (quote := again["data"]["quote"]) is None:
                return await _replayed(conn, job_id) or recorded
    again, rebuilt = await _choose(conn, job_id, area, walks, legs, cost_version)  # 견적을 받는 동안 바뀐 것을 다시 본다
    if not rebuilt:
        return await _replayed(conn, job_id) or again
    if (service._choice(*rebuilt), again["route_cost_version"]) != (service._choice(*built), found["route_cost_version"]):
        return service.rejected("REQUOTE")
    return await secure(conn, job_id, *rebuilt, again, quote, supply, is_current)


async def ask(conn: AsyncConnection, job_id: str, candidate: dict, route_cost_version: str) -> dict:
    """E에 묻기 직전에 물은 조건을 남긴다. 같은 조건으로 이미 물었으면 그 요청을, 확보 시간만큼 남은 견적이 있으면 그 견적까지 다시 준다."""
    async with conn.transaction():
        await repo.lock(conn)
        state = await _load(conn, job_id)
        if not state:
            return service.rejected("NOT_RESERVATION_JOB")
        job, fixed, call, calls, now = state
        done = decide(fixed, call, _facts(now + timedelta(seconds=1)), candidate, None, now=now)
        if done.action != "ASK_QUOTE":
            return service.rejected(done.reason or done.action)
        if error := service._find_job_change(job, calls):
            return service.rejected(error)
        basis = _basis(job, candidate, calls, route_cost_version)
        last = await repo.row(conn, "select quote_request_id, quote_body from dispatch_quotes where job_id = %s and candidate_id = %s"
                                    " and basis = %s order by requested_at desc limit 1",
                              job_id, candidate["candidate_id"], Jsonb(basis | {"members": _members(calls)}))
        if last and (not last["quote_body"] or datetime.fromisoformat(last["quote_body"]["valid_until"]) - now >= rules.HOLD):  # 짧게 남은 견적은 확보 시간을 깎는다
            return service.result("APPLIED", {"quote_request_id": last["quote_request_id"], "basis": basis, "quote": last["quote_body"]})
        request_id = f"qr_{uuid4().hex}"
        await conn.execute("insert into dispatch_quotes (quote_request_id, job_id, candidate_id, basis, requested_at) values (%s, %s, %s, %s, %s)",
                           (request_id, job_id, candidate["candidate_id"], Jsonb(basis | {"members": _members(calls)}), now))
        return service.result("APPLIED", {"quote_request_id": request_id, "basis": basis, "quote": None})


async def secure(conn: AsyncConnection, job_id: str, candidate: dict, bay_id: str, found: dict, quote: dict, supply: dict,
                 is_current: Callable | None = None) -> dict:
    """잠금 안에서 다시 검사해 저장한다. found는 reservation_inputs.collect의 READY 결과다."""
    async with conn.transaction():
        await repo.lock(conn)
        if done := await _saved(conn, job_id):
            return done
        state = await _load(conn, job_id)
        if not state:
            return service.rejected("NOT_RESERVATION_JOB")
        job, fixed, call, calls, now = state
        cost_until = datetime.fromisoformat(found["valid_until"])
        done = decide(fixed, call, _facts(cost_until), candidate, quote, now=now)
        if done.action != "SECURE":
            return service.rejected(done.reason or done.action)
        if error := service._find_job_change(job, calls):
            return service.rejected(error)
        if supply["route_cost_version"] != found["route_cost_version"]:
            return service.rejected("STALE_COST")
        linked = await repo.row(conn, "select quote_request_id, basis from dispatch_quotes where job_id = %s and candidate_id = %s"
                                      " and quote_id = %s and quote_body = %s",
                                job_id, candidate["candidate_id"], quote["quote_id"], Jsonb(quote))
        if not linked or linked["basis"] != _basis(job, candidate, calls, found["route_cost_version"]) | {"members": _members(calls)}:
            return service.rejected("REQUOTE")
        [(call_id, person)] = [(i, c["people"]) for i, c in calls.items()]
        if error := rules.check_group(calls, fixed.headcount):  # 버전이 그대로여도 인원·차종 조건을 잠금 안에서 다시 본다
            return service.rejected(error)
        if [p["status"] for p in person] != ["ACTIVE"]:
            return service.rejected("MEMBER_BUSY")
        if await repo.is_busy(conn, calls):
            return await service._member_busy(conn, calls)  # 만료 제안만 정리하면 풀리면 거절하지 않고 미룬다

        await repo.lock_drivers(conn, [], True)
        place = await repo.load_place(conn, candidate["zone_id"], bay_id)
        if not place or not place["policy"]:
            return service.rejected("POLICY_MISSING")
        pickup = next(p for p in found["pickups"] if p["pickup_point_id"] == candidate["pickup_point_id"])
        # 길을 물은 뒤 지점이 옮겨졌거나 정책이 바뀌었으면 옛 길과 보행 시간으로 확보하지 않는다
        now_at = {**place["policy"], "lat": place["lat"], "lng": place["lng"]}
        if any(pickup[k] != now_at[k] for k in ("pickup_point_id", "revision", "stop_seconds", "cutoff_lead_seconds", "lat", "lng")):
            return service.rejected("BASIS_CHANGED")
        walk = pickup["walk_seconds"]
        now = await repo.clock(conn)
        if error := rules.check_limits(calls, {call_id: walk}, candidate["route_plan"], now):
            return service.rejected(error)
        pickup_at = fixed.scheduled_at
        end_at = pickup_at + timedelta(seconds=place["policy"]["stop_seconds"])
        if await repo.find_block(conn, {**place, "bay": {"status": "OPEN"}}, pickup_at, end_at, now):  # 구역부터 보고 칸은 따로 본다
            return service.rejected("ZONE_BLOCKED")
        if not place["bay"] or place["bay"]["status"] != "OPEN":
            return service.rejected("BAY_TAKEN")
        if holders := await repo.find_bay_holders(conn, bay_id, pickup_at, end_at):
            return await service._blocked(conn, "BAY_TAKEN", holders)
        secure_by = pickup_at - timedelta(seconds=place["policy"]["cutoff_lead_seconds"])
        quote_until = datetime.fromisoformat(quote["valid_until"])
        until = rules.hold_until(now, secure_by, quote_until, pickup_at)
        if now >= min(until, cost_until):
            return service.rejected("HOLD_EXPIRED")
        need = {"proposal_id": "", "zone_id": place["zone_id"], "pickup_at": pickup_at, "seat_count": fixed.headcount, "is_pool": False,
                "taxi_type": fixed.taxi_type}
        if reply := await service._check_cars(conn, need, supply, now):
            return reply

        plan = {"candidate_id": candidate["candidate_id"], "route_plan_id": candidate["route_plan_id"],
                "version": candidate["route_plan_version"], **candidate["route_plan"]}
        # 확보가 끝나면 있어야 할 값이다. 저장한 뒤의 값을 읽어 기대값으로 삼지 않는다
        snapshot = {
            "shown": None, "quote": quote, "quote_request_id": linked["quote_request_id"], "route_plan": plan,
            "route_cost_version": found["route_cost_version"], "policy_revision": place["policy"]["revision"],
            "stop_seconds": place["policy"]["stop_seconds"], "location": place["location"], "pickup_point_id": candidate["pickup_point_id"],
            "bay_id": bay_id, "seat_count": fixed.headcount, "as_of": None,
            "calls": {i: {"version": c["version"], "party_id": c["party_id"], "party_route_version": c["route_version"],
                          "policy_id": c["policy_id"], "rep_id": c["rep_id"], "participants": [x["participant_id"] for x in c["people"]],
                          "members": repo.members_of(c), "walk_seconds": walk, "requested_at": c["requested_at"].isoformat(),
                          "wait_limit": c["limits"]["wait_limit"], "dropoffs": repo.dropoffs_of(c),
                          "dispatch_generation": c["dispatch_generation"] + 1, "taxi_type": fixed.taxi_type,
                          "scheduled_at": stamp(fixed.scheduled_at)}
                      for i, c in calls.items()}}
        p = {"proposal_id": None, "version": 1, "status": "DRIVER_PENDING", "pickup_at": pickup_at, "route_plan": plan,
             "zone_id": place["zone_id"], "held_at": now, "rep_by": None, "secure_by": secure_by, "quote_id": quote["quote_id"],
             "quote_until": quote_until, "snapshot": snapshot, "calls": calls, "place": place, "bay_id": bay_id, "job_id": job_id,
             "candidate_id": candidate["candidate_id"], "end_at": end_at, "leave_by": pickup_at - timedelta(seconds=walk),
             "apply_by": min(until, cost_until), "reservation": {"expires_at": until}}
        if is_current and not await is_current(found["route_cost_version"], cost_until):
            return service.rejected("STALE_COST")
        try:
            async with conn.transaction():
                await service._save_hold(conn, p, quote, now)
        except service.Late as e:
            return service.rejected(str(e))
        except (UniqueViolation, ExclusionViolation) as e:
            if e.diag.constraint_name not in service.CONFLICTS:
                raise
            return service.rejected(service.CONFLICTS[e.diag.constraint_name])
        return service.result("APPLIED", service.held(p))


async def _replayed(conn: AsyncConnection, job_id: str) -> dict | None:
    async with conn.transaction():
        await repo.lock(conn)
        return await _saved(conn, job_id)


async def _saved(conn: AsyncConnection, job_id: str) -> dict | None:
    """이 작업이 이미 만든 확보. 후보가 달라도 한 작업에서 두 번 확보하지 않는다."""
    saved = await repo.row(conn, "select proposal_id from dispatch_context where job_id = %s order by held_at desc limit 1", job_id)
    if not saved:
        return None
    p = await repo.load_proposal(conn, saved["proposal_id"])
    now = await repo.clock(conn)
    if p["status"] == "CLOSED":
        return service.rejected("PROPOSAL_CLOSED")
    is_live = service.is_live(p["status"], p["expires_at"], now) and (p["status"] == "CONFIRMED" or now < p["pickup_at"])
    return service.result("REPLAY", service.held(p)) if is_live else service.rejected("HOLD_LOST")


async def _choose(conn, job_id, area, walks, legs, cost_version) -> tuple[dict, tuple | None]:
    """(READY 입력, (후보, 칸)) 또는 (거절 결과, None)."""
    found = await reservation_inputs.collect(conn, job_id, area, walks, legs, cost_version)
    if found["outcome"] != "READY":
        is_waiting = found["outcome"] in ("HOLD", "EMPTY")
        return (service.result("DEFERRED", error=found["reason"]) if is_waiting else service.rejected(found["reason"])), None
    async with conn.transaction():
        now = await repo.clock(conn)
    built = reservation_inputs.choose(found, now)
    return (found, built) if built else (service.result("DEFERRED", error="NO_PICKUP_AT_SCHEDULED_TIME"), None)


async def _load(conn: AsyncConnection, job_id: str):
    """lock을 얻고 부른다. (작업, Fixed, Call, 호출, DB 시각) 또는 None."""
    loaded = await repo.load_reservation(conn, job_id)
    if not loaded:
        return None
    fixed, call = loaded
    job = await repo.row(conn, "select * from dispatch_jobs where job_id = %s for update", job_id)
    return job, fixed, call, await repo.load_calls(conn, [fixed.call_id]), await repo.clock(conn)


def _facts(cost_until: datetime) -> Facts:
    """좌석·비용 기한만 판정에 넣는다. 구역·칸은 저장하는 자리에서 DB로 본다."""
    return Facts(quoting.SEATS, True, cost_until, True, True)


def _members(calls: dict) -> dict:
    return {i: repo.members_of(c) for i, c in calls.items()}


def _basis(job: dict, candidate: dict, calls: dict, route_cost_version: str) -> dict:
    """견적을 물은 조건. E에 보내는 값이라 회원 ID는 넣지 않는다."""
    return {"job_id": job["job_id"], "route_cost_version": route_cost_version,
            "taxi_type": job["request_body"]["party_snapshots"][0]["taxi_type"], "scheduled_at": utc_z(datetime.fromisoformat(
                job["request_body"]["reservation"]["scheduled_at"])),
            "candidate": candidate, "parties": rules.fare_parties(calls)}
