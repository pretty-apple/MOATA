from core.db import db
from core.http import utc_z
from dispatch.repository import row
from matching import repository as matching

CALL = f"""select c.call_id, c.mode, c.status, c.requested_at, {matching.WAIT_LIMIT_AT} as wait_limit_at, c.state_version, c.active_proposal_id, m.participant_id,
    c.origin_name, c.origin_address, st_y(c.origin::geometry) as origin_lat, st_x(c.origin::geometry) as origin_lng,
    m.dropoff_name, m.dropoff_address, st_y(m.dropoff::geometry) as dropoff_lat, st_x(m.dropoff::geometry) as dropoff_lng,
    coalesce(k.headcount, (select count(*) from party_members x where x.party_id = c.party_id and x.invite_status = 'ACCEPTED')) as headcount,
    clock_timestamp() as now
    from party_members m join calls c using (party_id) left join call_conditions k using (call_id)
    where m.member_id = %s and m.invite_status = 'ACCEPTED' and c.status in ('REQUESTED', 'PROVISIONAL', 'CONFIRMED', 'BOARDED')
    order by array_position(array['BOARDED', 'CONFIRMED', 'PROVISIONAL', 'REQUESTED'], c.status), c.requested_at desc, c.call_id limit 1"""
HELD = f"""select p.proposal_id, p.status, p.expires_at, {matching.DECISION} as decision
    from offer_parties o join proposals p using (proposal_id) where o.proposal_id = %s and o.call_id = %s"""
TRIP = """select t.trip_id, t.status, z.zone_id, z.name as zone_name, st_y(z.location::geometry) as lat, st_x(z.location::geometry) as lng,
    b.bay_id, b.bay_no, p.status as ride_status
    from trip_parties y join trips t using (trip_id)
    left join (reservations r join bays b using (bay_id) join zones z using (zone_id)) on r.proposal_id = t.final_proposal_id
    left join trip_passengers p on p.trip_party_id = y.trip_party_id and p.participant_id = %s
    where y.call_id = %s and y.left_at is null and t.status in ('ASSIGNED', 'IN_PROGRESS')"""


def _place(call: dict, kind: str) -> dict | None:
    if call[f"{kind}_lat"] is None:
        return None
    return {key: call[f"{kind}_{key}"] for key in ("name", "address", "lat", "lng")}


async def read_current(member_id: str) -> dict | None:
    async with db.connection() as conn, conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        call = await row(conn, CALL, member_id)
        if not call:
            return None
        if call["active_proposal_id"]:
            offer = await row(conn, HELD, call["active_proposal_id"], call["call_id"])
        else:
            latest = await matching.latest_proposal(conn, call["call_id"])
            offer = latest and latest._asdict()
        trip = await row(conn, TRIP, call["participant_id"], call["call_id"])
    is_waiting = offer and offer["status"] == "REP_PENDING" and offer["expires_at"] > call["now"]
    return {
        "call": {"call_id": call["call_id"], "mode": call["mode"], "status": call["status"], "origin": _place(call, "origin"),
                 "destination": _place(call, "dropoff"), "headcount": call["headcount"], "requested_at": utc_z(call["requested_at"]),
                 "wait_limit_at": call["wait_limit_at"] and utc_z(call["wait_limit_at"]), "state_version": call["state_version"]},
        "active_proposal": {"proposal_id": offer["proposal_id"], "status": offer["status"], "expires_at": utc_z(offer["expires_at"]),
                            "decision": offer["decision"]} if is_waiting else None,
        "trip": trip and {"trip_id": trip["trip_id"], "status": trip["status"]},
        "pickup": {"pickup_zone_id": trip["zone_id"], "name": trip["zone_name"], "bay_id": trip["bay_id"], "bay_name": f"{trip['bay_no']}번 칸",
                   "lat": trip["lat"], "lng": trip["lng"]} if trip and trip["bay_id"] else None,
        "my_ride": {"participant_id": call["participant_id"], "status": trip["ride_status"]} if trip and trip["ride_status"] else None,
        "my_share": None, "server_time": utc_z(call["now"])}
