from datetime import datetime, timedelta

from psycopg import AsyncConnection

from boarding.current import WAITING
from core.db import db
from core.http import ApiError, utc_z
from dispatch import repository as repo
from trips.schemas import ArrivalIn, StartIn

ARRIVAL_METERS, ACCURACY_METERS = 100, 50
BOARDING_TIME = timedelta(minutes=3)


def _state_changed() -> ApiError:
    return ApiError(409, "STATE_VERSION_CONFLICT", "운행 상태가 바뀌었습니다. 다시 확인해 주세요.")


def _not_assigned() -> ApiError:
    return ApiError(403, "NOT_ASSIGNED_DRIVER", "배정된 기사만 할 수 있습니다.")


async def _lock_trip(conn: AsyncConnection, driver_id: str, trip_id: str) -> dict:
    await repo.lock(conn)
    trip = await repo.row(conn, "select t.*, s.driver_id from trips t join shifts s using (shift_id) where t.trip_id = %s for update of t", trip_id)
    if not trip:
        raise ApiError(404, "TRIP_NOT_FOUND", "운행을 찾을 수 없습니다.")
    if trip["driver_id"] != driver_id:
        raise _not_assigned()
    calls = await repo.rows(conn, "select call_id, status from calls where call_id in"
                                  " (select call_id from trip_parties where trip_id = %s and left_at is null) order by call_id for update", trip_id)
    trip["calls"] = {c["call_id"]: c["status"] for c in calls}
    trip["state_version"] = (await repo.row(conn, "select state_version from shifts where shift_id = %s for update", trip["shift_id"]))["state_version"]
    return trip


async def _note(conn: AsyncConnection, trip_id: str, kind: str, at: datetime, ride_id: str | None = None, reason: str | None = None) -> None:
    await conn.execute("insert into trip_events (trip_id, ride_id, event_type, reason, occurred_at, actor) values (%s, %s, %s, %s, %s, 'DRIVER')",
                       (trip_id, ride_id, kind, reason, at))


async def _version(conn: AsyncConnection, trip: dict) -> int:
    return (await repo.row(conn, "select state_version from shifts where shift_id = %s", trip["shift_id"]))["state_version"]


async def _passengers(conn: AsyncConnection, trip_id: str) -> list[dict]:
    return await repo.rows(
        conn, "select p.ride_id, p.participant_id, p.status, y.call_id, y.current_rep_id, s.stop_id, s.sequence, s.name, s.eta"
              " from trip_passengers p join trip_parties y using (trip_party_id) left join trip_stops s on s.stop_id = p.dropoff_stop_id"
              " where y.trip_id = %s and y.left_at is null order by p.participant_id", trip_id)


def _on_board(passengers: list[dict]) -> list[dict]:
    return [p for p in passengers if p["status"] == "BOARDED"]


def _next_stop(riders: list[dict]) -> dict | None:
    stop = min((p for p in riders if p["stop_id"]), key=lambda p: p["sequence"], default=None)
    return stop and {"sequence": stop["sequence"], "name": stop["name"], "arrive_at": stop["eta"] and utc_z(stop["eta"])}


