"""DB의 지점·도로 구간·정차 칸·정책을 계산에 쓸 지도로 만든다. 보행 시간은 navigation.walking이 실제 보행망에서 구한다."""
import asyncio
import math
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import timedelta

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import repository as repo
from navigation import walking
from planning.contract import SLOT_COUNT, SLOT_SECONDS, PlanningError, fingerprint
from planning.spatial.curb import STEP_METERS, is_allowed, points_at, split_candidate_id
from planning.supply.controls import whole_windows

ANCHOR_METERS = 40  # 도로 구간에서 승차 위치를 고를 때 보행 시간을 재는 간격
NEAR_CURB_METERS = 12  # 도로 구간에 이만큼 가까운 고정 승차장의 칸은 그 구간에서 뺀다
CELL_METERS = 250
LETTERS = "가나다라마바사아자차카타파하"

Walk = Callable[[dict, dict], Awaitable[dict | None]]
Point = tuple[float, float]  # (경도, 위도)

PLACE = """
    p.place_id, p.area_id, p.zone_id, p.approach_heading, p.side, p.lane, p.waiting_people, p.permission, p.valid_from, p.valid_to, z.status,
    p.policy_revision = d.revision as is_current, p.policy_revision, d.stop_seconds, d.cutoff_lead_seconds,
    (select count(*) from bays b where b.zone_id = p.zone_id and b.status = 'OPEN') as open_bays"""
SITES = f"""
    select {PLACE}, st_x(z.location::geometry) as lng, st_y(z.location::geometry) as lat,
           st_x(p.walk_point::geometry) as walk_lng, st_y(p.walk_point::geometry) as walk_lat
      from planning_places p join zones z using (zone_id) left join dispatch_pickup_policy d using (zone_id)
     where p.kind = 'SITE' and p.event_venue_id = %s order by p.place_id"""
# 위경도에서는 1도의 길이가 방향마다 달라 꺾인 선의 위치가 어긋난다. 길이와 위치를 같은 미터 좌표(EPSG:5179)에서 잰다
CURBS = f"""
    select {PLACE}, c.bays, c.bay_meters::float, c.margin_meters::float, c.min_teams, c.blocked_meters,
           st_length(m.line) as length_m,
           array(select jsonb_build_array(st_asgeojson(st_transform(st_lineinterpolatepoint(m.line, n / st_length(m.line)), 4326), 7)::jsonb -> 'coordinates',
                   st_asgeojson(st_transform(st_lineinterpolatepoint(m.side, n / st_length(m.line)), 4326), 7)::jsonb -> 'coordinates')
                   from generate_series(0, floor(st_length(m.line))::int, {STEP_METERS}) n order by n) as points,
           array(select jsonb_build_array(st_linelocatepoint(m.line, st_transform(o.location::geometry, 5179)) * st_length(m.line),
                   (select count(*) from bays b where b.zone_id = o.zone_id)) from planning_places s join zones o on o.zone_id = s.zone_id
                  where s.kind = 'SITE' and st_dwithin(o.location, c.curb_line, {NEAR_CURB_METERS})
                  order by o.zone_id) as fixed
      from planning_places p join planning_curbs c using (place_id) join zones z using (zone_id) left join dispatch_pickup_policy d using (zone_id)
      cross join lateral (select st_transform(c.curb_line::geometry, 5179) as line, st_transform(c.sidewalk_line::geometry, 5179) as side) m
     where p.event_venue_id = %s order by p.place_id"""
LANES = "select lane, max_cars from planning_lanes where event_venue_id = %s order by lane"
# 확정했거나 잡아 둔 운행이 쓰는 칸은 빼고 센다. 아직 기다리는 일행이 스스로 잡은 칸은 그 일행이 탈 자리라 남겨 둔다
FREE_BAYS = """
    select b.zone_id, count(*) as free from bays b where b.zone_id = any(%s) and b.status = 'OPEN' and not exists (
        select 1 from reservations r where r.bay_id = b.bay_id and r.status <> 'RELEASED' and r.start_at < %s and r.end_at > %s
           and r.proposal_id <> all(%s)) group by b.zone_id"""
# 국가지점번호의 격자는 EPSG:5179의 10m 단위다
CENTERS = "select st_x(p), st_y(p) from (select st_transform(st_setsrid(st_makepoint(%s, %s), 5179), 4326) as p) c"


def grid_corner(origin_id: str) -> tuple[int, int]:
    """국가지점번호 격자 ID의 왼쪽 아래 모서리(m). 예: 다사62004575 → (962000, 1945750)"""
    east, north, digits = origin_id[:1], origin_id[1:2], origin_id[2:]
    if len(digits) != 8 or not (digits.isascii() and digits.isdigit()) or east not in LETTERS or north not in LETTERS or not north:
        raise ValueError("격자 ID가 국가지점번호 10m 표기가 아님")
    return (700_000 + LETTERS.index(east) * 100_000 + int(digits[:4]) * 10,
            1_300_000 + LETTERS.index(north) * 100_000 + int(digits[4:]) * 10)


