"""DB의 지점·도로 구간·정차 칸·정책을 계산에 쓸 지도로 만든다. 보행 시간은 navigation.walking이 실제 보행망에서 구한다."""
import asyncio
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import timedelta

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import repository as repo
from planning.contract import SLOT_COUNT, SLOT_SECONDS, fingerprint
from planning.spatial.curb import point_at
from planning.supply.controls import windows

ANCHOR_METERS = 40  # 도로 구간에서 보행 시간을 재는 간격. 그 사이는 보도를 따라 걷는다고 본다
NEAR_CURB_METERS = 12  # 도로 구간에 이만큼 가까운 고정 승차장의 칸은 그 구간에서 뺀다
CELL_METERS = 250
LETTERS = "가나다라마바사아자차카타파하"

Walk = Callable[[dict, dict], Awaitable[dict | None]]
Point = tuple[float, float]  # (경도, 위도)

PLACE = """
    p.area_id, p.zone_id, p.approach_heading, p.side, p.lane, p.waiting_people, p.permission, p.valid_from, p.valid_to, z.status,
    p.policy_revision = d.revision as is_current, p.policy_revision, d.stop_seconds, d.cutoff_lead_seconds,
    (select count(*) from bays b where b.zone_id = p.zone_id and b.status = 'OPEN') as open_bays"""
SITES = f"""
    select p.candidate_id, {PLACE}, st_x(z.location::geometry) as lng, st_y(z.location::geometry) as lat,
           st_x(p.walk_point::geometry) as walk_lng, st_y(p.walk_point::geometry) as walk_lat
      from planning_sites p join zones z using (zone_id) left join dispatch_pickup_policy d using (zone_id)
     where p.event_venue_id = %s order by p.candidate_id"""
CURBS = f"""
    select p.curb_id, {PLACE}, p.bays, p.bay_meters::float, p.margin_meters::float, p.min_teams, p.blocked_meters,
           st_length(p.curb_line) as length_m, st_asgeojson(p.curb_line, 7)::jsonb -> 'coordinates' as curb,
           st_asgeojson(p.sidewalk_line, 7)::jsonb -> 'coordinates' as sidewalk,
           array(select jsonb_build_array(st_linelocatepoint(p.curb_line::geometry, o.location::geometry) * st_length(p.curb_line),
                   (select count(*) from bays b where b.zone_id = o.zone_id)) from planning_sites s join zones o on o.zone_id = s.zone_id
                  where s.event_venue_id = p.event_venue_id and st_dwithin(o.location, p.curb_line, {NEAR_CURB_METERS})) as fixed
      from planning_curbs p join zones z using (zone_id) left join dispatch_pickup_policy d using (zone_id)
     where p.event_venue_id = %s order by p.curb_id"""
# 확정했거나 잡아 둔 운행이 쓰는 칸은 빼고 센다
FREE_BAYS = """
    select b.zone_id, count(*) as free from bays b where b.zone_id = any(%s) and b.status = 'OPEN' and not exists (
        select 1 from reservations r where r.bay_id = b.bay_id and r.status <> 'RELEASED' and r.start_at < %s and r.end_at > %s) group by b.zone_id"""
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


async def read(conn: AsyncConnection, venue_id: str, start, blocks: Mapping) -> dict:
    """한 시점의 지점과 구간별 빈 칸. map_version은 모양·정책만 따른다. 통제와 빈 칸은 자주 바뀌어 넣지 않는다."""
    sites, curbs = await repo.rows(conn, SITES, venue_id), await repo.rows(conn, CURBS, venue_id)
    zone_ids, free = [p["zone_id"] for p in sites + curbs], []
    for slot in range(SLOT_COUNT):
        begin = start + timedelta(seconds=SLOT_SECONDS * slot)
        found = await repo.rows(conn, FREE_BAYS, zone_ids, begin + timedelta(seconds=SLOT_SECONDS), begin)
        free.append({r["zone_id"]: r["free"] for r in found})
    fixed = [{k: str(v) for k, v in p.items() if k not in ("status", "open_bays")} for p in sites + curbs]
    return {"map_version": f"map-{fingerprint(fixed)}", "sites": sites, "curbs": curbs, "free": free, "blocks": blocks}


