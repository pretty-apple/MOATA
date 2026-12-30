from datetime import datetime, timedelta
from fractions import Fraction
from itertools import permutations
from uuid import uuid4

from psycopg import AsyncConnection

from boarding.guide import WALK_METERS_PER_SECOND
from core.db import db
from core.http import ApiError, utc_z
from dispatch import repository as repo
from dispatch.rules import check_driver
from fares.estimates import FareRule, Leg, Party, allocate, meter_fare, pick_level, quote_alone, quote_pool
from fares.estimate_schemas import PoolEstimateIn, RouteEstimateIn, TripIn
from matching.engine import MAX_PARTY, MAX_PEOPLE
from navigation.graph import LatLng
from navigation.schemas import RouteIn, RouteOut, RoutePoint
from navigation.service import calculate_route

QUOTE_LIFE = timedelta(minutes=3)
TAXI_SEATS = 4
ZONE_METERS = 10 * 60 * WALK_METERS_PER_SECOND
DELAY_SECONDS = 5 * 60


async def make_quote(conn: AsyncConnection, basis: dict) -> dict | None:
    job = await repo.row(conn, "select request_body from dispatch_jobs where job_id = %s", basis["job_id"])
    request, candidate, asked = job["request_body"], basis["candidate"], basis["parties"]
    rules = {r["policy_id"]: FareRule.model_validate(r["fare_rule"]) for r in await repo.rows(
        conn, "select policy_id, fare_rule from fare_policies where policy_id = any(%s)", [p["policy_id"] for p in asked.values()])}
    plan, now = candidate["route_plan"], await repo.clock(conn)
    legs = [Leg(leg["distance_m"], leg["duration_seconds"], tuple(leg["on_board"])) for leg in plan["legs"]]
    snapshots = {s["party_id"]: s for s in request["party_snapshots"]}
    costs = {(c["from"], c["to"]): (c["distance_m"], c["duration_seconds"]) for c in request["route_costs"]}
    parties = []
    for call in sorted((c for c in request["calls"] if c["call_id"] in asked), key=lambda c: (datetime.fromisoformat(c["requested_at"]), c["call_id"])):
        people = sorted(snapshots[call["party_id"]]["participants"], key=lambda p: p["invite_seq"])
        stops = {p["participant_id"]: p["dropoff_id"] for p in people}
        party = asked[call["call_id"]]
        solo = legs if len(asked) == 1 else _find_solo_legs(costs, candidate["pickup_point_id"], stops)
        parties.append(Party(call["call_id"], rules[party["policy_id"]], solo, list(stops), party["agreed_cap"]))

    pickup_at, taxi_type = datetime.fromisoformat(plan["pickup_at"]), basis["taxi_type"]
    if len(parties) == 1:
        quote = quote_alone(parties[0], taxi_type, pickup_at)
    else:
        level = pick_level(parties[0].rule.pool, await _count_waiting(conn, now), await _count_taxis(conn, candidate["seat_count"], now))
        quote = quote_pool(parties, taxi_type, legs, pickup_at, level)
    if quote is None:
        return None
    for fare in quote["parties"]:
        fare["policy_id"] = asked[fare["call_id"]]["policy_id"]
    subsidy = quote["estimated_income_krw"] - sum(fare["pooled_estimate_krw"] for fare in quote["parties"])
    return {**quote, "subsidy_krw": subsidy, **{k: candidate[k] for k in ("candidate_id", "route_plan_id", "route_plan_version")},
            "quote_id": f"q_{uuid4().hex}", "valid_until": utc_z(now + QUOTE_LIFE)}


def _find_solo_legs(costs: dict, pickup: str, stops: dict[str, str]) -> list[Leg]:
    routes = []
    for order in permutations(set(stops.values())):
        path = list(zip((pickup, *order), order))
        if all(hop in costs for hop in path):
            routes.append((sum(costs[hop][1] for hop in path), order, path))
    if not routes:
        raise LookupError("혼자 갈 때의 거리와 시간이 없다")
    _, order, path = min(routes)
    return [Leg(*costs[hop], tuple(p for p, stop in stops.items() if stop in order[i:])) for i, hop in enumerate(path)]


async def _count_waiting(conn: AsyncConnection, now: datetime) -> int:
    found = await repo.row(conn, "select count(*) as waiting from calls where status = 'REQUESTED' and scheduled_at is null"
                                 " and (wait_limit_at is null or wait_limit_at > %s)", now)
    return found["waiting"]


