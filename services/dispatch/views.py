from contextlib import asynccontextmanager
from datetime import timedelta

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


async def assignment(conn: AsyncConnection, member_id: str, call_id: str) -> dict:
    async with _snapshot(conn):
        now = await repo.clock(conn)
        call = await repo.row(conn, "select party_id, status, state_version from calls where call_id = %s", call_id)
        if not call:
            raise ViewError("CALL_NOT_FOUND")
        if not await repo.row(conn, "select 1 from party_members where party_id = %s and member_id = %s and invite_status = 'ACCEPTED'",
                              call["party_id"], member_id):
            raise ViewError("NOT_CALL_MEMBER")
        found = call["status"] in ("CONFIRMED", "BOARDED") and await repo.row(
            conn, "select t.trip_id, t.status as trip_status, t.boarding_deadline_at, t.plate_shown, y.accepted_proposal_id, y.pin_ref,"
            " f.proposal_id, f.pickup_at, f.entrance, x.seat_no, d.name, v.model, v.color, v.taxi_type, z.zone_id, z.name as zone_name, b.bay_id, b.bay_no,"
            " st_y(z.location::geometry) as lat, st_x(z.location::geometry) as lng,"
            " (select round(avg(w.rating), 1)::float from reviews w join trip_passengers using (ride_id) join trip_parties using (trip_party_id)"
            " join trips using (trip_id) join shifts o using (shift_id) where o.driver_id = d.driver_id) as rating,"
            " (select (c.snapshot -> 'calls' -> y.call_id ->> 'walk_seconds')::int from dispatch_context c"
            " join calls k on k.call_id = y.call_id and k.scheduled_at is not null"
            " where c.proposal_id = f.proposal_id and c.zone_id = z.zone_id) as walk_seconds"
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
        stops = await repo.rows(
            conn, "select distinct s.sequence, s.name, s.eta from trip_passengers x join trip_parties y using (trip_party_id)"
            " join trip_stops s on s.stop_id = x.dropoff_stop_id where y.trip_id = %s and y.call_id = %s and y.left_at is null"
            " and x.status <> 'NO_SHOW' order by s.sequence", found["trip_id"], call_id)
    deadline, walk = found["boarding_deadline_at"], found["walk_seconds"]
    return {"call_id": call_id, "trip_id": found["trip_id"], "proposal_id": found["accepted_proposal_id"],
            "call_status": call["status"], "state_version": call["state_version"], "trip_status": found["trip_status"],
            "stops": [{"sequence": s["sequence"], "name": s["name"], "eta": s["eta"] and utc_z(s["eta"])} for s in stops],
            "driver": {"display_name": found["name"][0] + "*" if len(found["name"]) > 1 else "*", "rating": found["rating"]},
            "vehicle": {"plate_number": found["plate_shown"], "model": found["model"], "taxi_type": found["taxi_type"], "color": found["color"]},
            "seat_no": found["seat_no"], "pickup": {"pickup_zone_id": found["zone_id"], "name": found["zone_name"], "bay_id": found["bay_id"], "bay_name": f"{found['bay_no']}번 칸",
                                        "entrance_name": found["entrance"], "lat": found["lat"], "lng": found["lng"]},
            "pickup_at": utc_z(found["pickup_at"]), "boarding_deadline_at": deadline and utc_z(deadline),
            "leave_at": None if walk is None else utc_z(found["pickup_at"] - timedelta(seconds=walk)),
            "driver_eta_seconds": None, "party_pin": boarding_pin(found["pin_ref"]), "is_pickup_blocked": blocked}


async def trip_view(conn: AsyncConnection, driver_id: str, trip_id: str) -> dict:
    """D5의 배정된 운행. 기사 앱이 읽는 모양이라 #93 운행 상세와 다르다."""
    found = await repo.row(
        conn, "select t.status, s.state_version, t.final_proposal_id, t.boarding_deadline_at, p.pickup_at, p.entrance, z.zone_id, z.name, b.bay_id, b.bay_no,"
        " st_y(z.location::geometry) as lat, st_x(z.location::geometry) as lng from trips t join shifts s using (shift_id)"
        " join proposals p on p.proposal_id = t.final_proposal_id join reservations r on r.proposal_id = p.proposal_id"
        " join bays b on b.bay_id = r.bay_id join zones z on z.zone_id = b.zone_id where t.trip_id = %s and s.driver_id = %s",
        trip_id, driver_id)
    riders = await repo.rows(
        conn, "select y.call_id, c.status as call_status, x.participant_id, x.status, x.pickup_stop_id, x.dropoff_stop_id,"
        " case when c.mode = 'SOLO' then coalesce(k.headcount, 1) else 1 end as seats"  # 단독은 대표 한 명만 저장한다
        " from trip_passengers x join trip_parties y using (trip_party_id) join calls c using (call_id)"
        " left join call_conditions k using (call_id)"
        " where y.trip_id = %s and y.left_at is null and x.status <> 'NO_SHOW' order by y.call_id, x.participant_id", trip_id)
    stops = await repo.rows(conn, "select stop_id, sequence, kind, name, eta, arrived_at from trip_stops where trip_id = %s order by sequence",
                            trip_id)
    parties = {}
    for r in riders:
        party = parties.setdefault(r["call_id"], {"call_id": r["call_id"], "call_status": r["call_status"], "passenger_count": 0, "passengers": []})
        party["passenger_count"] += r["seats"]
        party["passengers"].append({"participant_id": r["participant_id"], "status": r["status"]})
    shown = []
    for stop in stops:
        ids = [r["participant_id"] for r in riders if stop["stop_id"] in (r["pickup_stop_id"], r["dropoff_stop_id"])]
        eta = stop["eta"] or (found["pickup_at"] if stop["kind"] == "PICKUP" else None)
        if ids:
            shown.append({"sequence": stop["sequence"], "kind": stop["kind"], "name": stop["name"] if stop["kind"] == "PICKUP" else "하차 지점", "eta": eta and utc_z(eta),
                          "arrived_at": stop["arrived_at"] and utc_z(stop["arrived_at"]), "participant_ids": ids})
    deadline = found["boarding_deadline_at"]
    return {"trip_id": trip_id, "proposal_id": found["final_proposal_id"], "trip_status": found["status"],
            "state_version": found["state_version"],  # D8·D9와 같은 근무 순번. 앱의 취소 버튼이 비교한다
            "pickup": {"pickup_zone_id": found["zone_id"], "name": found["name"], "bay_id": found["bay_id"], "bay_name": f"{found['bay_no']}번 칸",
                       "lat": found["lat"], "lng": found["lng"]},
            "pickup_at": utc_z(found["pickup_at"]), "boarding_deadline_at": deadline and utc_z(deadline),
            "entrance_name": found["entrance"], "parties": list(parties.values()), "stops": shown}
