from datetime import timedelta

from psycopg import AsyncConnection

from core.db import db
from core.http import ApiError, utc_z
from dispatch import repository as repo
from fares.quotes import encode_polyline
from fares.trip_estimates import NewDestination, estimate_new_destination, read_my_estimate
from navigation.graph import LatLng
from trips.customer_schemas import DestinationIn
from trips.passenger_route import is_fresh

FARE_TOLERANCE_KRW = 500
POINT = "st_setsrid(st_makepoint(%s, %s), 4326)::geography"


def _invalid_status() -> ApiError:
    return ApiError(409, "INVALID_TRIP_STATUS", "운행 중에만 목적지를 바꿀 수 있습니다.")


def _unavailable(message: str) -> ApiError:
    return ApiError(409, "DESTINATION_CHANGE_UNAVAILABLE", message)


async def _read(conn: AsyncConnection, member_id: str, trip_id: str) -> dict:
    ride = await repo.row(
        conn, "select t.trip_id, t.status as trip_status, t.shift_id, me.*, d.stop_id, d.sequence, d.eta, w.recorded_at,"
              " st_y(w.position::geometry) as lat, st_x(w.position::geometry) as lng from trips t"
              " left join lateral (select p.ride_id, p.status, p.boarded_at, p.dropoff_stop_id, m.participant_id, m.dropoff_name, m.dropoff_address,"
              " st_y(m.dropoff::geometry) as dropoff_lat, st_x(m.dropoff::geometry) as dropoff_lng,"
              " c.call_id, c.mode, c.fare_est, c.via is not null as has_via, k.taxi_type"
              " from trip_parties y join trip_passengers p using (trip_party_id) join party_members m using (participant_id)"
              " join calls c on c.call_id = y.call_id left join call_conditions k on k.call_id = y.call_id"
              " where y.trip_id = t.trip_id and y.left_at is null and m.member_id = %s and m.invite_status = 'ACCEPTED') me on true"
              " left join trip_stops d on d.stop_id = me.dropoff_stop_id and d.trip_id = t.trip_id and d.kind = 'DROPOFF'"
              " left join dispatch_presence w on w.shift_id = t.shift_id and w.recorded_at >= me.boarded_at"
              " where t.trip_id = %s", member_id, trip_id)
    if not ride:
        raise ApiError(404, "TRIP_NOT_FOUND", "운행을 찾을 수 없습니다.")
    if not ride["ride_id"]:
        raise ApiError(403, "NOT_TRIP_PASSENGER", "본인이 이용 중인 운행만 바꿀 수 있습니다.")
    if ride["trip_status"] != "IN_PROGRESS" or ride["status"] != "BOARDED" or not ride["stop_id"]:
        raise _invalid_status()
    if ride["mode"] != "SOLO":
        raise ApiError(403, "POOL_DESTINATION_LOCKED", "함께 타는 운행은 목적지를 바꿀 수 없습니다.")
    if ride["taxi_type"] != "MEDIUM":
        raise _unavailable("일반 택시만 목적지를 바꿀 수 있습니다.")
    if ride["has_via"]:
        raise _unavailable("경유지가 있는 운행은 목적지를 바꿀 수 없습니다.")
    return ride


def _position(ride: dict) -> LatLng:
    if not is_fresh(ride):
        raise ApiError(503, "ROUTE_UNAVAILABLE", "택시 위치를 확인할 수 없습니다. 잠시 뒤 다시 시도해 주세요.")
    return ride["lat"], ride["lng"]


def _is_same(ride: dict, body: DestinationIn) -> bool:
    place = body.destination
    now = tuple(ride[k] for k in ("dropoff_name", "dropoff_address", "dropoff_lat", "dropoff_lng"))
    return now == (place.name, place.address, place.lat, place.lng) and ride["fare_est"] is not None and ride["eta"] is not None


def _present(ride: dict, body: DestinationIn) -> dict:
    return {"trip_id": ride["trip_id"], "destination": body.destination.model_dump(),
            "fare_estimate_krw": ride["fare_est"], "arrive_at": utc_z(ride["eta"])}


