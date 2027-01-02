"""찾을 호출을 고르고 A에 보낼 새 매칭 요청을 만든다.

접수 시각과 대기 한도는 처음 값 그대로 보낸다. 도보·승차 가능 시간·이동 비용은 A와 C가 준 값을 받아 끼운다.
"""
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import repository as repo
from dispatch.basis import JobBasis

GROUPS = {"FEMALE": "G1", "MALE": "G2"}  # A에는 성별 대신 같은 편끼리 묶는 이름만 보낸다


# 상한 유지 재탐색은 상대가 취소한 지 5분까지만 찾는다. 시각을 따로 저장하지 않고 끝난 운행에서 계산한다
REMATCH_LAST = """(select t.trip_id, t.cancel_reason from trip_parties y join trips t using (trip_id) where y.call_id = c.call_id
    order by t.assigned_at desc, t.trip_no desc limit 1) last where last.cancel_reason = 'PARTY_REMATCH'"""
PARTNER_LEFT = """(select max(o.left_at) from trip_parties o join calls x using (call_id)
    where o.trip_id = last.trip_id and o.call_id <> c.call_id and x.status = 'CANCELED')"""
REMATCH_OVER = f"select 1 from {REMATCH_LAST} and {PARTNER_LEFT} <= clock_timestamp() - interval '5 minutes'"


async def is_rematch_over(conn: AsyncConnection, call_ids: list[str]) -> bool:
    """이 중에 상한 유지 재탐색 기한이 지난 호출이 있는가. 확보를 기다리는 사이 지날 수 있어 저장한 뒤에 다시 본다."""
    return bool(await repo.row(conn, f"select 1 from calls c where c.call_id = any(%s) and exists ({REMATCH_OVER}) limit 1", call_ids))


async def rematch_until(conn: AsyncConnection, call_ids: list[str]) -> datetime | None:
    """재탐색 중인 호출의 절대 기한. 상대 취소 +5분과 최초 대기 마감 중 이른 때이고 재탐색이 아니면 None이다.

    새 운행의 일행을 저장하면 원 운행이 가려지므로 확정할 때는 저장하기 전에 읽어 둔다.
    """
    found = await repo.row(conn, "select min(least(c.wait_limit_at, r.until)) as until from calls c, lateral"
                                 f" (select {PARTNER_LEFT} + interval '5 minutes' as until from {REMATCH_LAST}) r"
                                 " where c.call_id = any(%s)", call_ids)
    return found["until"]


