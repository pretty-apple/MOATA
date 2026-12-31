from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from psycopg import AsyncConnection

from boarding.current import WAITING, call_not_found, current, invalid, lock
from boarding.passengers import board_passengers
from boarding.schemas import CheckInIn, ScanIn
from core.db import db
from core.http import ApiError, utc_z
from dispatch import cancel
from dispatch import repository as repo
from trips.service import ACCURACY_METERS, ARRIVAL_METERS

LOCATION_AGE, CLOCK_AHEAD = timedelta(seconds=15), timedelta(seconds=5)
PEOPLE = """select p.participant_id, p.ride_id, p.status, p.seat_no, p.boarded_at, k.arrived_at, m.phone_verified,
    y.call_id = %(call)s as is_my_party, m.member_id = %(member)s as is_me,
    case when y.call_id = %(call)s then m.name else left(m.name, 1) || '*' end as display_name
    from trip_parties y join trip_passengers p using (trip_party_id) join party_members a using (participant_id) join members m using (member_id)
    left join (check_in_members k join check_ins c using (checkin_id))
    on k.ride_id = p.ride_id and c.call_id = y.call_id and c.proposal_id = %(proposal)s and c.invalidated_at is null
    where y.trip_id = %(trip)s and y.left_at is null order by is_my_party desc, y.trip_party_id, a.invite_seq"""


def _not_ready() -> ApiError:
    return ApiError(409, "ASSIGNMENT_NOT_READY", "아직 배차가 확정되지 않았습니다.")


def _pickup_changed() -> ApiError:
    return ApiError(409, "PICKUP_CHANGED", "승차 지점이 바뀌었습니다. 새 지점에서 체크인해 주세요.")


async def _check_member(conn: AsyncConnection, member_id: str, call_id: str) -> None:
    call = await repo.row(
        conn, "select exists (select 1 from party_members m where m.party_id = c.party_id and member_id = %s and invite_status = 'ACCEPTED') as is_member"
              " from calls c where call_id = %s", member_id, call_id)
    if not call:
        raise call_not_found()
    if not call["is_member"]:
        raise ApiError(403, "NOT_CALL_MEMBER", "이 호출의 일행만 볼 수 있습니다.")


async def _find_trip(conn: AsyncConnection, call_id: str) -> Any:
    trip = await current(conn, call_id)
    if not trip:
        raise _not_ready()
    return trip


@asynccontextmanager
async def _reading(member_id: str, call_id: str) -> AsyncIterator[tuple[AsyncConnection, Any]]:
    async with db.connection() as conn, conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        await _check_member(conn, member_id, call_id)
        yield conn, await _find_trip(conn, call_id)


async def _people(conn: AsyncConnection, trip: Any, call_id: str, member_id: str) -> list[dict]:
    cur = await conn.execute(PEOPLE, {"call": call_id, "member": member_id, "proposal": trip.final_proposal_id, "trip": trip.trip_id})
    names = [c.name for c in cur.description]
    return [dict(zip(names, values)) for values in await cur.fetchall()]


async def _boarding(conn: AsyncConnection, trip: Any, call_id: str, member_id: str) -> dict:
    people = await _people(conn, trip, call_id, member_id)
    deadline = trip.is_arrived and (await repo.row(conn, "select boarding_deadline_at from trips where trip_id = %s", trip.trip_id))["boarding_deadline_at"]
    return {"call_id": call_id, "trip_id": trip.trip_id, "call_status": trip.call_status, "state_version": trip.call_version,
            "is_pin_checked": trip.pin_checked_at is not None, "boarding_deadline_at": utc_z(deadline) if deadline else None,
            "boarded_count": sum(p["status"] in ("BOARDED", "ALIGHTED") for p in people), "total_count": len(people),
            "passengers": [{"participant_id": p["participant_id"], "display_name": p["display_name"], "is_my_party": p["is_my_party"], "seat": p["seat_no"],
                            "status": "WAITING" if p["status"] in WAITING else p["status"], "arrived_at": p["arrived_at"] and utc_z(p["arrived_at"]),
                            "boarded_at": p["boarded_at"] and utc_z(p["boarded_at"])} for p in people]}