async def read_centers(conn: AsyncConnection, origins: Sequence[str]) -> dict[str, Point]:
    found = {}
    for origin in origins:
        x, y = grid_corner(origin)
        found[origin] = await (await conn.execute(CENTERS, (x + CELL_METERS / 2, y + CELL_METERS / 2))).fetchone()
    return found


async def read_places(conn: AsyncConnection, venue_id: str) -> dict:
    """map_version은 모양·정책·한도만 따른다. 통제와 빈 칸은 자주 바뀌어 넣지 않는다."""
    sites, curbs, lanes = [await repo.rows(conn, q, venue_id) for q in (SITES, CURBS, LANES)]
    fixed = [{k: str(v) for k, v in p.items() if k not in ("status", "open_bays")} for p in sites + curbs]
    return {"map_version": f"map-{fingerprint([fixed, lanes])}", "sites": sites, "curbs": curbs, "lanes": {r["lane"]: r["max_cars"] for r in lanes}}


async def read_signal(conn: AsyncConnection, venue_id: str) -> tuple:
    """지도나 정차 칸의 개폐가 달라졌는지 비교할 값."""
    found = await read_places(conn, venue_id)
    return found["map_version"], tuple((p["place_id"], p["open_bays"]) for p in found["sites"] + found["curbs"])


def find(found: Mapping, candidate_id: str) -> dict | None:
    """지금 지도에 있는 그 지점. 도로 구간의 자리는 지금도 차가 설 수 있을 때만 준다."""
    spot = split_candidate_id(candidate_id)
    place = next((p for p in found["curbs" if spot else "sites"] if p["place_id"] == (spot[0] if spot else candidate_id)), None)
    if not place or spot and not is_allowed(_shape(place), spot[1]):
        return None
    points = points_at(_shape(place), spot[1]) if spot else ([place["lng"], place["lat"]], [place["walk_lng"], place["walk_lat"]])
    return {**place, "candidate_id": candidate_id, "dispatch_zone_id": place["zone_id"], "approach": _approach(place),
            "driver_point": points[0], "passenger_point": points[1]}


def place_key(place: Mapping) -> str:
    """기사와 승객에게 보여 준 지점을 가리키는 값. 이름이 같아도 구역·자리·방향·정책이 바뀌면 달라진다."""
    return fingerprint([place.get(k) for k in ("candidate_id", "dispatch_zone_id", "driver_point", "passenger_point", "approach", "side", "policy_revision")])


async def count_free(conn: AsyncConnection, zone_ids: Sequence[str], begin, own: Sequence[str] = ()) -> dict[str, int]:
    """begin부터 한 구간 동안 비어 있는 칸. own은 빼고 세지 않을 제안이다."""
    found = await repo.rows(conn, FREE_BAYS, zone_ids, begin + timedelta(seconds=SLOT_SECONDS), begin, list(own))
    return {r["zone_id"]: r["free"] for r in found}


async def read(conn: AsyncConnection, found: Mapping, start, blocks: Sequence, own: Sequence[str] = ()) -> dict:
    """read_places의 지도에 통제와 구간별 빈 칸을 더한다."""
    zone_ids = [p["zone_id"] for p in found["sites"] + found["curbs"]]
    free = [await count_free(conn, zone_ids, start + timedelta(seconds=SLOT_SECONDS * n), own) for n in range(SLOT_COUNT)]
    return {**found, "free": free, "blocks": blocks}


async def find_walk(here: dict, pickup: dict) -> dict | None:
    """실제 보행 지도의 답. 지도 밖은 걸어올 수 없는 곳이고, None은 계산하지 못했다는 뜻이다."""
    found = await walking.find_walk_route(here, pickup)
    is_outside = any(not (walking.SOUTH <= p["lat"] <= walking.NORTH and walking.WEST <= p["lng"] <= walking.EAST) for p in (here, pickup))
    return {"status": "NO_ROUTE", "walk_seconds": None} if found is None and is_outside else found


async def _measure(walk: Walk, here: Point, to: Point) -> int | None:
    """초. 길이 없으면 None이다. 계산하지 못한 것을 길이 없다고 보면 모든 목표가 사라지므로 이 회차를 멈춘다."""
    found = await walk(_place(here), _place(to))
    if found is None:
        raise PlanningError("WALK_UNKNOWN")
    return found["walk_seconds"] if found["status"] == "OK" else None


async def _walk_from_all(centers: Mapping[str, Point], to: Point, walk: Walk) -> dict[str, int]:
    """{격자: 초}. 길이 없는 격자는 뺀다. 0초나 직선거리로 채우지 않는다."""
    times = await asyncio.gather(*(_measure(walk, center, to) for center in centers.values()))
    return {o: t for o, t in zip(centers, times, strict=True) if t is not None}


