from typing import Any

from psycopg import AsyncConnection

from boarding.current import WAITING, driver_trip, invalid, lock
from boarding.schemas import BoardingIn, NoShowIn
from core.db import db
from core.http import ApiError, utc_z
from core.outbox import add_event
from core.pin import boarding_pin
from core.redis import r
from dispatch import cancel
from dispatch import repository as repo

MAX_TRIES, BLOCK_SECONDS = 10, 300


async def _check_pin(trip: Any, pin: str | None) -> None:
    if trip.pin_checked_at and pin is None:
        return
    key = f"pin:tries:{trip.trip_party_id}"
    if int(await r.get(key) or 0) >= MAX_TRIES:
        raise ApiError(429, "PIN_ATTEMPTS_EXCEEDED", "PIN을 10번 틀렸습니다. 5분 뒤에 다시 시도해 주세요.")
    if pin == boarding_pin(trip.pin_ref):
        return
    if pin is not None:
        async with r.pipeline() as p:
            await p.incr(key).expire(key, BLOCK_SECONDS).execute()
    raise ApiError(409, "PIN_MISMATCH", "PIN이 일치하지 않습니다. 차량과 승객을 확인해 주세요.")


async def _passengers(conn: AsyncConnection, trip_party_id: str) -> list[dict]:
    rows = await (await conn.execute(
        "select participant_id, tp.status, tp.boarded_at from trip_passengers tp join party_members using (participant_id)"
        " where trip_party_id = %s order by invite_seq", (trip_party_id,))).fetchall()
    return [{"participant_id": p, "status": status, "boarded_at": at and utc_z(at)} for p, status, at in rows]


def _needs_representative(trip: Any, passengers: list[dict]) -> bool:
    absent = {p["participant_id"] for p in passengers if p["status"] == "NO_SHOW"}
    return trip.current_rep_id in absent and len(absent) < len(passengers)


async def read_boarding(driver_id: str, call_id: str) -> dict:
    async with db.connection() as conn:
        trip = await driver_trip(conn, driver_id, call_id)
        passengers = await _passengers(conn, trip.trip_party_id)
    return {"call_id": call_id, "trip_id": trip.trip_id, "call_status": trip.call_status, "passengers": passengers,
            "is_pin_checked": trip.pin_checked_at is not None, "is_representative_change_required": _needs_representative(trip, passengers)}


async def _locked_trip(conn: AsyncConnection, driver_id: str, call_id: str, trip_id: str) -> Any:
    await repo.lock(conn)
    await cancel.lock_trip(conn, call_id)
    await lock(conn, call_id)
    if await _is_all_absent(conn, driver_id, call_id, trip_id):
        raise _already_processed()
    trip = await driver_trip(conn, driver_id, call_id)
    if trip.trip_id != trip_id:
        raise ApiError(403, "NOT_ASSIGNED_DRIVER", "배정된 기사만 할 수 있습니다.")
    return trip


async def _is_all_absent(conn: AsyncConnection, driver_id: str, call_id: str, trip_id: str) -> bool:
    """모두 타지 않아 이미 끝낸 이 기사의 운행인지. 다시 보낸 처리를 남의 운행으로 답하지 않는다."""
    return await repo.row(
        conn, "select 1 from trips t join shifts s using (shift_id) join trip_parties y using (trip_id) join calls c using (call_id)"
              " where t.trip_id = %s and s.driver_id = %s and c.call_id = %s and y.left_at is null and c.status = 'NO_SHOW'"
              " and t.status = 'CANCELED' and t.cancel_reason = 'ALL_NO_SHOW'", trip_id, driver_id, call_id) is not None


def _already_processed() -> ApiError:
    return ApiError(409, "PASSENGER_ALREADY_PROCESSED", "이미 처리한 승객입니다.")


async def _check_waiting(conn: AsyncConnection, trip: Any, ids: set[str]) -> None:
    status = {p["participant_id"]: p["status"] for p in await _passengers(conn, trip.trip_party_id)}
    if not ids <= status.keys():
        raise invalid()
    if any(status[i] not in WAITING for i in ids):
        raise _already_processed()