async def build(raw: Mapping, centers: Mapping[str, Point], walk: Walk) -> dict:
    """read의 결과에 격자부터의 보행 시간을 더해 zones가 받는 지도로 만든다. DB 연결을 쥐지 않고 부른다."""
    async def seconds(origin: str, to: Point) -> int | None:
        found = await walk(_place(centers[origin]), _place(to))
        return found["walk_seconds"] if found and found["status"] == "OK" else None

    async def from_all(to: Point) -> dict[str, int]:
        times = await asyncio.gather(*(seconds(o, to) for o in centers))
        return {o: t for o, t in zip(centers, times, strict=True) if t is not None}

    candidates = []
    for p in raw["sites"]:
        walks = await from_all((p["walk_lng"], p["walk_lat"]))
        candidates.append({**_common(p, p["candidate_id"], raw, walks), "candidate_id": p["candidate_id"], "bays": p["open_bays"], "walk_sec": walks,
                           "passenger_point": [p["walk_lng"], p["walk_lat"]], "driver_point": [p["lng"], p["lat"]],
                           "bays_by_slot": [free.get(p["zone_id"], 0) for free in raw["free"]]})
    curbs = [c for c in [await _segment(p, raw, from_all) for p in raw["curbs"]] if not c.pop("closed")]
    return {"map_version": raw["map_version"], "candidates": candidates, "curbs": curbs, "lane_limits": {}}


def _place(point: Point) -> dict:
    return {"lat": point[1], "lng": point[0]}


def _common(p: Mapping, candidate_id: str, raw: Mapping, walks: Mapping[str, int]) -> dict:
    return {"zone_id": p["area_id"], "dispatch_zone_id": p["zone_id"], "permission": p["permission"], "policy_revision": p["policy_revision"],
            "closed": p["status"] != "OPEN" or not p["is_current"] or not p["stop_seconds"], "blocked_windows": windows(raw["blocks"], p["zone_id"], candidate_id),
            "valid_from": utc_z(p["valid_from"]), "valid_to": utc_z(p["valid_to"]) if p["valid_to"] else None, "turn_sec": p["stop_seconds"] or 0,
            "cutoff_lead_seconds": p["cutoff_lead_seconds"] or 0, "waiting_space_people": p["waiting_people"], "lane": p["lane"], "side": p["side"],
            "heading": p["approach_heading"], "approach": f"heading-{p['approach_heading']}", "access_origin": min(walks, key=walks.get, default=None)}


async def _segment(p: Mapping, raw: Mapping, from_all) -> dict:
    """격자마다 가장 빨리 닿는 지점을 보도의 접근점으로 삼는다."""
    length = p["length_m"]
    count = max(1, math.ceil(length / ANCHOR_METERS))
    access: dict[str, float] = {}
    walks: dict[str, int] = {}
    for n in range(count + 1):
        for origin, seconds in (await from_all(tuple(point_at(p["sidewalk"], n / count)))).items():
            if seconds < walks.get(origin, math.inf):
                access[origin], walks[origin] = length * n / count, seconds
    fixed = [[at - n * p["bay_meters"] / 2, at + n * p["bay_meters"] / 2] for at, n in p["fixed"] if n]
    common = _common(p, p["curb_id"], raw, walks)
    return {**common, "road_id": p["curb_id"], "length_m": length, "bay_m": p["bay_meters"], "bays": p["bays"], "margin_m": p["margin_meters"],
            "min_teams": p["min_teams"], "blocked_m": p["blocked_meters"] + fixed, "access_m": access, "walk_to_access_s": walks,
            "curb_lonlat": p["curb"], "sidewalk_lonlat": p["sidewalk"], "revision": p["policy_revision"],
            "bays_by_slot": [min(p["bays"], free.get(p["zone_id"], 0)) for free in raw["free"]]}