async def build(raw: Mapping, centers: Mapping[str, Point], walk: Walk) -> dict:
    """read의 결과에 격자부터의 보행 시간을 더해 zones가 받는 지도로 만든다. DB 연결을 쥐지 않고 부른다."""
    candidates = []
    for p in raw["sites"]:
        walks = await _walk_from_all(centers, (p["walk_lng"], p["walk_lat"]), walk)
        candidates.append({**_common(p, raw, walks), "candidate_id": p["place_id"], "bays": p["open_bays"], "walk_sec": walks,
                           "passenger_point": [p["walk_lng"], p["walk_lat"]], "driver_point": [p["lng"], p["lat"]],
                           "bays_by_slot": [free.get(p["zone_id"], 0) for free in raw["free"]]})
    curbs = [c for c in [await _segment(p, raw, centers, walk) for p in raw["curbs"]] if not c.pop("closed")]
    return {"map_version": raw["map_version"], "candidates": candidates, "curbs": curbs, "lane_limits": raw["lanes"]}


async def measure(spots: Iterable[dict], centers: Mapping[str, Point], walk: Walk) -> None:
    """도로 구간에서 고른 자리까지 다시 걸어 본다. 고를 때의 시간은 보도를 곧장 따라 걷는다고 본 어림값이다."""
    for spot in spots:
        spot["walk_sec"] = await _walk_from_all(centers, tuple(spot["passenger_point"]), walk)


async def measure_calls(points: Mapping[str, Point], geo: Mapping, spots: Iterable[dict], walk: Walk) -> dict[str, dict[str, int]]:
    """{호출: {지점: 초}}. 실제 호출은 격자 가운데가 아니라 부른 곳에서 잰다."""
    pairs = [(c, s) for c in points for s in [*geo["candidates"], *spots]]
    times = await asyncio.gather(*(_measure(walk, points[c], s["passenger_point"]) for c, s in pairs))
    made: dict[str, dict[str, int]] = {c: {} for c in points}
    for (c, s), t in zip(pairs, times, strict=True):
        if t is not None:
            made[c][s["candidate_id"]] = t
    return made


def _place(point: Point) -> dict:
    return {"lat": point[1], "lng": point[0]}


def _approach(p: Mapping) -> str:
    return f"heading-{p['approach_heading']}"


def _common(p: Mapping, raw: Mapping, walks: Mapping[str, int]) -> dict:
    return {"zone_id": p["area_id"], "dispatch_zone_id": p["zone_id"], "permission": p["permission"], "policy_revision": p["policy_revision"],
            "closed": p["status"] != "OPEN" or not p["is_current"] or not p["stop_seconds"], "blocked_windows": whole_windows(raw["blocks"], p["zone_id"]),
            "valid_from": utc_z(p["valid_from"]), "valid_to": utc_z(p["valid_to"]) if p["valid_to"] else None, "turn_sec": p["stop_seconds"] or 0,
            "cutoff_lead_seconds": p["cutoff_lead_seconds"] or 0, "waiting_space_people": p["waiting_people"], "lane": p["lane"], "side": p["side"],
            "heading": p["approach_heading"], "approach": _approach(p), "access_origin": min(walks, key=walks.get, default=None)}


def _shape(p: Mapping) -> dict:
    """도로 구간에서 차가 설 수 있는 곳. 구간 옆 고정 승차장의 칸도 비워 둔다."""
    fixed = [[at - n * p["bay_meters"] / 2, at + n * p["bay_meters"] / 2] for at, n in p["fixed"] if n]
    return {"length_m": p["length_m"], "bay_m": p["bay_meters"], "bays": p["bays"], "margin_m": p["margin_meters"],
            "blocked_m": p["blocked_meters"] + fixed, "points": p["points"]}


async def _segment(p: Mapping, raw: Mapping, centers: Mapping[str, Point], walk: Walk) -> dict:
    """격자마다 가장 빨리 닿는 지점을 보도의 접근점으로 삼는다."""
    access: dict[str, float] = {}
    walks: dict[str, int] = {}
    last = len(p["points"]) - 1
    for n in sorted({*range(0, last, ANCHOR_METERS // STEP_METERS), last}):
        for origin, seconds in (await _walk_from_all(centers, tuple(p["points"][n][1]), walk)).items():
            if seconds < walks.get(origin, math.inf):
                access[origin], walks[origin] = n * STEP_METERS, seconds
    return {**_common(p, raw, walks), **_shape(p), "road_id": p["place_id"], "min_teams": p["min_teams"], "access_m": access,
            "walk_to_access_s": walks, "revision": p["policy_revision"], "bays_by_slot": [min(p["bays"], free.get(p["zone_id"], 0)) for free in raw["free"]]}