async def _process(conn: AsyncConnection, trip: Any, call_id: str, ids: set[str], status: str, actor: str, reason: str | None = None) -> dict:
    await conn.execute(
        "with done as (update trip_passengers set status = %(status)s, boarded_at = case when %(status)s = 'BOARDED' then clock_timestamp() end"
        " where trip_party_id = %(party)s and participant_id = any(%(ids)s) returning ride_id)"
        " insert into trip_events (trip_id, ride_id, event_type, reason, actor, occurred_at)"
        " select %(trip)s, ride_id, %(status)s, %(reason)s, %(actor)s, clock_timestamp() from done",
        {"status": status, "party": trip.trip_party_id, "ids": list(ids), "trip": trip.trip_id, "reason": reason, "actor": actor})
    passengers = await _passengers(conn, trip.trip_party_id)
    call_status = trip.call_status
    if status == "BOARDED" or all(p["status"] == "NO_SHOW" for p in passengers):
        call_status = status
    call_version = (await (await conn.execute(
        "update calls set status = %s, state_version = state_version + 1 where call_id = %s returning state_version", (call_status, call_id))).fetchone())[0]
    shift_version = (await (await conn.execute(
        "update shifts set state_version = state_version + 1 where shift_id = %s returning state_version", (trip.shift_id,))).fetchone())[0]
    if call_status != trip.call_status:
        await conn.execute("insert into call_events (call_id, before_status, after_status, actor) values (%s, %s, %s, %s)",
                           (call_id, trip.call_status, call_status, actor))
    data = {"call_id": call_id, "call_status": call_status, "passengers": passengers}
    await add_event(conn, "boarding.updated", "CALL", call_id, data, call_version)
    await add_event(conn, "boarding.updated", "SHIFT", trip.shift_id, data, shift_version)
    return {**data, "state_version": call_version}


async def board_passengers(conn: AsyncConnection, trip: Any, call_id: str, ids: set[str], actor: str) -> dict:
    await conn.execute("update trip_parties set pin_checked_at = coalesce(pin_checked_at, clock_timestamp()) where trip_party_id = %s",
                       (trip.trip_party_id,))
    return await _process(conn, trip, call_id, ids, "BOARDED", actor)


async def board(driver_id: str, call_id: str, body: BoardingIn) -> dict:
    ids = set(body.participant_ids)
    async with db.connection() as conn, conn.transaction():
        trip = await _locked_trip(conn, driver_id, call_id, body.trip_id)
        if not trip.is_arrived:
            raise ApiError(409, "DRIVER_NOT_ARRIVED", "승차장 도착을 먼저 처리해 주세요.")
        await _check_pin(trip, body.pin)
        await _check_waiting(conn, trip, ids)
        return {**await board_passengers(conn, trip, call_id, ids, "DRIVER"), "is_pin_checked": True}


async def mark_no_show(driver_id: str, call_id: str, body: NoShowIn) -> dict:
    ids = set(body.participant_ids)
    async with db.connection() as conn, conn.transaction():
        trip = await _locked_trip(conn, driver_id, call_id, body.trip_id)
        if not trip.is_arrived:
            raise ApiError(409, "DRIVER_NOT_ARRIVED", "승차장 도착을 먼저 처리해 주세요.")
        await _check_waiting(conn, trip, ids)
        if not trip.is_deadline_passed:
            raise ApiError(409, "BOARDING_DEADLINE_NOT_PASSED", "승차 마감까지 기다려 주세요.")
        await repo.lock_drivers(conn, [trip.shift_id])  # 운행이 끝나면 기사도 본다. 근무를 바꾼 뒤에 기사를 잠그면 순서가 뒤집힌다
        data = await _process(conn, trip, call_id, ids, "NO_SHOW", "DRIVER", "CONTACT_ATTEMPTED" if body.is_contact_attempted else None)
        if data["call_status"] == "NO_SHOW" and await cancel.end_absent_trip(conn, trip.trip_id):
            data["state_version"] = (await repo.row(conn, "select state_version from calls where call_id = %s", call_id))["state_version"]
        return {**data, "passengers": [{"participant_id": p["participant_id"], "status": p["status"]}
                                       for p in data["passengers"] if p["participant_id"] in ids],
                "is_representative_change_required": _needs_representative(trip, data["passengers"])}
