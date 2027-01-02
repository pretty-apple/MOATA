import logging
import math
from datetime import timedelta

from psycopg import AsyncConnection

from boarding.current import call_not_found, current
from boarding.schemas import GuideQuery
from core.db import db
from core.http import ApiError, utc_z
from dispatch import repository as repo
from drivers import files
from navigation.walking import find_walk_route

log = logging.getLogger("uvicorn.error")

WALK_METERS_PER_SECOND = 1.2
LOCATION_DELAY = timedelta(seconds=15)  # 승객 앱이 위치를 늦었다고 보는 기준과 같다


async def read_guide(member_id: str, call_id: str, here: GuideQuery) -> dict:
    found = await _read(member_id, call_id, here)
    route = None
    if here.lat is not None and not found["blocked"]:
        route = await _walk({"lat": here.lat, "lng": here.lng}, {"lat": found["lat"], "lng": found["lng"]})
    photo = found["photo"] and await files.link(found["photo"])
    # 밖에 묻는 동안 취소·재배정·권한·통제가 바뀔 수 있어 다시 읽고 지금 값만 낸다
    now = await _read(member_id, call_id, here)
    if any(now[k] != found[k] for k in ("trip_id", "final_proposal_id", "shift_id", "bay_id", "photo")):
        raise _not_ready()
    blocked = now["blocked"]
    if blocked or any(now[k] != found[k] for k in ("zone_id", "lat", "lng")):
        route = None  # 지점이 옮겨졌으면 이전 지점까지의 경로다
    estimate = None if blocked or now["meters"] is None else round(now["meters"] / WALK_METERS_PER_SECOND)
    return {"pickup": {"pickup_zone_id": now["zone_id"], "name": now["name"], "bay_id": now["bay_id"], "bay_name": f"{now['bay_no']}번 칸",
                       "lat": now["lat"], "lng": now["lng"]},
            "sign_text": now["sign_text"], "walk_seconds": route["walk_seconds"] if route else estimate,
            "walk_polyline": route and route["polyline"], "crossing": route and route["crossing"],
            "vehicle": {"plate_number": now["plate_shown"], "model": now["model"], "taxi_type": now["taxi_type"], "color": now["color"]},
            "driver": {"name": now["driver_name"], "photo_url": photo},
            "vehicle_location": now["location"], "is_path_blocked": blocked}


def _not_ready() -> ApiError:
    return ApiError(409, "ASSIGNMENT_NOT_READY", "아직 배차가 확정되지 않았습니다.")


async def _walk(here: dict, pickup: dict) -> dict | None:
    try:
        route = await find_walk_route(here, pickup)
        if not route or not route.get("polyline"):  # 계산하지 못했거나 걸어갈 길이 없음
            return None
        line = [{"lat": p["lat"], "lng": p["lng"]} for p in route["polyline"]]
        seconds = route["walk_seconds"]
        is_line = len(line) > 1 and all(math.isfinite(p["lat"]) and math.isfinite(p["lng"]) and abs(p["lat"]) <= 90 and abs(p["lng"]) <= 180 for p in line)
        if not is_line or type(seconds) is not int or seconds < 0:
            return None
        from fares.quotes import encode_polyline  # fares.quotes가 이 모듈을 가져와 위에서는 못 부른다
        return {"polyline": encode_polyline([(p["lat"], p["lng"]) for p in line]), "walk_seconds": seconds,
                "crossing": _check_crossing(route.get("crossing"))}
    except Exception as e:  # 오류 글에 좌표가 들 수 있어 종류만 남긴다
        log.warning("도보 경로를 받지 못함: %s", type(e).__name__)
        return None


def _check_crossing(found: dict | None) -> dict | None:
    if not isinstance(found, dict):
        return None
    lat, lng, meters = (found.get(k) for k in ("lat", "lng", "meters"))
    is_place = all(type(number) in (int, float) and -limit <= number <= limit for number, limit in ((lat, 90), (lng, 180)))
    return {"lat": lat, "lng": lng, "meters": meters} if is_place and type(meters) is int and meters >= 0 else None


