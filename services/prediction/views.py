"""승차장 현황과 예측 조회 (명세: 승차장 현황, 승차 지점별 소요 시간, 진입로별 혼잡도).

지금 대기 시간 = 지금 인원 ÷ 최근 5분 동안 1분에 태운 인원. 줄이 5분 내내 있지 않았으면
태우는 속도를 몰라 null이다.
"""

from backoffice.field import ZONES, _zone
from boarding.guide import WALK_METERS_PER_SECOND
from core.db import db
from core.http import ApiError, utc_z
from navigation.schemas import RoutePoint
from planning.supply import offers
from prediction.contract import calculate_pressure

SPEED = """select z.zone_id, r.speed from zones z cross join lateral (
      select case when count(*) = 5 and min(waiting) > 0 then sum(boarded) / 5.0
          end::float as speed
      from (select waiting, boarded from zone_metrics where zone_id = z.zone_id and
          bucket_at > now() - interval '7 minutes' order by bucket_at desc limit 5) m) r
    where z.event_venue_id = %s"""
WALK = (
    "select zone_id, st_distance(location, st_setsrid(st_makepoint(%s, %s),"
    " 4326)::geography) from zones where event_venue_id = %s"
)

# 요청에 목적지가 없어서, 배차가 확정된 뒤(P09-7)에만 그때 동의한 일행 예상 요금을 안다
FARE = """select pooled_est from party_members m join calls c using (party_id) join
    trip_parties t using (call_id) join offer_parties o on o.call_id = c.call_id and
    o.proposal_id = t.accepted_proposal_id
    where m.member_id = %s and m.invite_status = 'ACCEPTED' and c.status in
        ('CONFIRMED', 'BOARDED') and t.left_at is null limit 1"""


async def _fetch_zones(conn, venue: str) -> tuple[str | None, list[dict]]:
    rows = await (await conn.execute(ZONES, (venue, venue))).fetchall()
    speeds = dict(await (await conn.execute(SPEED, (venue,))).fetchall())
    zones = []
    for row in rows:
        zone = _zone(row)
        waiting = zone["waiting_passenger_count"]
        wait, _, level = (
            (0, None, "LOW")
            if waiting == 0
            else calculate_pressure(waiting, speeds.get(row[0]))
        )
        zones.append({**zone, "wait_seconds": wait, "congestion_level": level})
    measured = min((row[8] for row in rows if row[8]), default=None)
    return measured and utc_z(measured), zones


async def list_zones(venue: str) -> dict:
    async with db.connection() as conn:
        measured_at, zones = await _fetch_zones(conn, venue)
    return {"measured_at": measured_at, "zones": zones}


async def list_zone_estimates(
    member_id: str,
    venue: str,
    lat: float,
    lng: float,
    walk_limit: int | None,
    wait_limit: int | None,
) -> dict:
    """걷는 시간과 기다리는 시간의 합이 짧은 순서.

    대기 시간을 모르는 구역은 추천할 수 없어 뺀다. 배차 전에는 예상 요금이 null이다.
    """
    async with db.connection() as conn:
        _, zones = await _fetch_zones(conn, venue)
        meters = dict(await (await conn.execute(WALK, (lng, lat, venue))).fetchall())
        fare = await (await conn.execute(FARE, (member_id,))).fetchone()
    items = []
    for zone in zones:
        # shortcut: 직선 거리로 센다. 보행 길찾기가 생기면 그 시간으로 바꾼다
        walk, wait = (
            round(meters[zone["pickup_zone_id"]] / WALK_METERS_PER_SECOND),
            zone["wait_seconds"],
        )
        if (
            zone["is_closed"]
            or wait is None
            or (walk_limit and walk > walk_limit * 60)
            or (wait_limit and wait > wait_limit * 60)
        ):
            continue
        items.append(
            {
                "pickup_zone_id": zone["pickup_zone_id"],
                "walk_seconds": walk,
                "wait_seconds": wait,
                "total_seconds": walk + wait,
                "fare_estimate_krw": fare and fare[0],
            }
        )
    items.sort(key=lambda i: (i["total_seconds"], i["pickup_zone_id"]))
    return {
        "recommended_zone_id": items[0]["pickup_zone_id"] if items else None,
        "items": items,
    }


async def list_driver_zones() -> dict:
    """기사 앱 첫 화면(D04)의 지도에 찍을 승차장."""
    async with db.connection() as conn:
        rows = await (
            await conn.execute(
                "select zone_id, name, st_y(location::geometry),"
                " st_x(location::geometry), status = 'CLOSED' from zones"
                " order by name, zone_id"
            )
        ).fetchall()
    keys = ("pickup_zone_id", "name", "lat", "lng", "is_closed")
    return {"items": [dict(zip(keys, row, strict=True)) for row in rows]}


async def find_zone_point(zone_id: str, driver_id: str) -> RoutePoint:
    async with db.connection() as conn:
        offer = await offers.read_current(conn, driver_id)
        if offer and (offer["status"], offer["zone_id"]) == ("ACCEPTED", zone_id):
            return RoutePoint(
                point_id=zone_id,
                lat=offer["lat"],
                lng=offer["lng"],
                heading_degrees=int(offer["approach"].removeprefix("heading-")),
            )
        row = await (
            await conn.execute(
                "select st_y(location::geometry), st_x(location::geometry) from zones"
                " where zone_id = %s",
                (zone_id,),
            )
        ).fetchone()
    if not row:
        raise ApiError(404, "PICKUP_ZONE_NOT_FOUND", "승차장을 찾을 수 없습니다.")
    return RoutePoint(point_id=zone_id, lat=row[0], lng=row[1])


async def list_venues() -> dict:
    """진입로가 등록된 행사장. 기사가 혼잡도를 볼 곳을 고른다(D05)."""
    async with db.connection() as conn:
        rows = await (
            await conn.execute(
                "select event_venue_id, name from event_venues v where exists (select 1"
                " from zones join entrances using (zone_id) where event_venue_id ="
                " v.event_venue_id) order by name, event_venue_id"
            )
        ).fetchall()
    return {"items": [{"event_venue_id": v, "name": name} for v, name in rows]}


async def list_entrances(venue: str) -> dict:
    """진입로 센서가 없어 진입로가 이어진 승차 구역의 값을 준다."""
    async with db.connection() as conn:
        measured_at, zones = await _fetch_zones(conn, venue)
        rows = await (
            await conn.execute(
                "select entrance_id, e.name, zone_id from entrances e join zones using"
                " (zone_id) where event_venue_id = %s order by e.name, entrance_id",
                (venue,),
            )
        ).fetchall()
    found = {zone["pickup_zone_id"]: zone for zone in zones}
    shown = (
        "waiting_passenger_count",
        "entering_vehicle_count",
        "free_bay_count",
        "congestion_level",
        "is_closed",
    )
    return {
        "measured_at": measured_at,
        "items": [
            {
                "entrance_id": e,
                "name": name,
                "pickup_zone_id": zone,
                **{k: found[zone][k] for k in shown},
            }
            for e, name, zone in rows
        ],
    }
