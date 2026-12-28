from contextlib import asynccontextmanager

from psycopg import AsyncConnection

from core.pin import boarding_pin
from core.http import utc_z
from dispatch import repository as repo


class ViewError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@asynccontextmanager
async def _snapshot(conn: AsyncConnection):
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        yield


async def _is_blocked(conn: AsyncConnection, proposal_id: str, pickup_at, now) -> bool:
    found = await repo.row(
        conn, "select z.zone_id, z.status, b.status as bay_status, r.end_at from reservations r join bays b using (bay_id)"
        " join zones z on z.zone_id = b.zone_id where r.proposal_id = %s", proposal_id)
    if not found:
        return True
    place = {"zone_id": found["zone_id"], "status": found["status"], "bay": {"status": found["bay_status"]}}
    return await repo.find_block(conn, place, pickup_at, found["end_at"], now) is not None


async def driver_current(conn: AsyncConnection, driver_id: str, request_view, trip_view) -> dict:
    """request_view(conn, proposal_id, attempt_no)는 #91, trip_view(conn, driver_id, trip_id)는 #93의 표시를 준다."""
    async with _snapshot(conn):
        now = await repo.clock(conn)
        shift = await repo.row(conn, "select shift_id, duty_status, state_version from shifts where driver_id = %s and offline_at is null",
                               driver_id)
        trip = shift and await repo.row(
            conn, "select trip_id from trips where shift_id = %s and status in ('ASSIGNED', 'IN_PROGRESS')"
            " order by assigned_at desc, trip_id desc limit 1", shift["shift_id"])
        asked = shift and await repo.row(
            conn, "select q.proposal_id, q.attempt_no, q.expires_at, p.status, p.expires_at as hold_until, p.pickup_at"
            " from driver_requests q join proposals p using (proposal_id) where q.shift_id = %s and q.driver_id = %s"
            " and q.decision is null and q.closed_at is null order by q.requested_at desc limit 1", shift["shift_id"], driver_id)
        pending = None
        shown_request = asked and await request_view(conn, asked["proposal_id"], asked["attempt_no"])
        if shown_request:
            blocked = await _is_blocked(conn, asked["proposal_id"], asked["pickup_at"], now)
            is_held = await repo.row(conn, "select 1 from reservations where proposal_id = %s and status = 'HELD' and expires_at > %s", asked["proposal_id"], now)
            can = (bool(is_held) and shift["duty_status"] == "ONLINE" and not trip and not blocked and asked["status"] == "DRIVER_PENDING"
                   and now < asked["expires_at"] and now < asked["hold_until"])
            pending = {**shown_request,
                       "can_respond": can, "is_pickup_blocked": blocked}
        shown = None
        if trip:
            proposal = await repo.row(conn, "select p.proposal_id, p.pickup_at from trips t join proposals p on p.proposal_id ="
                                            " t.final_proposal_id where t.trip_id = %s", trip["trip_id"])
            shown = {**await trip_view(conn, driver_id, trip["trip_id"]),
                     "is_pickup_blocked": await _is_blocked(conn, proposal["proposal_id"], proposal["pickup_at"], now)}
    return {"shift_id": shift and shift["shift_id"], "duty_status": shift and shift["duty_status"],
            "state_version": shift and shift["state_version"], "server_time": utc_z(now), "pending_request": pending, "trip": shown}


async def assignment(conn: AsyncConnection, member_id: str, call_id: str, driver_eta_seconds: int | None = None) -> dict:
    async with _snapshot(conn):
        now = await repo.clock(conn)
        call = await repo.row(conn, "select party_id, status from calls where call_id = %s", call_id)
        if not call:
            raise ViewError("CALL_NOT_FOUND")
        if not await repo.row(conn, "select 1 from party_members where party_id = %s and member_id = %s and invite_status = 'ACCEPTED'",
                              call["party_id"], member_id):
            raise ViewError("NOT_CALL_MEMBER")
        found = call["status"] in ("CONFIRMED", "BOARDED") and await repo.row(
            conn, "select t.trip_id, t.status as trip_status, t.boarding_deadline_at, t.plate_shown, y.accepted_proposal_id, y.pin_ref,"
            " f.proposal_id, f.pickup_at, f.entrance, x.seat_no, d.name, v.model, v.color, z.name as zone_name, b.bay_id, b.bay_no"
            " from trip_parties y join trips t using (trip_id) join shifts s using (shift_id) join drivers d using (driver_id)"
            " join vehicles v on v.vehicle_id = s.vehicle_id join proposals f on f.proposal_id = t.final_proposal_id"
            " join reservations r on r.proposal_id = f.proposal_id join bays b on b.bay_id = r.bay_id join zones z on z.zone_id = b.zone_id"
            " join trip_passengers x on x.trip_party_id = y.trip_party_id and x.status not in ('NO_SHOW', 'ALIGHTED')"
            " join party_members m on m.participant_id = x.participant_id and m.party_id = %s and m.member_id = %s"
            " where y.call_id = %s and y.left_at is null and t.status in ('ASSIGNED', 'IN_PROGRESS')",
            call["party_id"], member_id, call_id)
        if not found:
            raise ViewError("ASSIGNMENT_NOT_READY")
        blocked = await _is_blocked(conn, found["proposal_id"], found["pickup_at"], now)
    deadline = found["boarding_deadline_at"]
    return {"call_id": call_id, "trip_id": found["trip_id"], "proposal_id": found["accepted_proposal_id"],
            "trip_status": found["trip_status"],
            "driver": {"display_name": found["name"][0] + "*" if len(found["name"]) > 1 else "*", "rating": None},
            "vehicle": {"plate_number": found["plate_shown"], "model": found["model"], "color": found["color"]},
            "seat_no": found["seat_no"], "pickup": {"name": found["zone_name"], "bay_id": found["bay_id"], "bay_name": f"{found['bay_no']}번 칸",
                                        "entrance_name": found["entrance"]},
            "pickup_at": utc_z(found["pickup_at"]), "boarding_deadline_at": deadline and utc_z(deadline), "leave_at": None,
            "driver_eta_seconds": driver_eta_seconds, "party_pin": boarding_pin(found["pin_ref"]), "is_pickup_blocked": blocked}
