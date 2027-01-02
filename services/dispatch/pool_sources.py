"""배차 워커가 끝난 동승 호출을 다시 등록할 때 쓰는 보행·도로 공급 (#291, #293, #294). 읽기만 한다.

기사가 취소해 유지하는 조는 그 둘만 준다. 그 밖에는 함께 탈 수 있는 대기 호출을 골라 같이 준다.
상대가 없으면 None이다. 해제 기록은 한 번 등록하면 끝나므로 혼자 등록해 기회를 쓰지 않는다.
보행·도로 계산과 비용 버전은 혼자 타기(solo_sources)와 같다. 시연 환경에서 행사장을 지정했을 때만 켠다.
"""
from collections.abc import Callable
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from dispatch import planning, search, solo_inputs
from dispatch import repository as repo
from dispatch.reregistration import Supply
from dispatch.route_cost_supply import current_traffic, legs_source
from dispatch.solo_sources import roads, walker
from matching import repository as matching
from matching.engine import compatible_pairs
from navigation import service as navigation
from navigation import walking

JOB_SECONDS = 15  # 함께 넣었지만 뽑히지 않은 상대는 이때까지 다른 작업에 들어가지 못한다
ANSWER_SECONDS = matching.TOTAL_SECONDS + JOB_SECONDS  # 등록부터 기사 응답까지. 승객은 그 뒤에 걷기 시작한다
MAX_PARTNERS = 5  # 호출마다 살펴볼 상대. 먼저 접수한 순서다
CALLS = """
    select c.call_id, c.version, c.dispatch_generation, c.origin::text as origin, st_y(c.origin::geometry) as lat, st_x(c.origin::geometry) as lng,
           c.wait_limit_at, p.route_version, k.ready_at, k.walk_limit, k.zone_id
      from calls c join parties p using (party_id) join call_conditions k using (call_id)
     where c.call_id = any(%s) and c.status = 'REQUESTED' and c.mode = 'EXTERNAL_POOL' and c.scheduled_at is null
       and num_nulls(c.wait_limit_at, k.ready_at, k.walk_limit) = 0 order by c.call_id"""
PEOPLE = """
    select c.call_id, m.participant_id, m.dropoff::text as dropoff, st_y(m.dropoff::geometry) as lat, st_x(m.dropoff::geometry) as lng
      from calls c join party_members m using (party_id) where c.call_id = any(%s) and m.invite_status = 'ACCEPTED' order by m.participant_id"""
ZONES = """
    select z.zone_id, z.status, st_y(z.location::geometry) as lat, st_x(z.location::geometry) as lng, d.pickup_point_id, d.stop_seconds,
           d.cutoff_lead_seconds from zones z join dispatch_pickup_policy d using (zone_id) where z.event_venue_id = %s order by z.zone_id"""


def venue_supply(connect, venue_id: str, version: str, *, find=walking.find_walk_route, calculate=navigation.calculate_route,
                 current=current_traffic) -> Supply:
    """venue_id의 승차 구역만 쓴다. 이번에 못 하면 None이고 다음 회차에 다시 부른다."""
    walks = walker(find)

    async def cost_version() -> str:
        return version

    async def clock() -> datetime:
        async with connect() as conn, conn.transaction():
            return await repo.clock(conn)

    async def read(call_ids: list[str]) -> dict:
        async with connect() as conn:
            return await _read(conn, venue_id, call_ids)

    async def supply(call_ids: list[str]) -> tuple | None:
        before = await read(call_ids)
        walked = await _walk(walks, before)
        if not (places := _places(before, call_ids, walked)):
            return None
        chosen, points = sorted(places), {x["pickup_point_id"] for found in places.values() for x in found}
        people = [p for p in before["people"] if p["call_id"] in places]
        if any(p["dropoff"] is None for p in people):
            return None
        ids, stops = planning.dropoff_stops({p["participant_id"]: p["dropoff"] for p in people})
        if stops.keys() & points:
            raise planning.MissingSource("POINT_ID_CONFLICT")
        spots = {z["pickup_point_id"]: _at(z) for z in before["zones"]} | {ids[p["participant_id"]]: _at(p) for p in people}
        queries = planning.leg_queries(points, stops)
        until = min(before["calls"][i]["wait_limit_at"] for i in chosen)
        legs = legs_source(roads(clock, version, until, calculate, current), cost_version, clock)
        answers = await legs([{"from": a, "to": b, "origin": spots[a], "destination": spots[b]} for a, b in queries], before["now"])

        # 길찾기를 기다리는 사이 바뀐 조건으로 등록하지 않는다. 시간대는 새로 읽은 칸으로 다시 구한다
        after = await read(call_ids)
        places = _places(after, call_ids, walked)
        if sorted(places) != chosen or _basis(before, chosen) != _basis(after, chosen):
            return None
        if not {x["pickup_point_id"] for found in places.values() for x in found} <= points:
            return None
        costs = planning.build_costs(queries, answers, ids, after["now"])
        left = int((min(a["valid_until"] for a in answers) - after["now"]).total_seconds())
        return (chosen, places, costs, min(JOB_SECONDS, left)) if left > 0 else None
    return supply