async def waiting_groups(conn: AsyncConnection, job_id: str | None = None) -> dict:
    """open은 자유롭게 조합할 호출, kept는 기사가 취소해 조를 그대로 유지할 호출들이다. 답이 오는 중이거나 한도가 비어 있는 호출은 뺀다.

    조를 먼저 찾고 조 단위로 가린다. 한쪽만 지금 쓸 수 없으면 둘 다 빼고, 한쪽이 끝났거나 대기 한도가 지났으면 남은 호출은 open이다.
    다시 기다리는 동안 대기 한도를 바꾸거나 인원·도보·우회 조건을 원 배차 때보다 좁혔으면 조를 풀어 둘 다 open으로 본다.
    원 마감과 하차 순서를 지키는 조로는 다시 배차하지 못할 수 있어, 묶어 두면 한도까지 배차되지 않는다.
    job_id를 주면 그 작업이 맡은 호출은 답이 오는 중이어도 넣는다. 고른 후보를 제안하기 직전에 아직 조합해도 되는지 볼 때 쓴다.
    작업의 as_of는 초까지만 적으므로 준비 시각도 초로 버린 지금과 비교한다. 그래야 확보에서 NOT_READY로 되돌아오지 않는다.
    """
    async with conn.transaction():
        found = await repo.rows(
            conn, "select c.call_id, t.trip_id, coalesce(date_trunc('second', c.wait_limit_at) <> f.wait_limit_at, false)"
            "   or coalesce(k.max_size < f.max_size, false) or coalesce(k.walk_limit * 60 < f.walk_limit, false)"
            "   or coalesce(k.detour_limit * 60 < f.detour_limit, false) as is_narrowed,"
            " coalesce(c.status = 'REQUESTED' and c.wait_limit_at is not null"
            "   and k.ready_at <= date_trunc('second', clock_timestamp())"
            "   and num_nulls(k.gender_rule, k.max_size, k.walk_limit, k.wait_limit, k.detour_limit) = 0"
            "   and (j.job_id is null or j.job_id = %s::text or (j.request_body->>'deadline')::timestamptz <= clock_timestamp()), false) as is_usable"
            " from calls c left join call_conditions k using (call_id) left join dispatch_jobs j on j.job_id = c.dispatch_job_id"
            " left join lateral (select trip_id, cancel_reason, final_proposal_id from trip_parties join trips using (trip_id) where call_id = c.call_id"
            "   order by assigned_at desc, trip_no desc limit 1) t on t.cancel_reason = 'DRIVER_CANCELED'"
            # 원 조건은 그 운행을 만든 작업 요청에 남아 있다. 마감은 초 단위다
            " left join lateral (select (x.value->>'wait_limit_at')::timestamptz as wait_limit_at, (s.value->>'max_size')::int as max_size,"
            "   (s.value->>'walk_limit_seconds')::int as walk_limit, (s.value->>'detour_limit_seconds')::int as detour_limit"
            "   from dispatch_context d join dispatch_jobs o on o.job_id = d.job_id"
            "   cross join lateral jsonb_array_elements(o.request_body->'calls') x"
            "   left join lateral jsonb_array_elements(o.request_body->'party_snapshots') s on s.value->>'party_id' = x.value->>'party_id'"
            "   where d.proposal_id = t.final_proposal_id and x.value->>'call_id' = c.call_id limit 1) f on true"
            " where c.status in ('REQUESTED', 'PROVISIONAL') and c.mode = 'EXTERNAL_POOL' and (c.wait_limit_at is null or c.wait_limit_at > clock_timestamp())"
            f" and not exists ({REMATCH_OVER})"
            " order by c.requested_at, c.call_id", job_id)
        trips: dict[str, list[dict]] = {}
        for call in found:
            if call["trip_id"]:
                trips.setdefault(call["trip_id"], []).append(call)
        pairs = [sorted(c["call_id"] for c in pair) for pair in trips.values() if len(pair) == 2 and not any(c["is_narrowed"] for c in pair)]
        if pairs:  # 지난 제외 기록이 쌓여도 지금 대기하는 조의 것만 읽는다
            ids = [i for pair in pairs for i in pair]
            excluded = {(x["call_lo"], x["call_hi"]) for x in await repo.rows(
                conn, "select call_lo, call_hi from dispatch_exclusions where call_lo = any(%s) and call_hi = any(%s)", ids, ids)}
            pairs = [pair for pair in pairs if tuple(pair) not in excluded]
    taken, usable = {i for ids in pairs for i in ids}, [c["call_id"] for c in found if c["is_usable"]]
    return {"open": [i for i in usable if i not in taken], "kept": [ids for ids in pairs if set(ids) <= set(usable)]}


async def waiting_calls(conn: AsyncConnection) -> list[str]:
    """새로 조합할 호출."""
    return (await waiting_groups(conn))["open"]


class MatchRequest(dict):
    """A에 보낼 요청. 본문은 보통 dict이고 등록 근거는 basis에 따로 있다.

    그대로 register_job에 넘기면 된다. 복사하거나 JSON으로 바꾸면 basis가 따라가지 않으므로 register_job(..., basis=request.basis)로 함께 넘긴다.
    """
    basis: JobBasis


