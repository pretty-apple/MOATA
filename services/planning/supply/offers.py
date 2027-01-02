from collections.abc import Iterable
from datetime import datetime

from psycopg import AsyncConnection

from core.outbox import add_event
from dispatch import repository as repo
from planning.contract import SLOT_SECONDS

CURRENT = f"""
    select r.recommendation_id, r.status, r.expires_at, r.zone_id, z.name, st_y(t.vehicle_point::geometry) as lat, st_x(t.vehicle_point::geometry) as lng,
           t.approach, r.reasons, r.distance_meters, r.drive_seconds
      from zone_recommendations r join shifts s using (shift_id) join zones z on z.zone_id = r.zone_id
      join planning_targets t on (t.plan_id, t.slot_at, t.candidate_id) = (r.plan_id, r.slot_at, r.candidate_id)
     where r.driver_id = %s and r.closed_at is null and s.offline_at is null and (r.status = 'ACCEPTED' or r.expires_at > clock_timestamp())
       and r.slot_end + interval '{SLOT_SECONDS} seconds' > clock_timestamp()"""
# 답하지 않고 시한이 지난 추천은 만료로 남겨야 다시 출근해도 유예가 이어진다
CLOSE = """
    update zone_recommendations r set status = case when x.is_late then 'EXPIRED' else 'CLOSED' end,
           close_reason = case when x.is_late then 'EXPIRED' else %(reason)s end, closed_at = %(now)s
      from (select recommendation_id, status = 'OFFERED' and expires_at <= %(now)s as is_late from zone_recommendations
             where (driver_id = %(driver)s or vehicle_id = %(vehicle)s) and closed_at is null for update) x
     where r.recommendation_id = x.recommendation_id returning r.recommendation_id, r.shift_id"""


async def read_current(conn: AsyncConnection, driver_id: str) -> dict | None:
    return await repo.row(conn, CURRENT, driver_id)


async def close(conn: AsyncConnection, driver_id: str, vehicle_id: str, reason: str, now: datetime) -> None:
    found = await conn.execute(CLOSE, {"reason": reason, "now": now, "driver": driver_id, "vehicle": vehicle_id})
    await tell(conn, await found.fetchall())


async def tell(conn: AsyncConnection, changed: Iterable[tuple[str, str]]) -> None:
    # repo.emit은 근무 행을 잠가, 장소 잠금을 쥔 쪽과 배차가 서로 기다릴 수 있다
    for recommendation_id, shift_id in changed:
        await add_event(conn, "zone.recommended", "SHIFT", shift_id, {"recommendation_id": recommendation_id})