async def preview(member_id: str, trip_id: str, destination: LatLng) -> dict:
    async with db.connection() as conn:
        position = _position(await _read(conn, member_id, trip_id))
    found = await estimate_new_destination(trip_id, position, destination)
    async with db.connection() as conn, conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        await _read(conn, member_id, trip_id)
        if found is None:
            raise _invalid_status()
        current = await read_my_estimate(conn, trip_id, member_id)
        now = await repo.clock(conn)
    return {
        "trip_id": trip_id,
        "current_fare_estimate_krw": current,
        "fare_estimate_krw": found.fare_estimate_krw,
        "remaining_distance_meters": found.remaining_meters,
        "remaining_seconds": found.remaining_seconds,
        "arrive_at": utc_z(now + timedelta(seconds=found.remaining_seconds)),
        "polyline": encode_polyline([(p.lat, p.lng) for p in found.polyline]),
    }


async def change(member_id: str, trip_id: str, body: DestinationIn) -> dict:
    async with db.connection() as conn:
        ride = await _read(conn, member_id, trip_id)
    if _is_same(ride, body):
        return _present(ride, body)
    found = await estimate_new_destination(trip_id, _position(ride), (body.destination.lat, body.destination.lng))
    if found is None:
        raise _invalid_status()
    async with db.connection() as conn, conn.transaction():
        await _lock(conn, trip_id)
        ride = await _read(conn, member_id, trip_id)
        if _is_same(ride, body):
            return _present(ride, body)
        if found.fare_estimate_krw > body.confirmed_fare_estimate_krw + FARE_TOLERANCE_KRW:
            raise ApiError(409, "FARE_ESTIMATE_CHANGED", "예상 요금이 올랐습니다. 새 금액을 확인해 주세요.")
        return _present(await _save(conn, ride, body, found), body)


async def _lock(conn: AsyncConnection, trip_id: str) -> None:
    await repo.lock(conn)
    await conn.execute("select 1 from trips where trip_id = %s for update", (trip_id,))
    await conn.execute("select 1 from calls where call_id in (select call_id from trip_parties where trip_id = %s and left_at is null)"
                       " order by call_id for update", (trip_id,))
    await conn.execute("select 1 from shifts where shift_id = (select shift_id from trips where trip_id = %s) for update", (trip_id,))


async def _save(conn: AsyncConnection, ride: dict, body: DestinationIn, found: NewDestination) -> dict:
    place, now = body.destination, await repo.clock(conn)
    fare = min(body.confirmed_fare_estimate_krw, found.fare_estimate_krw)
    eta = now + timedelta(seconds=found.remaining_seconds)
    await conn.execute(f"update trip_stops set name = %s, location = {POINT}, eta = %s where stop_id = %s",
                       (place.name, place.lng, place.lat, eta, ride["stop_id"]))
    await conn.execute(f"update party_members set dropoff = {POINT}, dropoff_name = %s, dropoff_address = %s where participant_id = %s",
                       (place.lng, place.lat, place.name, place.address, ride["participant_id"]))
    await conn.execute("update calls set fare_est = %s, agreed_cap = null where call_id = %s", (fare, ride["call_id"]))
    trip = await repo.row(conn, "update trips set version = version + 1 where trip_id = %s returning version", ride["trip_id"])
    await conn.execute("insert into trip_events (trip_id, ride_id, event_type, actor, occurred_at) values (%s, %s, 'DESTINATION_CHANGED', 'CUSTOMER', %s)",
                       (ride["trip_id"], ride["ride_id"], now))
    ride = {**ride, "fare_est": fare, "eta": eta}
    await _tell(conn, ride, body, trip["version"])
    return ride


async def _tell(conn: AsyncConnection, ride: dict, body: DestinationIn, version: int) -> None:
    place = body.destination
    data = {"trip_id": ride["trip_id"], "destination": {"sequence": ride["sequence"], "name": place.name, "lat": place.lat, "lng": place.lng},
            "arrive_at": utc_z(ride["eta"])}
    for scope, scope_id in (("CALL", ride["call_id"]), ("SHIFT", ride["shift_id"])):
        await repo.emit(conn, "trip.destination_changed", scope, scope_id, data, ride["trip_id"], version)