async def read_boarding(member_id: str, call_id: str) -> dict:
    async with _reading(member_id, call_id) as (conn, trip):
        return await _boarding(conn, trip, call_id, member_id)


async def scan_vehicle(member_id: str, call_id: str, body: ScanIn) -> dict:
    if not body.is_all_on_board:
        raise invalid()
    async with db.connection() as conn, conn.transaction():
        await _check_member(conn, member_id, call_id)
        await repo.lock(conn)
        await cancel.lock_trip(conn, call_id)
        await lock(conn, call_id)
        await _check_member(conn, member_id, call_id)
        trip = await _find_trip(conn, call_id)
        if (trip.trip_id, trip.final_proposal_id) != (body.trip_id, body.proposal_id):
            raise ApiError(409, "ASSIGNMENT_CHANGED", "배차 정보가 바뀌었습니다. 다시 확인해 주세요.")
        ours = [p for p in await _people(conn, trip, call_id, member_id) if p["is_my_party"]]
        me = next((p for p in ours if p["is_me"]), None)
        if not me or me["participant_id"] != trip.current_rep_id:
            raise ApiError(403, "NOT_REPRESENTATIVE", "일행의 대표만 탑승을 확인할 수 있습니다.")
        await _check_vehicle(conn, trip, body.vehicle_code)
        waiting = {p["participant_id"] for p in ours if p["status"] in WAITING}
        if waiting:
            if me["status"] == "NO_SHOW":
                raise ApiError(409, "REPRESENTATIVE_NOT_CONFIRMED", "대표가 미탑승으로 처리되었습니다. 기사에게 PIN을 알려 주세요.")
            await _check_place(conn, trip, body)
            await board_passengers(conn, trip, call_id, waiting, "CUSTOMER")
            trip = await _find_trip(conn, call_id)
        return await _boarding(conn, trip, call_id, member_id)


async def _check_vehicle(conn: AsyncConnection, trip: Any, code: str) -> None:
    vehicle = await repo.row(conn, "select v.boarding_code from shifts s join vehicles v using (vehicle_id) where s.shift_id = %s", trip.shift_id)
    if not vehicle or vehicle["boarding_code"] != code:
        raise ApiError(409, "VEHICLE_MISMATCH", "배정된 차량이 아닙니다. 차량 번호를 확인해 주세요.")


async def _check_place(conn: AsyncConnection, trip: Any, body: ScanIn) -> None:
    if not trip.is_arrived:
        raise ApiError(409, "DRIVER_NOT_ARRIVED", "기사가 아직 승차장에 도착하지 않았습니다.")
    age = await repo.clock(conn) - body.located_at
    if body.accuracy_meters > ACCURACY_METERS or not -CLOCK_AHEAD <= age <= LOCATION_AGE:
        raise ApiError(422, "LOCATION_INACCURATE", "현재 위치를 정확히 확인하지 못했습니다. 다시 시도해 주세요.")
    pickup = await repo.row(
        conn, "select st_distance(location, st_setsrid(st_makepoint(%s::float8, %s::float8), 4326)::geography) as meters"
              " from trip_stops where trip_id = %s and kind = 'PICKUP' order by sequence limit 1", body.lng, body.lat, trip.trip_id)
    if pickup["meters"] > ARRIVAL_METERS:
        raise ApiError(422, "TOO_FAR_FROM_PICKUP", "승차 지점에 더 가까이 이동해 주세요.")


async def read_info(member_id: str, call_id: str) -> dict:
    async with _reading(member_id, call_id) as (conn, trip):
        people = await _people(conn, trip, call_id, member_id)
        vehicle = await repo.row(
            conn, "select t.plate_shown as plate_number, v.model, v.taxi_type, v.color"
                  " from trips t join shifts s using (shift_id) join vehicles v using (vehicle_id) where t.trip_id = %s", trip.trip_id)
    return {"vehicle": vehicle, "passengers": [{"display_name": p["display_name"], "seat": p["seat_no"], "is_my_party": p["is_my_party"],
                                                "is_phone_verified": p["phone_verified"]} for p in people if not p["is_me"]]}


