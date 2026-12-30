"""일행 전용 호출을 단독과 같은 즉시 배차 흐름에 잇는다 (#299). 확인한 경로(#297), 후보(#298), 판정(#299)을 묶으며 저장하지 않는다."""
from collections.abc import Callable, Mapping
from copy import deepcopy
from datetime import datetime

from psycopg import AsyncConnection

from dispatch import party_candidate, party_dispatch, party_inputs
from dispatch import repository as repo
from dispatch.solo_candidate import InvalidInput

CALL = """
    select c.call_id, c.dispatch_job_id, c.status, c.mode, c.version, c.dispatch_generation, c.wait_limit_at, c.policy_id, c.agreed_cap,
           c.scheduled_at, k.headcount, k.taxi_type, k.ready_at, k.walk_limit, k.detour_limit
      from calls c join call_conditions k using (call_id) where c.call_id = %s"""


async def load_route(conn: AsyncConnection, call_id: str) -> dict | None:
    """호출이 가리키는 경로와 그 일행의 지금 값. 부르는 쪽의 트랜잭션 안에서 읽고 잠그지 않는다."""
    party = await repo.row(
        conn, "select p.party_id, p.party_status, p.mode, p.route_version, st_y(p.origin::geometry) as lat, st_x(p.origin::geometry) as lng,"
        " c.route_plan_id from calls c join parties p using (party_id) where c.call_id = %s", call_id)
    if not party:
        return None
    people = await repo.rows(
        conn, "select m.participant_id, m.role, m.confirmed_route_version, st_y(m.dropoff::geometry) as lat, st_x(m.dropoff::geometry) as lng,"
        " u.status from party_members m left join members u using (member_id)"
        " where m.party_id = %s and m.invite_status = 'ACCEPTED' order by m.participant_id", party["party_id"])
    plans = await repo.rows(
        conn, "select route_plan_id, route_version, status, stops, taxi_type from route_plans where party_id = %s"
        " and status not in ('EXPIRED', 'CANCELED') and route_version >= %s order by route_plan_id", party["party_id"], party["route_version"])
    return {"party": party, "people": people, "plans": plans}


def confirmed_stops(route: Mapping, taxi_type: str) -> tuple[list[dict] | None, str | None]:
    """(전원이 확인한 하차 순서, None) 또는 (None, 사유). 다른 순서나 경로로 대신하지 않는다."""
    party, plans = route["party"], route["plans"]
    try:
        stops = party_inputs._check(party, route["people"], plans, party["route_plan_id"], party["route_version"])
    except party_inputs._Held as held:
        return None, str(held)
    return (stops, None) if plans[0]["taxi_type"] == taxi_type else (None, "CONDITION_MISMATCH")


def stop_ids(stops: list[dict]) -> dict[str, str]:
    return {who: f"STOP-{stop['sequence']}" for stop in stops for who in stop["participant_ids"]}


def builder(found: Mapping) -> Callable:
    """quoting.hold_single에 넘길 build_alone(conn, job_id). 확보 잠금 안에서도 불려 그때의 호출과 경로로 다시 본다."""
    found = deepcopy(dict(found))

    async def build_alone(conn: AsyncConnection, job_id: str) -> tuple[dict, str] | None:
        async with conn.transaction():
            job = await repo.row(conn, "select request_body from dispatch_jobs where job_id = %s", job_id)
            call = await repo.row(conn, CALL, found["call_id"])
            route = await load_route(conn, found["call_id"])
            now = await repo.clock(conn)
        if not job or not call or not route or job["request_body"].get("job_id") != job_id:
            raise InvalidInput("JOB_MISMATCH")
        return choose(found, job["request_body"], call, route, now)
    return build_alone


def choose(found: Mapping, request: Mapping, call: Mapping, route: Mapping, now: datetime) -> tuple[dict, str] | None:
    """(후보, 칸 ID). 태울 곳이 없으면 None, 근거가 낡았거나 어긋나면 InvalidInput."""
    try:
        return _choose(found, request, call, route, now)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as e:
        raise InvalidInput("MALFORMED") from e


def _choose(found, request, call, route, now) -> tuple[dict, str] | None:
    version, route_version, generation = found["expected"]
    party, (asked,) = found["party"], request["calls"]
    sent = [(p["pickup_point_id"], p["zone_id"], p["walk_seconds"]) for p in asked["pickup_candidates"]]
    if ((asked["call_id"], asked["version"], asked["party_route_version"]) != (found["call_id"], version, route_version)
            or sent != [(p["pickup_point_id"], p["zone_id"], p["walk_seconds"]) for p in found["pickups"]]
            or (request["route_cost_version"], request["route_costs"]) != (found["route_cost_version"], found["route_costs"])):
        raise InvalidInput("JOB_MISMATCH")
    if call["dispatch_generation"] != generation + 1:
        raise InvalidInput("CALL_CHANGED")
    if now >= datetime.fromisoformat(request["deadline"]):
        raise InvalidInput("EXPIRED")
    stops, reason = confirmed_stops(route, call["taxi_type"])
    if reason:
        raise InvalidInput(reason)
    if stops != party["stops"]:
        raise InvalidInput("ROUTE_CHANGED")

    riders = found["dropoff_ids"]
    limits = {f"{name}_limit_seconds": None if call[f"{name}_limit"] is None else call[f"{name}_limit"] * 60 for name in ("walk", "detour")}
    confirmed = [p["participant_id"] for p in route["people"] if p["confirmed_route_version"] == route["party"]["route_version"]]
    legs = [{**leg, "valid_until": datetime.fromisoformat(leg["valid_until"])} for leg in found["route_legs"]]
    built = party_candidate.compose(
        {"call_id": call["call_id"], "version": call["version"], "mode": call["mode"], "party_route_version": route["party"]["route_version"],
         "ready_at": call["ready_at"], "wait_limit_at": call["wait_limit_at"], "headcount": call["headcount"], "taxi_type": call["taxi_type"],
         "riders": riders, **limits},
        {"status": "CONFIRMED", "route_version": route_version, "taxi_type": route["plans"][0]["taxi_type"], "confirmed_ids": confirmed, "stops": stops},
        found["pickups"], legs, found["route_cost_version"], now)
    if not built:
        return None
    fixed = party_dispatch.Fixed(found["call_id"], version, route_version, tuple(tuple(s["participant_ids"]) for s in party["stops"]))
    state = party_dispatch.Call(
        job_id=call["dispatch_job_id"], status=call["status"], mode=call["mode"], call_version=call["version"],
        route_version=route["party"]["route_version"], headcount=call["headcount"],
        participants=frozenset(p["participant_id"] for p in route["people"]), confirmed=frozenset(confirmed), wait_limit_at=call["wait_limit_at"],
        policy_id=call["policy_id"], agreed_cap=call["agreed_cap"], is_reserved=call["scheduled_at"] is not None, proposal=None)
    verdict = party_dispatch.decide(fixed, state, built[0], None, job_id=request["job_id"],
                                    cost_valid_until=datetime.fromisoformat(found["valid_until"]), now=now)
    if verdict.action != "ASK_QUOTE":
        raise InvalidInput(verdict.reason)
    return built