async def expected_versions(conn: AsyncConnection, call_ids: list[str]) -> dict[str, tuple[int, int, int]]:
    """요청을 만들 때 본 버전. register_job에 그대로 넘겨 그사이 바뀐 호출을 걸러 낸다."""
    async with conn.transaction():
        found = await repo.rows(conn, "select call_id, c.version, route_version, dispatch_generation from calls c join parties using (party_id)"
                                      " where call_id = any(%s)", call_ids)
    return {c["call_id"]: (c["version"], c["route_version"], c["dispatch_generation"]) for c in found}


async def new_request(conn: AsyncConnection, job_id: str, call_ids: list[str], places: dict[str, list[dict]], costs: dict, seconds: int,
                      until: datetime | None = None) -> MatchRequest:
    """places = {호출: pickup_candidates}, costs = {route_cost_version, route_costs, dropoff_ids: {참여자: 하차지 ID}}

    한도가 비어 있는 호출이 있으면 값을 지어내지 않고 ValueError로 알린다. waiting_calls가 고른 호출에는 없다.
    until을 주면 작업 마감이 그 시각과 두 호출의 대기 마감을 넘지 않는다. 등록 근거가 요청 본문을 굳히므로 그 전에 줄인다.
    """
    async with conn.transaction():
        calls, now = await repo.load_calls(conn, call_ids), await repo.clock(conn)
        pairs = await repo.rows(conn, "select call_lo, call_hi from dispatch_exclusions where call_lo = any(%s) and call_hi = any(%s) order by 1, 2",
                                call_ids, call_ids)
    missing = [i for i, c in calls.items() if not c["wait_limit_at"] or not c["limits"] or None in (
        c["limits"][k] for k in ("gender_rule", "max_size", "walk_limit", "wait_limit", "detour_limit"))]
    if missing:
        raise ValueError(f"MISSING_LIMIT: {', '.join(missing)}")
    deadline = now + timedelta(seconds=seconds)
    if until is not None:
        deadline = min(deadline, until, *(c["wait_limit_at"] for c in calls.values()))
    request = MatchRequest({
        "contract_version": "0.1", "job_id": job_id, "as_of": utc_z(now), "deadline": utc_z(deadline),
        "route_cost_version": costs["route_cost_version"], "route_costs": costs["route_costs"], "max_candidates_per_bucket": 3,
        "excluded_combinations": [[p["call_lo"], p["call_hi"]] for p in pairs],
        "calls": [{"call_id": c["call_id"], "version": c["version"], "party_id": c["party_id"], "requested_at": utc_z(c["requested_at"]),
                   "wait_limit_at": utc_z(c["wait_limit_at"]), "policy_id": c["policy_id"], "party_route_version": c["route_version"],
                   "pickup_candidates": places[c["call_id"]]} for c in calls.values()],
        "party_snapshots": [_party(c, costs["dropoff_ids"]) for c in calls.values()]})
    request.basis = JobBasis.of(request, calls)
    return request


def _party(call: dict, dropoff_ids: dict[str, str]) -> dict:
    limits = call["limits"]
    return {"party_id": call["party_id"], "rep_id": call["rep_id"], "route_version": call["route_version"], "mode": call["mode"],
            "taxi_type": limits["taxi_type"], "gender_rule": limits["gender_rule"].removesuffix("_GENDER"), "headcount": limits["headcount"],
            "max_size": limits["max_size"], "ready_at": utc_z(limits["ready_at"]), "walk_limit_seconds": limits["walk_limit"] * 60,
            "wait_limit_seconds": limits["wait_limit"] * 60, "detour_limit_seconds": limits["detour_limit"] * 60,
            "participants": [{"participant_id": x["participant_id"], "invite_seq": x["invite_seq"], "dropoff_id": dropoff_ids[x["participant_id"]],
                              "eligible": x["status"] == "ACTIVE" and x["phone_verified"] and x["gender"] in GROUPS,
                              "pool_consent": x["pool_consent_at"] is not None, "matching_group": GROUPS.get(x["gender"])} for x in call["people"]]}
