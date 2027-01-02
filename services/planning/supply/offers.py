from collections.abc import Iterable
from datetime import datetime

from psycopg import AsyncConnection

from core.outbox import add_event
from dispatch import repository as repo

CURRENT = """
    select r.recommendation_id, r.status, r.expires_at, r.zone_id, z.name, st_y(t.vehicle_point::geometry) as lat, st_x(t.vehicle_point::geometry) as lng,
           t.approach, r.reasons, r.distance_meters, r.drive_seconds
      from zone_recommendations r join shifts s using (shift_id) join zones z on z.zone_id = r.zone_id
      join planning_targets t on (t.plan_id, t.slot_at, t.candidate_id) = (r.plan_id, r.slot_at, r.candidate_id)
     where r.driver_id = %s and r.closed_at is null and s.offline_at is null and (r.status = 'ACCEPTED' or r.expires_at > clock_timestamp())"""
CLOSE = """
    update zone_recommendations set status = 'CLOSED', close_reason = %s, closed_at = %s
     where (driver_id = %s or vehicle_id = %s) and closed_at is null returning recommendation_id, shift_id"""


async def read_current(conn: AsyncConnection, driver_id: str) -> dict | None:
    return await repo.row(conn, CURRENT, driver_id)


async def close(conn: AsyncConnection, driver_id: str, vehicle_id: str, reason: str, now: datetime) -> None:
    found = await conn.execute(CLOSE, (reason, now, driver_id, vehicle_id))
    await tell(conn, await found.fetchall())


async def tell(conn: AsyncConnection, changed: Iterable[tuple[str, str]]) -> None:
    # repo.emit은 근무 행을 잠가, 장소 잠금을 쥔 쪽과 배차가 서로 기다릴 수 있다
    for recommendation_id, shift_id in changed:
        await add_event(conn, "zone.recommended", "SHIFT", shift_id, {"recommendation_id": recommendation_id})
