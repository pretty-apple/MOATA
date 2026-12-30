from datetime import datetime, timedelta

from psycopg import AsyncConnection, Rollback

from core.http import utc_z
from dispatch import repository as repo
from dispatch import search, service, solo_inputs
from dispatch.basis import JobBasis, canonical


async def prepare(conn: AsyncConnection, job_id: str, call_ids: list[str], places: dict, costs: dict, seconds: int) -> tuple[search.MatchRequest, dict]:
    expected = await search.expected_versions(conn, call_ids)
    if not call_ids or len(set(call_ids)) != len(call_ids) or set(expected) != set(call_ids):
        raise ValueError("CALL_NOT_FOUND")
    return await search.new_request(conn, job_id, call_ids, places, costs, seconds), expected


async def register_open(conn: AsyncConnection, request: dict, expected: dict, waiting_groups, *, basis: JobBasis | None = None) -> dict:
    """waiting_groups(conn) -> {"open": [호출], "kept": [[호출, 호출]]}는 #106 search.waiting_groups다."""
    async with conn.transaction() as tx:
        await repo.lock(conn)
        if await repo.row(conn, "select 1 from dispatch_jobs where job_id = %s", request.get("job_id")):
            return await service.register_job(conn, request, expected, basis=basis)
        if error := await _recheck(conn, request, waiting_groups):
            return service.rejected(error)
        done = await service.register_job(conn, request, expected, basis=basis)
        if done["outcome"] != "APPLIED" or not await _is_expired(conn, request):
            return done
        raise Rollback(tx)
    return service.rejected("JOB_EXPIRED")


async def _is_expired(conn: AsyncConnection, request: dict) -> bool:
    return datetime.fromisoformat(request["deadline"]) <= await repo.clock(conn)


async def _recheck(conn: AsyncConnection, request: dict, waiting_groups) -> str | None:
    call_ids, now = {c["call_id"] for c in request["calls"]}, await repo.clock(conn)
    if not call_ids:
        return "CALL_CHANGED"
    if await _is_expired(conn, request):
        return "JOB_EXPIRED"
    groups = await waiting_groups(conn)
    if not call_ids <= set(groups["open"]) or any(call_ids & set(pair) for pair in groups["kept"]):
        return "GROUP_CHANGED"
    if await repo.row(conn, "select 1 from calls c join dispatch_jobs j on j.job_id = c.dispatch_job_id"
                            " where c.call_id = any(%s) and (j.request_body->>'deadline')::timestamptz > %s", list(call_ids), now):
        return "CALL_OWNED"
    return None


async def prepare_solo(conn: AsyncConnection, job_id: str, call_id: str, *, area: dict | None, walks, legs, cost_version, seconds: int,
                       demo: bool = False) -> dict:
    """즉시 단독·일행 전용 호출의 등록 요청을 만든다. conn은 트랜잭션 밖이어야 한다. 저장하지 않는다.

    READY면 {outcome, found, request, expected}, 아니면 수집 결과를 그대로 준다. found는 후보를 고를 때 쓴다.
    """
    if type(seconds) is not int or seconds <= 0:
        raise ValueError("seconds")
    # 수집한 값이 어느 원본에서 나왔는지는 수집 전에 읽은 값과 대조해야만 보일 수 있다
    async with conn.transaction():
        calls = await repo.load_calls(conn, [call_id])
        read = await _read_conditions(conn, call_id)
    origins, destinations = [], []

    async def seen_walks(origin, places):
        origins.append((origin["lat"], origin["lng"]))
        return await walks(origin, places) if walks else []

    async def seen_legs(queries, depart_at):
        destinations.extend((q["destination"]["lat"], q["destination"]["lng"]) for q in queries)
        return await legs(queries, depart_at)

    found = await solo_inputs.collect(conn, call_id, area=area, walks=seen_walks, legs=legs and seen_legs, cost_version=cost_version, demo=demo)
    if found["outcome"] != "READY":
        return found
    call = calls.get(call_id)
    if not call or not _is_from(found, call, read, origins, destinations):
        return {"outcome": "CHANGED", "reason": "BASIS_CHANGED", "call_id": call_id}
    request = _solo_request(job_id, found, call, seconds)
    request.basis, request.conditions = JobBasis.of(request, calls), _fixed(read)
    return {"outcome": "READY", "found": found, "request": request, "expected": {call_id: tuple(found["expected"])}}


async def _read_conditions(conn: AsyncConnection, call_id: str) -> dict | None:
    """register_job이 대조하지 않는 신청 조건과 좌표. 좌표가 있으므로 밖으로 내보내지 않는다."""
    call = await repo.row(
        conn, "select c.party_id, c.route_plan_id, c.policy_id, c.requested_at, c.wait_limit_at, c.via::text as via, st_y(c.via::geometry) as via_lat,"
        " st_x(c.via::geometry) as via_lng, st_y(c.origin::geometry) as lat,"
        " st_x(c.origin::geometry) as lng, k.headcount, k.taxi_type, k.ready_at, k.zone_id, k.wait_limit, k.walk_limit, k.detour_limit"
        " from calls c left join call_conditions k using (call_id) where c.call_id = %s", call_id)
    if not call:
        return None
    dropoffs = await repo.rows(
        conn, "select st_y(dropoff::geometry) as lat, st_x(dropoff::geometry) as lng from party_members"
        " where party_id = %s and invite_status = 'ACCEPTED' order by participant_id", call["party_id"])
    return {**call, "dropoffs": [(d["lat"], d["lng"]) for d in dropoffs]}


