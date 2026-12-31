from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import namedtuple_row

from core.http import ApiError

WAITING = ("WAITING", "CHECKED_IN", "PIN_VERIFIED", "RECHECK")


def call_not_found() -> ApiError:
    return ApiError(404, "CALL_NOT_FOUND", "호출을 찾을 수 없습니다.")


def invalid() -> ApiError:
    return ApiError(400, "INVALID_REQUEST", "유효하지 않은 요청입니다.")


async def lock(conn: AsyncConnection, call_id: str) -> None:
    active, locked = "select trip_id from trip_parties where call_id = %s and left_at is null", None
    while (trip := await (await conn.execute(active, (call_id,))).fetchone()) != locked:
        if trip:
            await conn.execute("select 1 from trips where trip_id = %s for update", trip)
        locked = trip
    await conn.execute("select 1 from calls where call_id = %s for update", (call_id,))


async def current(conn: AsyncConnection, call_id: str) -> Any | None:
    cur = conn.cursor(row_factory=namedtuple_row)
    await cur.execute(
        "select t.trip_id, t.shift_id, s.driver_id, t.final_proposal_id, p.trip_party_id, p.pin_ref, p.pin_checked_at, p.current_rep_id,"
        " coalesce(t.boarding_deadline_at <= clock_timestamp(), false) as is_deadline_passed,"
        " exists (select 1 from trip_stops where trip_id = t.trip_id and kind = 'PICKUP' and arrived_at is not null) as is_arrived,"
        " c.status as call_status, c.state_version as call_version"
        " from trip_parties p join trips t using (trip_id) join shifts s using (shift_id) join calls c using (call_id)"
        " where p.call_id = %s and p.left_at is null and t.status in ('ASSIGNED', 'IN_PROGRESS')"
        " and c.status in ('CONFIRMED', 'BOARDED', 'NO_SHOW')", (call_id,))
    return await cur.fetchone()


async def driver_trip(conn: AsyncConnection, driver_id: str, call_id: str) -> Any:
    if not await (await conn.execute("select 1 from calls where call_id = %s", (call_id,))).fetchone():
        raise call_not_found()
    trip = await current(conn, call_id)
    if not trip or trip.driver_id != driver_id:
        raise ApiError(403, "NOT_ASSIGNED_DRIVER", "배정된 기사만 할 수 있습니다.")
    return trip
