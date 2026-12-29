"""단독 호출의 경유지 한 곳 (#370). 정차나 하차가 아니라서 trip_stops에 넣지 않고 호출에 저장된 값을 읽는다."""
from psycopg import AsyncConnection

from dispatch import repository as repo
from navigation.schemas import RouteOut, RoutePoint

POINT_ID = "via"
PASSED = "VIA_PASSED"
# 승차장 도착 확인(trips.service)과 같은 기준. 길에서 100m 넘게 떨어진 경유지는 지났다고 남지 않는다
PASS_METERS, ACCURACY_METERS = 100, 50


async def of_trip(conn: AsyncConnection, trip_id: str) -> dict | None:
    return await repo.row(
        conn, "select coalesce(c.via_name, '경유지') as name, st_y(c.via::geometry) as lat, st_x(c.via::geometry) as lng,"
              " exists (select 1 from trip_events e where e.trip_id = y.trip_id and e.event_type = %s) as is_passed"
              " from trip_parties y join calls c using (call_id)"
              " where y.trip_id = %s and y.left_at is null and c.mode = 'SOLO' and c.via is not null", PASSED, trip_id)


async def note_passed(conn: AsyncConnection, shift_id: str, sample: dict) -> None:
    """출발한 뒤 경유지 가까이에서 잰 위치면 지났다고 한 번 남긴다. 좌표는 남기지 않는다."""
    if sample["accuracy_meters"] > ACCURACY_METERS:
        return
    async with conn.transaction():
        await conn.execute(
            "insert into trip_events (trip_id, event_type, occurred_at, actor)"
            " select t.trip_id, %(passed)s, %(at)s, 'SYSTEM' from trips t join trip_parties y using (trip_id) join calls c using (call_id)"
            " where t.shift_id = %(shift)s and t.status = 'IN_PROGRESS' and t.started_at <= %(at)s and y.left_at is null"
            " and c.mode = 'SOLO' and c.via is not null"
            " and st_dwithin(c.via, st_setsrid(st_makepoint(%(lng)s, %(lat)s), 4326)::geography, %(meters)s)"
            " and not exists (select 1 from trip_events e where e.trip_id = t.trip_id and e.event_type = %(passed)s)",
            {"passed": PASSED, "at": sample["recorded_at"], "shift": shift_id, "lat": sample["lat"], "lng": sample["lng"], "meters": PASS_METERS})


def point(stopover: dict) -> RoutePoint:
    return RoutePoint(point_id=POINT_ID, lat=stopover["lat"], lng=stopover["lng"])


def hide(route: RouteOut) -> RouteOut:
    """경유지에서 나뉜 두 구간을 하나로 합치고 경유지 도착 안내를 뺀다. 앱은 구간의 끝을 정차 ID와 견준다."""
    legs = []
    for leg in route.legs:
        if legs and legs[-1].to == POINT_ID:
            before = legs.pop()
            leg = leg.model_copy(update={"from_": before.from_, "distance_meters": before.distance_meters + leg.distance_meters,
                                         "duration_seconds": before.duration_seconds + leg.duration_seconds})
        legs.append(leg)
    return route.model_copy(update={"legs": legs, "maneuvers": [m for m in route.maneuvers if m.point_id != POINT_ID]})