def _fixed(read: dict) -> str:
    """하차 위치는 register_job이 따로 대조해 뺀다."""
    return canonical({k: str(v) for k, v in read.items() if k != "dropoffs"})


def _is_from(found: dict, call: dict, read: dict, origins: list, destinations: list) -> bool:
    """수집 결과와 공급자에게 실제로 물은 좌표가 수집 전 원본과 같은지."""
    at = {k: read[k] and utc_z(read[k]) for k in ("requested_at", "ready_at", "wait_limit_at")}
    return ([call["version"], call["route_version"], call["dispatch_generation"]] == found["expected"]
            and (call["party_id"], call["rep_id"]) == (found["party_id"], found["rep_id"])
            and (read["headcount"], read["taxi_type"], read["zone_id"]) == (found["headcount"], found["taxi_type"], found["preferred_zone_id"])
            and at == {k: found[k] for k in at}
            and set(origins) == {(read["lat"], read["lng"])}
            and set(destinations) == {*read["dropoffs"], *([(read["via_lat"], read["via_lng"])] if read["via"] else [])})


def _solo_request(job_id: str, found: dict, call: dict, seconds: int) -> search.MatchRequest:
    """동승 조건은 싣지 않는다. 작업 마감은 접수한 대기 한도와 비용 유효기한을 넘지 않는다."""
    limits, rep = call["limits"], call["rep_id"]
    deadline = min(datetime.fromisoformat(found["now"]) + timedelta(seconds=seconds), call["wait_limit_at"],
                   datetime.fromisoformat(found["valid_until"]))
    return search.MatchRequest({
        "contract_version": "0.1", "job_id": job_id, "as_of": found["now"], "deadline": utc_z(deadline),
        "route_cost_version": found["route_cost_version"], "route_costs": found["route_costs"], "max_candidates_per_bucket": 3,
        "excluded_combinations": [],
        "calls": [{"call_id": call["call_id"], "version": call["version"], "party_id": call["party_id"], "requested_at": found["requested_at"],
                   "wait_limit_at": found["wait_limit_at"], "policy_id": call["policy_id"], "party_route_version": call["route_version"],
                   "pickup_candidates": [{k: p[k] for k in ("pickup_point_id", "zone_id", "walk_seconds")} for p in found["pickups"]]}],
        "party_snapshots": [{"party_id": call["party_id"], "rep_id": rep, "route_version": call["route_version"], "mode": call["mode"],
                             "taxi_type": limits["taxi_type"], "headcount": limits["headcount"], "ready_at": found["ready_at"],
                             "wait_limit_seconds": limits["wait_limit"] * 60,
                             "participants": [{"participant_id": x["participant_id"], "invite_seq": x["invite_seq"],
                                               "dropoff_id": found["dropoff_ids"][x["participant_id"]]} for x in call["people"]]}]})


async def register_solo(conn: AsyncConnection, request: dict, expected: dict, cost_version) -> dict:
    """prepare_solo의 요청을 작업 한 건으로 남긴다. cost_version() -> 지금 믿을 수 있는 비용 버전. conn은 트랜잭션 밖이어야 한다.

    비용 버전은 잠금 밖에서 묻고, 잠금을 바로 얻은 때에만 그 답을 쓴다. 기다려야 했으면 차례가 지난 뒤 다시 묻는다.
    """
    expired = False
    for _ in range(3):
        try:
            current = await cost_version()
        except Exception:
            current = None  # 이미 저장한 작업의 재생에는 필요 없다
        async with conn.transaction() as tx:
            if await repo.try_lock(conn):
                if await repo.row(conn, "select 1 from dispatch_jobs where job_id = %s", request.get("job_id")):
                    return await service.register_job(conn, request, expected)
                if error := await _recheck_solo(conn, request, current):
                    return service.rejected(error)
                done = await service.register_job(conn, request, expected)
                if done["outcome"] != "APPLIED" or not await _is_expired(conn, request):
                    return done
                expired = True
                raise Rollback(tx)
        if expired:
            return service.rejected("JOB_EXPIRED")
        async with conn.transaction():
            await repo.lock(conn)
    return service.rejected("DISPATCH_BUSY")


async def _recheck_solo(conn: AsyncConnection, request: dict, cost_version: str | None) -> str | None:
    """register_job이 보지 않는 것만 본다."""
    if len(request["calls"]) != 1 or [p["mode"] for p in request["party_snapshots"]] not in (["SOLO"], ["PARTY_ONLY"]):
        return "NOT_ALONE"
    if await _is_expired(conn, request):
        return "JOB_EXPIRED"
    if cost_version != request["route_cost_version"]:
        return "COST_VERSION_MISMATCH"
    fixed = getattr(request, "conditions", None)
    if fixed is None:
        return "JOB_BASIS_REQUIRED"
    read = await _read_conditions(conn, request["calls"][0]["call_id"])
    if not read or _fixed(read) != fixed:
        return "CONDITION_CHANGED"
    owned = await repo.row(
        conn, "select c.scheduled_at, c.dispatch_job_id is not null or c.active_proposal_id is not null or exists ("
        "select 1 from offer_parties o join proposals p using (proposal_id) where o.call_id = c.call_id and p.status = any(%s)) as taken"
        " from calls c where c.call_id = %s", [*repo.ACTIVE, "HELD"], request["calls"][0]["call_id"])
    if owned and owned["scheduled_at"]:
        return "RESERVATION_CALL"
    return "CALL_OWNED" if owned and owned["taken"] else None