async def _read(member_id: str, call_id: str, here: GuideQuery) -> dict:
    """권한, 배정, 통제, 차량 위치를 한 시점에서 읽는다."""
    async with db.connection() as conn, conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        call = await repo.row(
            conn, "select exists (select 1 from party_members m where m.party_id = c.party_id and member_id = %s and invite_status = 'ACCEPTED')"
            " as is_member from calls c where call_id = %s", member_id, call_id)
        if not call:
            raise call_not_found()
        if not call["is_member"]:
            raise ApiError(403, "NOT_CALL_MEMBER", "이 호출의 일행만 볼 수 있습니다.")
        trip = await current(conn, call_id)
        row = trip and await repo.row(
            conn, "select z.zone_id, z.name, z.status as zone_status, b.bay_id, b.bay_no, b.status as bay_status, f.pickup_at, r.end_at,"
            " st_y(z.location::geometry) as lat, st_x(z.location::geometry) as lng, z.sign_text,"
            " st_distance(z.location, st_setsrid(st_makepoint(%s::float8, %s::float8), 4326)::geography) as meters,"
            " t.plate_shown, v.model, v.taxi_type, v.color, d.name as driver_name,"
            " (select p.storage_ref from documents p join applications a using (application_id) where p.driver_id = d.driver_id"
            " and p.kind = 'DRIVER_PHOTO' and a.status = 'APPROVED' order by a.reviewed_at desc limit 1) as photo"
            " from trips t join proposals f on f.proposal_id = t.final_proposal_id join reservations r on r.proposal_id = t.final_proposal_id"
            " join bays b using (bay_id) join zones z using (zone_id)"
            " join shifts s on s.shift_id = t.shift_id join vehicles v using (vehicle_id) join drivers d on d.driver_id = s.driver_id where t.trip_id = %s"
            # 출발하면 칸을 풀어 RELEASED가 된다. 그 전에는 확정된 칸이어야 한다
            " and f.status = 'CONFIRMED' and (r.status in ('RESERVED', 'OCCUPIED') or t.status = 'IN_PROGRESS' and r.status = 'RELEASED')"
            " and exists (select 1 from trip_passengers x join party_members m using (participant_id)"
            " join trip_parties y on y.trip_party_id = x.trip_party_id join calls c on c.call_id = y.call_id and c.party_id = m.party_id"
            " where x.trip_party_id = %s and m.member_id = %s and m.invite_status = 'ACCEPTED' and x.status not in ('ALIGHTED', 'NO_SHOW'))",
            here.lng, here.lat, trip.trip_id, trip.trip_party_id, member_id)
        if not row or trip.call_status == "NO_SHOW":
            raise _not_ready()
        place = {"zone_id": row["zone_id"], "status": row["zone_status"], "bay": {"status": row["bay_status"]}}
        server_now = await repo.clock(conn)
        row["blocked"] = bool(await repo.find_block(conn, place, row["pickup_at"], row["end_at"], server_now))
        row["location"] = await _locate(conn, trip.shift_id, server_now)
        return {**row, "trip_id": trip.trip_id, "final_proposal_id": trip.final_proposal_id, "shift_id": trip.shift_id}


async def _locate(conn: AsyncConnection, shift_id: str, now) -> dict | None:
    """#353이 알리는 것과 같은 근무의 마지막 측정. 받은 적이 없으면 None."""
    found = await repo.row(
        conn, "select l.recorded_at, st_y(l.position::geometry) as lat, st_x(l.position::geometry) as lng"
        " from dispatch_presence l join shifts s using (shift_id)"
        " where l.shift_id = %s and s.offline_at is null and s.duty_status in ('ASSIGNED', 'ON_TRIP')", shift_id)
    return found and {**found, "recorded_at": utc_z(found["recorded_at"]), "is_delayed": now - found["recorded_at"] > LOCATION_DELAY}
