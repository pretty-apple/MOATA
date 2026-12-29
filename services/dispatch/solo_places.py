"""즉시 단독 호출의 승차 구역 범위와 도보 시간을 solo_inputs.collect에 공급한다 (#287).

area는 DB에 있는 것만 읽는다. 희망 구역이 있으면 그 구역 하나이고, 닫혔거나 통제 중이어도 다른 구역을 넣지 않는다.
희망 구역이 없으면 행사장의 구역 전부다. 호출에는 행사장이 저장되지 않고 고르는 기준도 정해지지 않아 venue_of로 받는다. 없으면 None이고 배차는 보류된다.

도보 경로를 계산하는 곳(#395)은 아직 없어 route로 받는다. 승차 안내(#357)의 find_walk_route와 같은 모양이다. 차도 경로인 navigation을 넣으면 안 된다.
"""
import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta

from dispatch import repository as repo

log = logging.getLogger("uvicorn.error")
TIME_LIMIT_SECONDS = 3  # 지점마다. 도로 길찾기의 제한과 같다
AT_ONCE = 4

CALL = "select c.wait_limit_at, k.zone_id from calls c left join call_conditions k using (call_id) where c.call_id = %s"
ZONES = """
    select z.zone_id, d.stop_seconds from zones z left join dispatch_pickup_policy d using (zone_id)
     where case when %s::text is null then z.event_venue_id = %s else z.zone_id = %s end order by z.zone_id"""


def area_source(connect: Callable, venue_of: Callable[[str], Awaitable[str | None]] | None = None) -> Callable[[str], Awaitable[dict | None]]:
    """호출 → {zone_ids, until}. 범위를 확인하지 못하면 None.

    until은 대기 마감에 승차를 시작한 차의 정차가 끝나는 때다. solo_candidate가 승차 시작을 대기 마감 전으로 자르므로 그 뒤의 칸은 볼 일이 없다.
    """
    async def area(call_id: str) -> dict | None:
        async with connect() as conn, conn.transaction():
            call = await repo.row(conn, CALL, call_id)
        if not call or not call["wait_limit_at"]:
            return None
        preferred = call["zone_id"]
        venue = await venue_of(call_id) if venue_of and not preferred else None
        if not preferred and not venue:
            return None
        async with connect() as conn, conn.transaction():
            zones = await repo.rows(conn, ZONES, preferred, venue, preferred)
        if not zones:
            return None
        stop = max(z["stop_seconds"] or 0 for z in zones)
        return {"zone_ids": [z["zone_id"] for z in zones], "until": call["wait_limit_at"] + timedelta(seconds=stop)}
    return area


def walk_source(route: Callable[[dict, dict], Awaitable[dict | None]]) -> Callable[..., Awaitable[list[dict]]]:
    """route({lat, lng}, {lat, lng}) → {walk_seconds, status: OK|NO_ROUTE}. status가 없으면 OK로 보고, 모르면 None이다.

    시간 초과·오류·None·시간이 빠진 답은 그 지점을 비운다. 0초나 직선거리로 채우지 않으며, 비면 collect가 운영에서 보류한다.
    """
    async def walks(origin: dict, places: list[dict]) -> list[dict]:
        turn = asyncio.Semaphore(AT_ONCE)

        async def ask(place: dict) -> dict | None:
            point = place["pickup_point_id"]
            async with turn:
                try:
                    found = await asyncio.wait_for(route(*({k: at[k] for k in ("lat", "lng")} for at in (origin, place))), TIME_LIMIT_SECONDS)
                except Exception as e:
                    log.warning("도보 경로 조회 실패 %s: %s", point, type(e).__name__)
                    return None
            found = found if isinstance(found, dict) else {}
            status, seconds = found.get("status", "OK"), found.get("walk_seconds")
            if status == "NO_ROUTE":
                return {"pickup_point_id": point, "status": "NO_ROUTE", "walk_seconds": None, "source": "ROUTE"}
            if status != "OK" or type(seconds) is not int:
                log.warning("도보 시간을 받지 못함 %s: %s", point, status)
                return None
            return {"pickup_point_id": point, "status": "OK", "walk_seconds": seconds, "source": "ROUTE"}
        return [row for row in await asyncio.gather(*map(ask, places)) if row]
    return walks