async def _check_ins(conn: AsyncConnection, trip: Any, call_id: str, member_id: str) -> dict:
    made = await repo.row(conn, "select checkin_id, checked_at from check_ins where call_id = %s and proposal_id = %s and invalidated_at is null",
                          call_id, trip.final_proposal_id)
    members = [{"participant_id": p["participant_id"], "arrived_at": p["arrived_at"] and utc_z(p["arrived_at"])}
               for p in await _people(conn, trip, call_id, member_id) if p["is_my_party"]]
    return {"check_in_id": made and made["checkin_id"], "call_id": call_id, "proposal_id": trip.final_proposal_id,
            "checked_at": made and utc_z(made["checked_at"]), "arrived_count": sum(m["arrived_at"] is not None for m in members),
            "total_count": len(members), "members": members}


async def read_check_ins(member_id: str, call_id: str) -> dict:
    async with _reading(member_id, call_id) as (conn, trip):
        return await _check_ins(conn, trip, call_id, member_id)


async def check_in(member_id: str, call_id: str, body: CheckInIn) -> dict:
    async with db.connection() as conn, conn.transaction():
        await _check_member(conn, member_id, call_id)
        await repo.lock(conn)
        seen = await _find_trip(conn, call_id)
        await conn.execute("select 1 from trips where trip_id = %s for update", (seen.trip_id,))
        calls = await repo.rows(conn, "select call_id from calls where call_id in"
                                      " (select call_id from trip_parties where trip_id = %s and left_at is null) order by call_id for update", seen.trip_id)
        await conn.execute("select 1 from party_members where member_id = %s and party_id = (select party_id from calls where call_id = %s) for share",
                           (member_id, call_id))
        await conn.execute("select 1 from shifts where shift_id = %s for update", (seen.shift_id,))
        await _check_member(conn, member_id, call_id)
        trip = await _find_trip(conn, call_id)
        if (trip.trip_id, trip.final_proposal_id) != (seen.trip_id, body.proposal_id):
            raise _pickup_changed()
        me = next((p for p in await _people(conn, trip, call_id, member_id) if p["is_me"]), None)
        if not me:
            raise _not_ready()
        if me["status"] in WAITING and not me["arrived_at"]:
            await _save(conn, trip, call_id, me, [c["call_id"] for c in calls])
        return await _check_ins(conn, trip, call_id, member_id)


async def _save(conn: AsyncConnection, trip: Any, call_id: str, me: dict, call_ids: list[str]) -> None:
    now, proposal_id = await repo.clock(conn), trip.final_proposal_id
    await conn.execute("insert into check_ins (call_id, proposal_id, checked_at) values (%s, %s, %s) on conflict (call_id, proposal_id) do nothing",
                       (call_id, proposal_id, now))
    made = await repo.row(conn, "select checkin_id from check_ins where call_id = %s and proposal_id = %s and invalidated_at is null", call_id, proposal_id)
    if not made:
        raise _pickup_changed()
    await conn.execute("insert into check_in_members (checkin_id, ride_id, arrived_at) values (%s, %s, %s)", (made["checkin_id"], me["ride_id"], now))
    await conn.execute("update trip_passengers set status = 'CHECKED_IN' where ride_id = %s and status = 'WAITING'", (me["ride_id"],))
    data = {"trip_id": trip.trip_id, "call_id": call_id, "participant_id": me["participant_id"], "arrived_at": utc_z(now)}
    same = (trip.trip_id, proposal_id, me["participant_id"])
    for target in call_ids:
        await repo.emit(conn, "passenger.checked_in", "CALL", target, data if target == call_id else {"trip_id": trip.trip_id}, *same)
    await repo.emit(conn, "passenger.checked_in", "SHIFT", trip.shift_id, data, *same)
