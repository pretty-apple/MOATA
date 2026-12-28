"""찾을 호출을 고르고 A에 보낼 새 매칭 요청을 만든다.

접수 시각과 대기 한도는 처음 값 그대로 보낸다. 도보·승차 가능 시간·이동 비용은 A와 C가 준 값을 받아 끼운다.
"""
from datetime import timedelta

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import repository as repo
from dispatch.basis import JobBasis

GROUPS = {"FEMALE": "G1", "MALE": "G2"}  # A에는 성별 대신 같은 편끼리 묶는 이름만 보낸다


async def waiting_calls(conn: AsyncConnection) -> list[str]:
    """새로 조합할 호출. 답이 오는 중이거나 한도가 비어 있는 호출은 뺀다.

    작업의 as_of는 초까지만 적으므로 준비 시각도 초로 버린 지금과 비교한다. 그래야 확보에서 NOT_READY로 되돌아오지 않는다.
    """
    async with conn.transaction():
        found = await repo.rows(
            conn, "select c.call_id from calls c join call_conditions using (call_id) left join dispatch_jobs j on j.job_id = c.dispatch_job_id"
            " where c.status = 'REQUESTED' and c.mode = 'EXTERNAL_POOL' and ready_at <= date_trunc('second', clock_timestamp()) and c.wait_limit_at > clock_timestamp()"
            " and num_nulls(gender_rule, max_size, walk_limit, wait_limit, detour_limit) = 0"
            " and (j.job_id is null or (j.request_body->>'deadline')::timestamptz <= clock_timestamp()) order by c.requested_at, c.call_id")
    return [c["call_id"] for c in found]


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


async def new_request(conn: AsyncConnection, job_id: str, call_ids: list[str], places: dict[str, list[dict]], costs: dict, seconds: int) -> MatchRequest:
    """places = {호출: pickup_candidates}, costs = {route_cost_version, route_costs, dropoff_ids: {참여자: 하차지 ID}}

    한도가 비어 있는 호출이 있으면 값을 지어내지 않고 ValueError로 알린다. waiting_calls가 고른 호출에는 없다.
    """
    async with conn.transaction():
        calls, now = await repo.load_calls(conn, call_ids), await repo.clock(conn)
        pairs = await repo.rows(conn, "select call_lo, call_hi from dispatch_exclusions where call_lo = any(%s) and call_hi = any(%s) order by 1, 2",
                                call_ids, call_ids)
    missing = [i for i, c in calls.items() if not c["wait_limit_at"] or not c["limits"] or None in (
        c["limits"][k] for k in ("gender_rule", "max_size", "walk_limit", "wait_limit", "detour_limit"))]
    if missing:
        raise ValueError(f"MISSING_LIMIT: {', '.join(missing)}")
    request = MatchRequest({
        "contract_version": "0.1", "job_id": job_id, "as_of": utc_z(now), "deadline": utc_z(now + timedelta(seconds=seconds)),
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
