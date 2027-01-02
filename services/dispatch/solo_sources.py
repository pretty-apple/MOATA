"""배차 워커가 혼자 타기·일행 전용·예약에 쓰는 보행·도로 공급 (#453). 보행은 잠실 도보 지도, 도로는 내비 길찾기로 계산한다.

시연 환경에서 행사장을 지정했을 때만 켠다. 운영 구역과 도보 한도의 기준은 #287에서 정한다.
비용 버전은 동승과 같은 설정값을 쓴다. 수락은 API 프로세스가 대조하는데, 교통 스냅샷 ID(#288 traffic_source)는 프로세스마다 달라
그 값을 쓰면 정상 수락이 COST_CHANGED로 닫힌다. 대신 길찾기 답은 교통 갱신 한 주기까지만 믿는다.
"""
import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from dispatch import repository as repo
from dispatch import planning, solo_inputs
from dispatch.pipeline import DEMO_CALL, SoloPerCall, SoloSources
from dispatch.route_cost_supply import current_traffic, legs_source, route_supply
from navigation import service as navigation
from navigation import walking
from navigation.traffic import UPDATE_SECONDS

log = logging.getLogger("uvicorn.error")
JOB_SECONDS = 60
KEPT_WALKS = 2000
ZONES = """
    select v.event_venue_id, z.zone_id, d.pickup_point_id, d.stop_seconds,
           st_y(z.location::geometry) as lat, st_x(z.location::geometry) as lng,
           z.status = 'OPEN' and not exists (
             select 1 from zone_controls c where c.zone_id = z.zone_id and c.status <> all(%s)
               and c.starts_at <= %s and (c.ends_at is null or c.ends_at > %s)) as is_usable
      from event_venues v left join (zones z join dispatch_pickup_policy d using (zone_id))
        using (event_venue_id)
     where v.event_venue_id = any(%s) order by z.zone_id"""


def walker(find: Callable = walking.find_walk_route) -> Callable:
    """solo_inputs의 walks. 한 번 구한 길은 기억한다."""
    walked: dict[tuple, dict] = {}  # 지도가 바뀌지 않아 같은 두 곳의 답은 같다

    async def walk(origin: dict, place: dict) -> dict | None:
        key = origin["lat"], origin["lng"], place["lat"], place["lng"]
        if key not in walked:
            found = await find({"lat": key[0], "lng": key[1]}, {"lat": key[2], "lng": key[3]})
            if not found:
                return None  # 계산하지 못한 것은 갈 수 없는 것이 아니다. 남기지 않고 다음에 다시 묻는다
            if len(walked) >= KEPT_WALKS:
                walked.clear()
            walked[key] = {"status": found["status"], "walk_seconds": found["walk_seconds"], "source": "ROUTE"}
        return walked[key]

    async def walks(origin: dict, places: list[dict]) -> list[dict]:
        """계산하지 못한 지점은 답에서 뺀다. 수집이 0초로 채우지 않고 보류한다."""
        found = await asyncio.gather(*(walk(origin, place) for place in places))
        return [{"pickup_point_id": place["pickup_point_id"], **answer} for place, answer in zip(places, found) if answer]
    return walks


def _parse_venue_ids(value: str) -> list[str]:
    venue_ids = []
    for part in value.split(","):
        venue_id = part.strip()
        if not venue_id:
            log.warning("DISPATCH_SOLO_VENUE_ID에서 빈 행사장 ID를 건너뜀")
        elif venue_id in venue_ids:
            log.warning("DISPATCH_SOLO_VENUE_ID에서 중복 행사장 ID를 건너뜀: %s", venue_id)
        else:
            venue_ids.append(venue_id)
    return venue_ids


def _nearest_venue_zones(zones: list[dict], answers: list[dict]) -> list[dict]:
    seconds = {
        a["pickup_point_id"]: a["walk_seconds"]
        for a in answers
        if a["status"] == "OK" and a["walk_seconds"] is not None
    }
    # 답이 없는 지점은 남겨 수집이 보류하게 하고, 멀다고 확인한 지점만 뺀다
    zones = [
        z for z in zones
        if seconds.get(z["pickup_point_id"], 0) <= solo_inputs.SEARCH_WALK_SECONDS
    ]
    if len({z["event_venue_id"] for z in zones}) <= 1:
        return zones
    usable = [z for z in zones if z["is_usable"]]
    nearest = min(
        (z for z in usable or zones if z["pickup_point_id"] in seconds),
        key=lambda z: (seconds[z["pickup_point_id"]], z["zone_id"]),
        default=None,
    )
    if not nearest:
        return []
    return [z for z in zones if z["event_venue_id"] == nearest["event_venue_id"]]


