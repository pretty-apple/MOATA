from datetime import datetime, timezone

from fastapi import APIRouter, Request

from core.auth import Driver
from core.db import db
from core.http import ApiError, ok
from dispatch import repository as repo
from dispatch import via
from navigation import demo, service
from navigation.schemas import Coordinate, FasterRouteIn, FasterRouteOut, Heading, Leg, RouteIn, RouteOut, RoutePoint

router = APIRouter(prefix="/api/v1/driver")


class PositionIn(Coordinate):
    heading_degrees: Heading | None = None


async def _goals(driver_id: str, trip_id: str) -> list[RoutePoint]:
    """남은 정차. 아직 지나지 않은 경유지는 첫 하차지 앞에 넣는다."""
    async with db.connection() as conn, conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        trip = await repo.row(conn, "select t.status, s.driver_id, t.boarding_deadline_at is not null as is_arrived"
                                    " from trips t join shifts s using (shift_id) where t.trip_id = %s", trip_id)
        if not trip:
            raise ApiError(404, "TRIP_NOT_FOUND", "운행을 찾을 수 없습니다.")
        if trip["driver_id"] != driver_id:
            raise ApiError(403, "NOT_ASSIGNED_DRIVER", "배정된 기사만 할 수 있습니다.")
        stops = []
        if trip["status"] in ("ASSIGNED", "IN_PROGRESS"):
            stops = await repo.rows(
                conn, "select s.stop_id as point_id, s.kind, st_y(s.location::geometry) as lat, st_x(s.location::geometry) as lng from trip_stops s"
                      " where s.trip_id = %s and (s.kind = 'PICKUP' and not %s or s.kind = 'DROPOFF' and exists ("
                      "select 1 from trip_passengers p join trip_parties y using (trip_party_id) where y.trip_id = s.trip_id and y.left_at is null"
                      " and p.dropoff_stop_id = s.stop_id and p.status not in ('NO_SHOW', 'ALIGHTED'))) order by s.sequence", trip_id, trip["is_arrived"])
        stopover = await via.of_trip(conn, trip_id) if stops else None
    if not stops:
        raise ApiError(409, "INVALID_TRIP_STATUS", "안내할 목적지가 없습니다.")
    points = [RoutePoint(**stop) for stop in stops]
    dropoff = next((i for i, stop in enumerate(stops) if stop["kind"] == "DROPOFF"), None)
    if dropoff is not None and stopover and not stopover["is_passed"]:
        points.insert(dropoff, via.point(stopover))
    return points


@router.post("/trips/{trip_id}/route")
async def read_route(request: Request, user: Driver, trip_id: str, body: PositionIn):
    *waypoints, destination = await _goals(user, trip_id)
    origin = RoutePoint(point_id="start", **body.model_dump())
    route = RouteIn(depart_at=datetime.now(timezone.utc), origin=origin, waypoints=waypoints, destination=destination)
    return ok(request, via.hide(await service.calculate_tracked_route(route, demo.jam_of(user))), "운행 경로 계산을 완료했습니다.")


@router.post("/trips/{trip_id}/faster-route")
async def read_faster_route(request: Request, user: Driver, trip_id: str, body: FasterRouteIn):
    goals = await _goals(user, trip_id)
    found = await service.find_faster_route(goals, body.track, body.along_meters, demo.jam_of(user))
    if await _goals(user, trip_id) != goals:
        found = FasterRouteOut(status="STALE")
    return ok(request, found.model_copy(update={
        "current_legs": _hide_via(found.current_legs), "route": found.route and via.hide(found.route)}), "빠른 길 확인을 완료했습니다.")


def _hide_via(legs: list[Leg]) -> list[Leg]:
    return via.hide(RouteOut(status="OK", legs=legs)).legs