async def _count_taxis(conn: AsyncConnection, seats: int, now: datetime) -> int:
    need = {"proposal_id": None, "is_pool": True, "seat_count": seats}
    return sum(check_driver(need, driver, now) is None for driver in await repo.load_drivers(conn))


async def read_current_policy(conn: AsyncConnection) -> tuple[str, FareRule]:
    found = await repo.row(conn, "select policy_id, fare_rule from fare_policies where region = '서울' and fare_rule <> '{}' and valid_from <= now()"
                                 " and (valid_to is null or valid_to > now()) order by valid_from desc, version desc limit 1")
    if not found:
        raise LookupError("지금 쓸 요금 정책이 없다")
    return found["policy_id"], FareRule.model_validate(found["fare_rule"])


async def estimate_route(q: RouteEstimateIn) -> dict:
    async with db.connection() as conn:
        (_, rule), now = await read_current_policy(conn), await repo.clock(conn)
    route, fares = await price_route(rule, (q.origin_lat, q.origin_lng), (q.dest_lat, q.dest_lng),
                                     None if q.via_lat is None else (q.via_lat, q.via_lng), q.depart_at or now)
    return {
        "distance_meters": route.distance_meters, "duration_seconds": route.duration_seconds,
        "polyline": encode_polyline([(p.lat, p.lng) for p in route.polyline]),
        "options": [{"mode": "SOLO", "taxi_type": taxi_type, "fare_estimate_krw": won, "wait_seconds": None}
                    for taxi_type, won in sorted(fares.items(), key=lambda item: item[1])],
        "calculated_at": utc_z(now)}


async def price_route(rule: FareRule, origin: LatLng, destination: LatLng, via: LatLng | None, at: datetime) -> tuple[RouteOut, dict[str, int]]:
    """at에 혼자 출발할 때의 경로와 차종별 예상 요금. 심야 할증도 at으로 정한다."""
    if origin == destination:
        raise ApiError(422, "SAME_ORIGIN_DESTINATION", "출발지와 목적지가 같습니다.")

    def point(name: str, place: LatLng) -> RoutePoint:
        return RoutePoint(point_id=name, lat=place[0], lng=place[1])
    route = await find_route(at, point("origin", origin), point("destination", destination), [point("via", via)] if via else [])
    return route, {taxi_type: meter_fare(meter, route.distance_meters, route.duration_seconds, at) for taxi_type, meter in rule.meters.items()}


async def find_route(at: datetime, origin: RoutePoint, destination: RoutePoint, waypoints: list[RoutePoint]) -> RouteOut:
    """찾지 못하면 승객에게 보여 줄 오류로 바꾼다."""
    route = await calculate_route(RouteIn(depart_at=at, origin=origin, waypoints=waypoints, destination=destination))
    if route.status == "NO_ROUTE":
        raise ApiError(422, "OUT_OF_SERVICE_AREA", "서비스 지역이 아닙니다.")
    if route.status != "OK":
        raise ApiError(503, "ROUTE_UNAVAILABLE", "지금은 경로를 계산할 수 없습니다. 잠시 뒤 다시 시도해 주세요.")
    return route


async def estimate_pool(q: PoolEstimateIn) -> dict:
    size = q.passenger_count
    async with db.connection() as conn:
        (_, rule), now = await read_current_policy(conn), await repo.clock(conn)
        if q.taxi_type not in rule.meters or size > TAXI_SEATS:
            raise ApiError(422, "INVALID_PARTY_SIZE", "선택한 방식으로 탈 수 없는 인원입니다.")
        level = pick_level(rule.pool, await _count_waiting(conn, now), await _count_taxis(conn, size + 1, now))
        waits = await _read_waits(conn, q, now)
    route, metered = await price_route(rule, (q.origin_lat, q.origin_lng), (q.dest_lat, q.dest_lng), None, now)
    solo, fares = metered[q.taxi_type], {}
    if size <= MAX_PARTY and size < MAX_PEOPLE:
        groups = [f"P{i}" for i in range(size)], ["other"]
        same_way = [Party(people[0], rule, [Leg(route.distance_meters, route.duration_seconds, tuple(people))], people, None) for people in groups]
        quote = quote_pool(same_way, q.taxi_type, same_way[0].solo_legs, now, level)
        if quote:
            fares["EXTERNAL_POOL"] = min(share["estimate_krw"] for share in quote["parties"][0]["shares"])
    if size > 1:
        fares["PARTY_ONLY"] = solo // size
    return {
        "solo_fare_estimate_krw": solo,
        "options": [{"mode": mode, "min_fare_estimate_krw": won, "max_saving_krw": solo - won, "wait_seconds": waits.get(5) if mode == "PARTY_ONLY" else None,
                     "duration_seconds": route.duration_seconds} for mode, won in fares.items()],
        "delay_notice": {"is_delayed": True, "reason": "기다리는 사람이 많아 택시가 늦게 잡힐 수 있어요.", "wait_min_seconds": min(waits.values()),
                         "wait_max_seconds": max(waits.values())} if max(waits.values(), default=0) > DELAY_SECONDS else None}