async def arrive(driver_id: str, trip_id: str, body: ArrivalIn) -> dict:
    async with db.connection() as conn, conn.transaction():
        trip = await _lock_trip(conn, driver_id, trip_id)
        stop = await repo.row(
            conn, "select stop_id, arrived_at, st_distance(location, st_setsrid(st_makepoint(%s::float8, %s::float8), 4326)::geography) as meters"
                  " from trip_stops where trip_id = %s and kind = 'PICKUP' order by sequence limit 1", body.lng, body.lat, trip_id)
        if stop["arrived_at"]:
            return {"trip_id": trip_id, "status": trip["status"], "arrived_at": utc_z(stop["arrived_at"]), "state_version": trip["state_version"]}
        if trip["status"] != "ASSIGNED" or trip["state_version"] != body.state_version:
            raise _state_changed()
        bay = await repo.row(conn, "select bay_id from reservations where proposal_id = %s and status = 'RESERVED' for update", trip["final_proposal_id"])
        if not bay or bay["bay_id"] != body.bay_id:
            raise ApiError(409, "WRONG_PICKUP_BAY", "배정된 정차 칸이 아닙니다.")
        if await repo.row(conn, "select 1 from reservations where bay_id = %s and status = 'OCCUPIED' limit 1", body.bay_id):
            raise ApiError(409, "WRONG_PICKUP_BAY", "다른 차량이 사용 중인 정차 칸입니다.")
        if body.accuracy_meters > ACCURACY_METERS or stop["meters"] > ARRIVAL_METERS:
            raise ApiError(422, "TOO_FAR_FROM_PICKUP", "승차 지점에 더 가까이 이동해 주세요.")

        now = await repo.clock(conn)
        pickup_at = (await repo.row(conn, "select pickup_at from proposals where proposal_id = %s", trip["final_proposal_id"]))["pickup_at"]
        deadline = max(pickup_at, now) + BOARDING_TIME
        await conn.execute("update trip_stops set arrived_at = %s, status = 'ARRIVED' where stop_id = %s", (now, stop["stop_id"]))
        await conn.execute("update trips set boarding_deadline_at = %s where trip_id = %s", (deadline, trip_id))
        await conn.execute("update reservations set status = 'OCCUPIED' where proposal_id = %s", (trip["final_proposal_id"],))
        await _note(conn, trip_id, "ARRIVED", now)
        data = {"trip_id": trip_id, "arrived_at": utc_z(now), "boarding_deadline_at": utc_z(deadline)}
        for call_id in trip["calls"]:
            await repo.emit(conn, "driver.arrived", "CALL", call_id, data, trip_id)
        await repo.emit(conn, "driver.arrived", "SHIFT", trip["shift_id"], data, trip_id)
        return {"trip_id": trip_id, "status": trip["status"], "arrived_at": data["arrived_at"], "state_version": await _version(conn, trip)}


async def start(driver_id: str, trip_id: str, body: StartIn) -> dict:
    async with db.connection() as conn, conn.transaction():
        trip = await _lock_trip(conn, driver_id, trip_id)
        if trip["status"] != "ASSIGNED" or trip["state_version"] != body.state_version:
            raise _state_changed()
        passengers = await _passengers(conn, trip_id)
        riders = _on_board(passengers)
        if any(p["status"] in WAITING for p in passengers):
            raise ApiError(409, "BOARDING_NOT_COMPLETED", "확인하지 않은 승객이 있습니다.")
        if not riders:
            raise ApiError(409, "NO_PASSENGER_BOARDED", "탑승한 승객이 없습니다.")
        riding = {p["call_id"] for p in riders}
        if any(p["participant_id"] == p["current_rep_id"] and p["status"] == "NO_SHOW" and p["call_id"] in riding for p in passengers):
            raise ApiError(409, "REPRESENTATIVE_NOT_CONFIRMED", "새 대표의 확인을 기다리고 있습니다.")

        await conn.execute("select 1 from reservations where proposal_id = %s for update", (trip["final_proposal_id"],))
        now = await repo.clock(conn)
        await conn.execute("update trips set status = 'IN_PROGRESS', started_at = %s where trip_id = %s", (now, trip_id))
        await conn.execute("update shifts set duty_status = 'ON_TRIP' where shift_id = %s", (trip["shift_id"],))
        await conn.execute("update reservations set status = 'RELEASED' where proposal_id = %s", (trip["final_proposal_id"],))
        await conn.execute(
            "insert into trip_segments (trip_id, from_stop_id, sequence, rider_count)"
            " select trip_id, stop_id, 1, %s from trip_stops where trip_id = %s and kind = 'PICKUP' order by sequence limit 1", (len(riders), trip_id))
        await _note(conn, trip_id, "STARTED", now)
        data = {"trip_id": trip_id, "status": "IN_PROGRESS", "started_at": utc_z(now)}
        for call_id in trip["calls"]:
            await repo.emit(conn, "trip.started", "CALL", call_id, data, trip_id)
        data |= {"duty_status": "ON_TRIP", "next_stop": _next_stop(riders)}
        await repo.emit(conn, "trip.started", "SHIFT", trip["shift_id"], data, trip_id)
        return {**data, "state_version": await _version(conn, trip)}
