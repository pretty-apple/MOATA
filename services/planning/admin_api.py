"""운영자가 보는 지금의 승차 지점 계획. 기사 추천과 같은 대수를 읽는다. 계산하거나 추천을 보내지 않는다."""
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from psycopg import AsyncConnection
from pydantic import BaseModel

from core.db import db
from core.http import ApiError, ok, text, utc_z
from core.permissions import allowed
from dispatch import repository as repo
from planning.contract import SLOT_COUNT, SLOT_SECONDS

router = APIRouter(prefix="/api/v1/admin/planning")
# 쿼리 하나로 읽어 두 계획의 지점이 섞이지 않는다. 마지막 구간까지 끝난 계획은 주지 않는다
STATUS = f"""
    with asked as materialized (select clock_timestamp() as at)
    select r.plan_id, r.issued_at, r.valid_until, r.valid_until <= asked.at as is_expired, r.forecast_id, r.unknown_cells, r.idle_taxi_count, r.unplaced_teams,
           t.slot_at, t.zone_id, z.name, st_y(t.vehicle_point::geometry) as lat, st_x(t.vehicle_point::geometry) as lng, t.team_count, t.people_count,
           t.capacity, t.target_count, t.secured_count, t.pending_count, t.target_count - t.secured_count - t.pending_count as short_count
      from asked cross join event_venues v
      left join planning_runs r on r.event_venue_id = v.event_venue_id and r.is_published
       and r.bucket_at + interval '{SLOT_COUNT * SLOT_SECONDS} seconds' > asked.at
      left join planning_targets t on t.plan_id = r.plan_id left join zones z on z.zone_id = t.zone_id
     where v.event_venue_id = %s order by t.slot_at, t.candidate_id"""
COUNTS = ("team_count", "people_count", "capacity", "target_count", "secured_count", "pending_count", "short_count")


class VenueQuery(BaseModel):
    event_venue_id: text(50)


async def read_plan(conn: AsyncConnection, venue_id: str) -> dict | None:
    """저장된 마지막 계획. 확보와 제안 중은 계획을 만든 순간의 값이다."""
    found = await repo.rows(conn, STATUS, venue_id)
    if not found:
        raise ApiError(404, "EVENT_VENUE_NOT_FOUND", "행사장을 찾을 수 없습니다.")
    first = found[0]
    if not first["plan_id"]:
        return None
    return {"computed_at": utc_z(first["issued_at"]), "valid_until": utc_z(first["valid_until"]), "is_expired": first["is_expired"],
            "basis": "FORECAST" if first["forecast_id"] else "CALLS_ONLY", "unknown_cell_count": first["unknown_cells"],
            "idle_taxi_count": first["idle_taxi_count"], "unplaced_team_count": first["unplaced_teams"],
            "targets": [{"slot_at": utc_z(r["slot_at"]), "pickup_zone_id": r["zone_id"], "name": r["name"], "lat": r["lat"], "lng": r["lng"],
                         **{k: r[k] for k in COUNTS}} for r in found if r["slot_at"]]}


@router.get("/status", dependencies=[Depends(allowed("TRIP_READ"))])
async def read_status(request: Request, q: Annotated[VenueQuery, Query()]):
    async with db.connection() as conn:
        return ok(request, await read_plan(conn, q.event_venue_id), "승차 지점 계획 조회를 완료했습니다.")