async def _read_waits(conn: AsyncConnection, q: TripIn, now: datetime) -> dict[int, int]:
    found = await repo.rows(
        conn, "with here as (select st_setsrid(st_makepoint(%s, %s), 4326)::geography as point),"
        " near as (select zone_id from zones, here where status = 'OPEN' and st_dwithin(location, point, %s) order by st_distance(location, point), zone_id limit 1)"
        " select distinct on (horizon_min) horizon_min, round(wait_min * 60)::int as seconds from forecasts join near using (zone_id)"
        " where horizon_min in (5, 10) and as_of between %s - interval '5 minutes' and %s order by horizon_min, as_of desc",
        q.origin_lng, q.origin_lat, ZONE_METERS, now, now)
    return {f["horizon_min"]: f["seconds"] for f in found}


def encode_polyline(points: list[tuple[float, float]]) -> str:
    out, before = [], (0, 0)
    for point in points:
        here = tuple(round(x * 100_000) for x in point)
        for now, last in zip(here, before):
            value = (now - last) << 1
            value = ~value if now < last else value
            while value >= 32:
                out.append(chr((32 | value & 31) + 63))
                value >>= 5
            out.append(chr(value + 63))
        before = here
    return "".join(out)


async def read_proposal_fares(member_id: str, proposal_id: str) -> dict:
    async with db.connection() as conn:
        proposal = await repo.row(conn, "select version from proposals where proposal_id = %s", proposal_id)
        if not proposal:
            raise _not_found()
        mine = await repo.rows(
            conn, "select o.call_id, m.participant_id from offer_parties o join calls c using (call_id) join party_members m using (party_id)"
            " where o.proposal_id = %s and m.member_id = %s and m.invite_status = 'ACCEPTED' order by o.call_id", proposal_id, member_id)
        if not mine:
            raise _not_member()
        saved = await repo.row(conn, "select q.quote_id, q.quote_body, q.basis from dispatch_context x join dispatch_quotes q using (quote_id) where x.proposal_id = %s",
                               proposal_id)
    if not saved:
        raise _not_found()
    quote, legs = saved["quote_body"], saved["basis"]["candidate"]["route_plan"]["legs"]
    me = {(m["call_id"], m["participant_id"]) for m in mine}
    found = next(((p, s) for p in quote["parties"] for s in p["shares"] if (p["call_id"], s["participant_id"]) in me), None)
    if not found:
        raise _not_member()
    party, my_fare = found[0], found[1]["estimate_krw"]
    rides = [(i, fare, len(leg["on_board"])) for i, (fare, leg) in enumerate(zip(quote["leg_fares_krw"], legs), 1)
             if found[1]["participant_id"] in leg["on_board"]]
    return {
        "proposal_id": proposal_id, "version": proposal["version"], "call_id": party["call_id"], "quote_id": saved["quote_id"],
        "solo_fare_estimate_krw": party["solo_estimate_krw"], "party_fare_estimate_krw": party["pooled_estimate_krw"],
        "party_fare_cap_krw": party["offered_cap_krw"], "saving_krw": party["saving_krw"], "my_fare_estimate_krw": my_fare,
        "segments": [{"sequence": i, "fare_estimate_krw": fare, "rider_count": riders, "my_amount_krw": won}
                     for (i, fare, riders), won in zip(rides, allocate(my_fare, [Fraction(fare, riders) for _, fare, riders in rides]))]}


def _not_member() -> ApiError:
    return ApiError(403, "NOT_PROPOSAL_MEMBER", "이 제안에 포함된 일행만 볼 수 있습니다.")


def _not_found() -> ApiError:
    return ApiError(404, "PROPOSAL_NOT_FOUND", "제안을 찾을 수 없습니다.")
