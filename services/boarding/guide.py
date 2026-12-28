from boarding.current import call_not_found, current
from boarding.schemas import GuideQuery
from core.db import db
from core.http import ApiError
from drivers import files

WALK_METERS_PER_SECOND = 1.2


async def read_guide(member_id: str, call_id: str, here: GuideQuery) -> dict:
    async with db.connection() as conn:
        call = await (await conn.execute(
            "select exists (select 1 from party_members m where m.party_id = c.party_id and member_id = %s and invite_status = 'ACCEPTED')"
            " from calls c where call_id = %s", (member_id, call_id))).fetchone()
        if not call:
            raise call_not_found()
        if not call[0]:
            raise ApiError(403, "NOT_CALL_MEMBER", "이 호출의 일행만 볼 수 있습니다.")
        trip = await current(conn, call_id)
        row = trip and await (await conn.execute(
            "select z.zone_id, z.name, b.bay_id, b.bay_no, st_y(z.location::geometry), st_x(z.location::geometry), z.sign_text,"
            " st_distance(z.location, st_setsrid(st_makepoint(%s::float8, %s::float8), 4326)::geography), t.plate_shown, v.model, v.taxi_type, v.color, d.name,"
            " (select p.storage_ref from documents p join applications a using (application_id) where p.driver_id = d.driver_id"
            " and p.kind = 'DRIVER_PHOTO' and a.status = 'APPROVED' order by a.reviewed_at desc limit 1)"
            " from trips t join reservations r on r.proposal_id = t.final_proposal_id join bays b using (bay_id) join zones z using (zone_id)"
            " join shifts s using (shift_id) join vehicles v using (vehicle_id) join drivers d on d.driver_id = s.driver_id where t.trip_id = %s"
            " and not exists (select 1 from trip_passengers join party_members using (participant_id)"
            " where trip_party_id = %s and member_id = %s and status in ('ALIGHTED', 'NO_SHOW'))",
            (here.lng, here.lat, trip.trip_id, trip.trip_party_id, member_id))).fetchone()
    if not row or trip.call_status == "NO_SHOW":
        raise ApiError(409, "ASSIGNMENT_NOT_READY", "아직 배차가 확정되지 않았습니다.")
    return {"pickup": {"pickup_zone_id": row[0], "name": row[1], "bay_id": row[2], "bay_name": f"{row[3]}번 칸", "lat": row[4], "lng": row[5]},
            "sign_text": row[6], "walk_seconds": None if row[7] is None else round(row[7] / WALK_METERS_PER_SECOND), "walk_polyline": None,
            "vehicle": {"plate_number": row[8], "model": row[9], "taxi_type": row[10], "color": row[11]},
            "driver": {"name": row[12], "photo_url": row[13] and await files.link(row[13])},
            "vehicle_location": None, "is_path_blocked": False}
