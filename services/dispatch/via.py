"""단독 호출의 경유지 한 곳 (#370). 정차나 하차가 아니라서 trip_stops에 넣지 않고 호출에 저장된 값을 읽는다."""
from psycopg import AsyncConnection

from dispatch import repository as repo
from navigation.schemas import RouteOut, RoutePoint

POINT_ID = "via"
NEAR, PASSED = "VIA_NEAR", "VIA_PASSED"
# 경계에서 위치가 흔들려도 도착 전에 지난 것이 되지 않게 벗어나는 거리를 오차만큼 더 둔다
NEAR_METERS, ACCURACY_METERS = 100, 50
LEAVE_METERS = NEAR_METERS + ACCURACY_METERS


async def of_trip(conn: AsyncConnection, trip_id: str) -> dict | None:
    return await repo.row(
        conn, "select coalesce(c.via_name, '경유지') as name, st_y(c.via::geometry) as lat, st_x(c.via::geometry) as lng,"
              " exists (select 1 from trip_events e where e.trip_id = y.trip_id and e.event_type = %s) as is_passed"
              " from trip_parties y join calls c using (call_id)"
              " where y.trip_id = %s and y.left_at is null and c.mode = 'SOLO' and c.via is not null", PASSED, trip_id)


async def note_passed(conn: AsyncConnection, shift_id: str, sample: dict) -> None:
    """출발한 뒤 경유지 가까이 왔다가 벗어나면 지났다고 남긴다. 좌표는 남기지 않는다.

    늦게 처리된 표본이 있어, 가까이 온 시각보다 뒤에 잰 위치만 벗어난 것으로 본다."""
    if sample["accuracy_meters"] > ACCURACY_METERS:
        return
    async with conn.transaction():
        trip = await repo.row(
            conn, "select t.trip_id, st_distance(c.via, st_setsrid(st_makepoint(%s, %s), 4326)::geography) as meters,"
                  " exists (select 1 from trip_events e where e.trip_id = t.trip_id and e.event_type = %s and e.occurred_at < %s) as is_near"
                  " from trips t join trip_parties y using (trip_id) join calls c using (call_id)"
                  " where t.shift_id = %s and t.status = 'IN_PROGRESS' and t.started_at <= %s and y.left_at is null"
                  " and c.mode = 'SOLO' and c.via is not null"
                  " and not exists (select 1 from trip_events e where e.trip_id = t.trip_id and e.event_type = %s)",
            sample["lng"], sample["lat"], NEAR, sample["recorded_at"], shift_id, sample["recorded_at"], PASSED)
        if not trip:
            return
        if trip["is_near"]:
            kind = PASSED if trip["meters"] > LEAVE_METERS else None
        else:
            kind = NEAR if trip["meters"] <= NEAR_METERS else None
        if kind:
            # 기사가 같은 때 직접 알렸을 수 있어 운행을 잠근 뒤 다시 본다
            await conn.execute("select 1 from trips where trip_id = %s for update", (trip["trip_id"],))
            await conn.execute("insert into trip_events (trip_id, event_type, occurred_at, actor) select %s, %s, %s, 'SYSTEM'"
                               " where not exists (select 1 from trip_events where trip_id = %s and event_type in (%s, %s))",
                               (trip["trip_id"], kind, sample["recorded_at"], trip["trip_id"], kind, PASSED))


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
