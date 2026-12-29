import asyncio
import logging
import math
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from dispatch import repository as repo
from dispatch import rules

log = logging.getLogger("uvicorn.error")

KEEP_SECONDS = 20
CACHE_SECONDS = 1


async def estimate(pickup: dict, cars: list[dict], depart_at: datetime) -> list[dict]:
    from dispatch.eta import service_estimator
    return await service_estimator()(pickup, cars, depart_at)


async def find_seconds(connect, client, trip_id: str) -> int | None:
    try:
        return await _find_seconds(connect, client, trip_id)
    except Exception as e:
        log.warning("차량 도착 시각을 구하지 못함: %s", type(e).__name__)
        return None


async def _find_seconds(connect, client, trip_id: str) -> int | None:
    async with connect() as conn:
        found = await _approach(conn, trip_id)
    if not found:
        return None
    pickup, car, now = found
    key = f"driver_eta:{trip_id}:{pickup['pickup_point_id']}"
    arrives_at = await _use_cache(client.get(key))
    if arrives_at is None:
        answer, = await estimate(pickup, [car], now)
        arrives_at = answer["eta"] or ""
        await _use_cache(client.set(key, arrives_at, ex=KEEP_SECONDS))
    if not arrives_at:
        return None
    return max(0, math.ceil((datetime.fromisoformat(arrives_at) - now).total_seconds()))


async def _use_cache(work):
    try:
        return await asyncio.wait_for(work, CACHE_SECONDS)
    except Exception as e:
        log.warning("도착 시각 캐시를 쓰지 못함: %s", type(e).__name__)
        return None


async def _approach(conn: AsyncConnection, trip_id: str) -> tuple[dict, dict, datetime] | None:
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        now = await repo.clock(conn)
        pickup = await repo.row(
            conn, "select t.shift_id, z.zone_id as pickup_point_id, st_y(z.location::geometry) as lat, st_x(z.location::geometry) as lng"
            " from trips t join shifts s using (shift_id) join reservations r on r.proposal_id = t.final_proposal_id"
            " join bays b using (bay_id) join zones z on z.zone_id = b.zone_id"
            " where t.trip_id = %s and t.status = 'ASSIGNED' and s.offline_at is null and not exists"
            " (select 1 from trip_stops p where p.trip_id = t.trip_id and p.kind = 'PICKUP' and p.arrived_at is not null)", trip_id)
        car = pickup and await repo.load_driver(conn, pickup.pop("shift_id"))
    if not car or not car["recorded_at"] or not timedelta(0) <= now - car["recorded_at"] <= rules.LOCATION_AGE:
        return None
    return pickup, {k: car[k] for k in ("driver_id", "vehicle_id", "lat", "lng", "recorded_at")}, now