def venue_sources(venue_id: str, version: str, *, find=walking.find_walk_route, calculate=navigation.calculate_route,
                  current=current_traffic) -> SoloPerCall | None:
    """고른 구역이 설정한 행사장 밖이면 보류한다. 고르지 않았으면 도보로 가장 가까운 행사장에서 SEARCH_WALK_SECONDS 안인 구역만 준다."""
    venue_ids = _parse_venue_ids(venue_id)
    if not venue_ids:
        return None
    missing: set[str] = set()
    noted: set[str] = set()
    walks = walker(find)

    async def cost_version() -> str:
        return version

    async def build(conn: AsyncConnection, call_id: str) -> SoloSources | None:
        async def clock() -> datetime:
            async with conn.transaction():
                return await repo.clock(conn)

        async with conn.transaction():
            call = await repo.row(conn, DEMO_CALL, call_id)
            now = await repo.clock(conn)
            rows = await repo.rows(conn, ZONES, list(repo.CONTROL_ENDED), now, now, venue_ids)
        if not call or not call["wait_limit_at"]:
            return None
        for unknown in set(venue_ids) - {r["event_venue_id"] for r in rows} - missing:
            log.warning("등록되지 않은 행사장 ID를 건너뜀: %s", unknown)
            missing.add(unknown)
        zones = [r for r in rows if r["zone_id"] is not None]
        if call["zone_id"]:
            zones = [z for z in zones if z["zone_id"] == call["zone_id"]]
        else:
            # 직선으로도 먼 곳은 묻지 않는다. 지도 밖의 먼 구역 하나가 답이 없어 호출 전체를 보류시키지 않게 한다
            near = solo_inputs.SEARCH_WALK_SECONDS * walking.WALK_SPEED
            zones = [z for z in zones if walking.meters((call["lat"], call["lng"]), (z["lat"], z["lng"])) <= near]
            zones = _nearest_venue_zones(zones, await walks(call, zones))
        if not zones:
            if call_id not in noted:  # 회차마다 되풀이하지 않는다
                if len(noted) >= KEPT_WALKS:
                    noted.clear()
                noted.add(call_id)
                log.warning("쓸 수 있는 승차 구역이 없어 배차를 시작하지 않음: %s (%s)", call_id,
                            "고른 구역이 행사장 밖이거나 승차 정책이 없음" if call["zone_id"] else "걸어서 갈 거리에 구역이 없거나 행사장 ID·승차 정책이 맞지 않음")
            return None
        limit = call["scheduled_at"] or call["wait_limit_at"]  # 예약의 대기 마감은 분 내림 값이라 승차 시각보다 이를 수 있다
        # 승차는 마감 전에 시작하면 되고 정차는 그 뒤에 끝날 수 있다
        stop = timedelta(seconds=max(z["stop_seconds"] for z in zones))
        area = {"zone_ids": [z["zone_id"] for z in zones], "until": limit + stop}

        async def within(_: str) -> dict:
            return area

        async def is_current(asked: str, valid_until: datetime) -> bool:
            return asked == version and await clock() < valid_until
        return SoloSources(within, walks, legs_source(roads(clock, version, limit, calculate, current), cost_version, clock),
                           cost_version, JOB_SECONDS, is_current)
    return SoloPerCall(build, cost_version)


def roads(clock: Callable, version: str, wait_limit_at: datetime, calculate: Callable, current: Callable) -> Callable:
    """한 교통 상황으로 모든 방향을 계산하고 버전과 유효기한을 붙인다. 교통이 없으면 내비처럼 평소 속도로 계산한다.
    교통 없이 시작했는데 도중에 생기면 구간마다 속도 기준이 다를 수 있어 버린다."""
    async def supply(queries: list[dict], depart_at: datetime) -> list[dict]:
        valid_until = min(await clock() + timedelta(seconds=UPDATE_SECONDS), wait_limit_at)
        snapshot = await current()
        rows = await route_supply(lambda req: calculate(req, snapshot))(queries, depart_at)
        if snapshot is None and await current() is not None:  # 내비는 None을 받으면 구간마다 지금 교통을 다시 읽는다
            raise planning.CostsUnavailable("TRAFFIC_CHANGED")
        issued_at = await clock()
        return [{**row, "route_cost_version": version, "issued_at": issued_at, "valid_until": valid_until} for row in rows]
    return supply
