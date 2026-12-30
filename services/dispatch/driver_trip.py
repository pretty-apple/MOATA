"""배정된 기사 본인의 운행 조회. 현재 근무 여부와 무관하게 해당 운행의 근무 소유자로 확인한다."""
from collections import defaultdict

from fastapi import APIRouter, Request
from psycopg import AsyncConnection

from core.auth import Driver
from core.db import db
from core.http import ApiError, ok, utc_z
from dispatch import repository as repo
from dispatch import via

router = APIRouter(prefix="/api/v1/driver")


async def _riders(conn: AsyncConnection, trip_id: str) -> list[dict]:
    return await repo.rows(
        conn, """select y.call_id, p.participant_id, p.status, p.alighted_at, p.pickup_stop_id, p.dropoff_stop_id,
                     case when length(m.name) > 1 then left(m.name, 1) || '*' else '*' end as display_name,
                     -- 단독은 대표 한 명만 저장하므로 신청 인원으로 센다
                     case when c.mode = 'SOLO' then coalesce(k.headcount, 1) else 1 end as seats
                 from trip_parties y join trip_passengers p using (trip_party_id)
                 join calls c on c.call_id = y.call_id left join call_conditions k on k.call_id = y.call_id
                 join party_members u on u.party_id = c.party_id and u.participant_id = p.participant_id
                 left join members m on m.member_id = u.member_id
                 where y.trip_id = %s and y.left_at is null and p.status <> 'NO_SHOW'
                 order by y.call_id, p.participant_id""", trip_id)


async def _stops(conn: AsyncConnection, trip: dict, riders: list[dict]) -> list[dict]:
    by_stop = defaultdict(list)
    for r in riders:
        passenger = {k: r[k] for k in ("participant_id", "call_id", "display_name", "status")}
        passenger["alighted_at"] = r["alighted_at"] and utc_z(r["alighted_at"])
        by_stop[r["pickup_stop_id"]].append(passenger)
        by_stop[r["dropoff_stop_id"]].append(passenger)

    stops = await repo.rows(
        conn, """select stop_id, sequence, kind, name, st_y(location::geometry) as lat,
                        st_x(location::geometry) as lng, eta
                 from trip_stops where trip_id = %s order by sequence""", trip["trip_id"])
    result = []
    for stop in stops:
        passengers = by_stop[stop["stop_id"]]
        if stop["kind"] == "DROPOFF" and not passengers:
            continue  # 이탈한 승객의 목적지를 숨기되 뒤 정차의 sequence는 바꾸지 않는다.
        eta = stop.pop("eta")
        if stop["kind"] == "PICKUP" and eta is None:
            eta = trip["pickup_at"]
        result.append({**stop, "arrive_at": utc_z(eta) if eta else None, "passengers": passengers})
    return result


async def _read(conn: AsyncConnection, driver_id: str, trip_id: str) -> dict:
    trip = await repo.row(
        conn, """select t.trip_id, t.status, t.boarding_deadline_at, t.started_at, t.cancel_reason, t.ended_at,
                        s.driver_id, s.state_version, p.entrance, p.pickup_at, p.proposal_id,
                        x.snapshot->'quote'->'estimated_income_krw' as estimated_income_krw,
                        (select max(meter_total) from trip_stops where trip_id = t.trip_id) as meter_total_krw
                 from trips t join shifts s using (shift_id)
                 join proposals p on p.proposal_id = t.final_proposal_id
                 left join dispatch_context x on x.proposal_id = t.final_proposal_id
                 where t.trip_id = %s""", trip_id)
    if not trip:
        raise ApiError(404, "TRIP_NOT_FOUND", "운행을 찾을 수 없습니다.")
    if trip["driver_id"] != driver_id:
        raise ApiError(403, "NOT_ASSIGNED_DRIVER", "본인 운행만 볼 수 있습니다.")

    canceled = trip["status"] == "CANCELED"
    pickup, riders, stops, stopover = None, [], [], None
    if not canceled:
        pickup = await repo.row(
            conn, """select z.zone_id as pickup_zone_id, z.name, b.bay_id, b.bay_no || '번 칸' as bay_name,
                            st_y(z.location::geometry) as lat, st_x(z.location::geometry) as lng
                     from reservations r join bays b using (bay_id) join zones z using (zone_id)
                     where r.proposal_id = %s""", trip["proposal_id"])
        riders = await _riders(conn, trip_id)
        stops = await _stops(conn, trip, riders)
        stopover = await via.of_trip(conn, trip_id)
    else:  # 취소된 운행은 이력으로만 보인다. 사유와 시각 말고는 주지 않는다
        trip |= dict.fromkeys(("entrance", "pickup_at", "boarding_deadline_at", "started_at", "estimated_income_krw", "meter_total_krw"))
    return {
        "trip_id": trip_id, "status": trip["status"], "state_version": trip["state_version"],
        "pickup": pickup, "entrance_name": trip["entrance"], "pickup_at": trip["pickup_at"] and utc_z(trip["pickup_at"]),
        "boarding_deadline_at": trip["boarding_deadline_at"] and utc_z(trip["boarding_deadline_at"]),
        "started_at": trip["started_at"] and utc_z(trip["started_at"]),
        "passenger_count": sum(r["seats"] for r in riders), "party_count": len({r["call_id"] for r in riders}), "stops": stops,
        "via": stopover and {k: stopover[k] for k in ("name", "lat", "lng", "is_passed")},
        "estimated_income_krw": trip["estimated_income_krw"], "meter_total_krw": trip["meter_total_krw"],
        "cancel_reason": trip["cancel_reason"] if canceled else None,
        "canceled_at": utc_z(trip["ended_at"]) if canceled and trip["ended_at"] else None,
    }


@router.get("/trips/{trip_id}")
async def driver_trip(request: Request, user: Driver, trip_id: str):
    async with db.connection() as conn, conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        data = await _read(conn, user, trip_id)
    return ok(request, data, "기사 운행 상세 조회를 완료했습니다.")