async def _read(conn: AsyncConnection, venue_id: str, targets: list[str], usable: Callable | None = None) -> dict:
    """한 시점의 스냅샷. 잠그지 않는다. partners는 {대상: 함께 탈 수 있는 호출}이다.
    usable(conn)은 상대 수를 세기 전에 거를 조건 (대상, 상대) -> bool을 같은 스냅샷에서 만든다."""
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read read only")
        now = await repo.clock(conn)
        if sorted(targets) in (await search.waiting_groups(conn))["kept"]:
            partners = {i: [x for x in targets if x != i] for i in targets}
        else:
            partners = await _partners(conn, targets, now, await usable(conn) if usable else lambda *_: True)
        ids = sorted({*targets, *(x for found in partners.values() for x in found)})
        calls = {c["call_id"]: c for c in await repo.rows(conn, CALLS, ids)}
        people, zones = await repo.rows(conn, PEOPLE, ids), await repo.rows(conn, ZONES, venue_id)
        until = max((c["wait_limit_at"] for c in calls.values()), default=now)
        spaces = await solo_inputs.load_spaces(conn, [z["zone_id"] for z in zones], now, until)
    return {"now": now, "until": until, "partners": partners, "calls": calls, "people": people, "zones": zones, **spaces}


async def _partners(conn: AsyncConnection, targets: list[str], now: datetime, usable: Callable) -> dict[str, list[str]]:
    requests, _ = await matching.load_requests(conn)
    excluded = await matching.excluded_pairs(conn, [q.call_id for q in requests])
    found = {}
    for target in (q for q in requests if q.call_id in targets):
        others = (q.call_id for q in requests if q is not target and usable(target.call_id, q.call_id)
                  and next(compatible_pairs((target, q), excluded, now), None))
        found[target.call_id] = [i for i, _ in zip(others, range(MAX_PARTNERS))]
    return found


def _at(row: dict) -> dict:
    return {"lat": row["lat"], "lng": row["lng"]}


def _basis(snap: dict, call_ids: list[str]) -> tuple:
    return [snap["calls"].get(i) for i in call_ids], [p for p in snap["people"] if p["call_id"] in call_ids], snap["zones"]


async def _walk(walks: Callable, snap: dict) -> dict[tuple[str, str], int]:
    """{(호출, 지점): 도보 초}. 갈 수 없거나 계산하지 못한 곳은 없다. 0초로 채우지 않는다."""
    walked = {}
    for call_id, call in snap["calls"].items():
        far = call["walk_limit"] * 60 * walking.WALK_SPEED
        near = [{"pickup_point_id": z["pickup_point_id"], **_at(z)} for z in snap["zones"] if call["zone_id"] in (None, z["zone_id"])
                and walking.meters((call["lat"], call["lng"]), (z["lat"], z["lng"])) <= far]
        for row in await walks(_at(call), near):
            if row["status"] == "OK":
                walked[call_id, row["pickup_point_id"]] = row["walk_seconds"]
    return walked


def _places(snap: dict, targets: list[str], walked: dict) -> dict[str, list[dict]]:
    """{등록할 호출: 승차 후보}. 대상은 모두 들어 있고, 어느 대상도 함께 탈 상대가 없으면 비어 있다."""
    if not set(targets) <= snap["calls"].keys():
        return {}
    points = [{**{k: s["zone"][k] for k in ("zone_id", "pickup_point_id", "stop_seconds", "cutoff_lead_seconds")},
               "open": [(snap["now"], snap["until"])], "blocked": s["blocked"], "bays": [b["free"] for b in s["bays"]]}
              for s in solo_inputs._spaces(snap, snap["until"])]
    found = {}
    for call_id, call in snap["calls"].items():
        asked = {"call_id": call_id, "ready_at": call["ready_at"], "walk_limit_seconds": call["walk_limit"] * 60}
        # 응답을 다 받은 뒤에 걸어도 닿는 시각부터 준다
        found |= planning.pickup_places([asked], [p for p in points if (call_id, p["pickup_point_id"]) in walked], walked,
                                        snap["now"] + timedelta(seconds=ANSWER_SECONDS))
    for places in planning.split_by_stop(found, points).values():  # 정차 시간이 다른 지점은 한 작업에 넣지 않는다
        if shared := _pair_up(snap, targets, places):
            return {i: [x for x in places[i] if x["pickup_point_id"] in shared.get(i, ())] for i in {*targets, *shared}}
    return {}


def _pair_up(snap: dict, targets: list[str], places: dict[str, list[dict]]) -> dict[str, set[str]]:
    """{호출: 짝과 함께 탈 수 있는 지점}. 이미 고른 상대를 먼저 써서 묶어 두는 호출을 줄인다."""
    shared: dict[str, set[str]] = {}
    for target in targets:
        common = {i: _common(snap, places, target, i) for i in snap["partners"].get(target, ()) if i in places}
        usable = [i for i, points in common.items() if points]
        if usable:
            partner = next((i for i in usable if i in shared), usable[0])
            for i in (target, partner):
                shared.setdefault(i, set()).update(common[partner])
    return shared


def _common(snap: dict, places: dict[str, list[dict]], a: str, b: str) -> set[str]:
    """두 호출이 같은 시각에, 둘 다 대기 한도 전에 탈 수 있는 지점. 시각은 모두 같은 UTC 초 단위 글이라 그대로 견준다."""
    limit = min(planning._z(snap["calls"][i]["wait_limit_at"]) for i in (a, b))
    windows = {x["pickup_point_id"]: x["boarding_window"] for x in places[b]}
    return {x["pickup_point_id"] for x in places[a] if (w := windows.get(x["pickup_point_id"]))
            and max(w["from"], x["boarding_window"]["from"]) < min(w["until"], x["boarding_window"]["until"], limit)}
