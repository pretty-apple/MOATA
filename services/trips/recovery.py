from psycopg import AsyncConnection

from boarding.current import WAITING
from core.http import utc_z
from dispatch import repository as repo


async def read(conn: AsyncConnection, trip_id: str, call_id: str, participant_id: str) -> dict:
    found = await repo.row(
        conn, "select t.status, y.current_rep_id, array_agg(p.participant_id) filter (where p.status = 'NO_SHOW') as absent,"
              " array_agg(p.participant_id) filter (where p.status = 'BOARDED') as boarded,"
              " bool_or(p.status = any(%s)) as is_waiting, bool_and(p.status = 'NO_SHOW') as is_all_absent"
              " from trip_parties y join trips t using (trip_id) join trip_passengers p using (trip_party_id)"
              " where y.trip_id = %s and y.call_id = %s and y.left_at is null group by t.status, y.current_rep_id",
        list(WAITING), trip_id, call_id)
    is_absent = bool(found) and found["current_rep_id"] in (found["absent"] or []) and not found["is_all_absent"]
    return {"is_representative_absent": is_absent,
            "can_take_over": is_absent and found["status"] == "ASSIGNED" and not found["is_waiting"] and participant_id in (found["boarded"] or [])}


async def take_over(conn: AsyncConnection, trip_id: str, call_id: str, participant_id: str) -> dict:
    found = await repo.row(
        conn, "select y.trip_party_id, y.current_rep_id, t.shift_id, c.status from trip_parties y join trips t using (trip_id)"
              " join calls c using (call_id) where y.trip_id = %s and y.call_id = %s and y.left_at is null", trip_id, call_id)
    passengers = await repo.rows(
        conn, "select p.ride_id, p.participant_id, p.status, p.boarded_at from trip_passengers p join party_members using (participant_id)"
              " where p.trip_party_id = %s order by invite_seq", found["trip_party_id"])
    ride_id = next(p["ride_id"] for p in passengers if p["participant_id"] == participant_id)
    await conn.execute("update trip_parties set current_rep_id = %s where trip_party_id = %s", (participant_id, found["trip_party_id"]))
    await conn.execute("insert into trip_events (trip_id, ride_id, event_type, reason, actor, occurred_at)"
                       " values (%s, %s, 'REPRESENTATIVE_CHANGED', %s, 'CUSTOMER', clock_timestamp())", (trip_id, ride_id, found["current_rep_id"]))
    data = {"call_id": call_id, "call_status": found["status"], "passengers": [
        {"participant_id": p["participant_id"], "status": p["status"], "boarded_at": p["boarded_at"] and utc_z(p["boarded_at"])} for p in passengers]}
    for scope, scope_id in (("CALL", call_id), ("SHIFT", found["shift_id"])):
        await repo.emit(conn, "boarding.updated", scope, scope_id, data, trip_id, "REPRESENTATIVE_CHANGED", call_id, participant_id)
    version = await repo.row(conn, "select state_version from calls where call_id = %s", call_id)
    return {"representative_participant_id": participant_id, "state_version": version["state_version"]}
