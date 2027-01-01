from collections import Counter
from datetime import datetime, timedelta, timezone
from itertools import accumulate
from uuid import UUID

from psycopg import AsyncConnection

from boarding.current import WAITING, call_not_found
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.outbox import add_event
from dispatch import repository as repo
from dispatch import via
from fares.service import calculate_party_fares
from navigation import service as navigation
from navigation.schemas import RouteIn, RoutePoint
from saved_places.service import remember_trip
from trips.schemas import AlightingIn, ArrivalIn, CompletionIn, InterruptionIn, StartIn

ARRIVAL_METERS, ACCURACY_METERS = 100, 50
BOARDING_TIME = timedelta(minutes=3)


def _state_changed() -> ApiError:
    return ApiError(409, "STATE_VERSION_CONFLICT", "운행 상태가 바뀌었습니다. 다시 확인해 주세요.")


def _not_assigned() -> ApiError:
    return ApiError(403, "NOT_ASSIGNED_DRIVER", "배정된 기사만 할 수 있습니다.")


async def _lock_trip(conn: AsyncConnection, driver_id: str, trip_id: str) -> dict:
    await repo.lock(conn)
    trip = await repo.row(conn, "select t.*, s.driver_id from trips t join shifts s using (shift_id) where t.trip_id = %s for update of t", trip_id)
    if not trip:
        raise ApiError(404, "TRIP_NOT_FOUND", "운행을 찾을 수 없습니다.")
    if trip["driver_id"] != driver_id:
        raise _not_assigned()
    calls = await repo.rows(conn, "select call_id, status from calls where call_id in"
                                  " (select call_id from trip_parties where trip_id = %s and left_at is null) order by call_id for update", trip_id)
    trip["calls"] = {c["call_id"]: c["status"] for c in calls}
    trip["state_version"] = (await repo.row(conn, "select state_version from shifts where shift_id = %s for update", trip["shift_id"]))["state_version"]
    return trip


def _stops_not_ready() -> ApiError:
    return ApiError(409, "ASSIGNMENT_NOT_READY", "정차 정보가 준비되지 않았습니다.")


def _no_passenger() -> ApiError:
    return ApiError(409, "NO_PASSENGER_BOARDED", "탑승한 승객이 없습니다.")


def _wrong_meter() -> ApiError:
    return ApiError(422, "INVALID_METER_TOTAL", "미터 금액을 확인해 주세요.")


async def _note(conn: AsyncConnection, trip_id: str, kind: str, at: datetime, ride_id: str | None = None, reason: str | None = None) -> None:
    await conn.execute("insert into trip_events (trip_id, ride_id, event_type, reason, occurred_at, actor) values (%s, %s, %s, %s, %s, 'DRIVER')",
                       (trip_id, ride_id, kind, reason, at))


async def _version(conn: AsyncConnection, trip: dict) -> int:
    return (await repo.row(conn, "select state_version from shifts where shift_id = %s", trip["shift_id"]))["state_version"]


async def _passengers(conn: AsyncConnection, trip_id: str) -> list[dict]:
    return await repo.rows(
        conn, "select p.ride_id, p.participant_id, p.status, y.call_id, y.current_rep_id, p.pickup_stop_id, s.stop_id, s.sequence, s.name, s.eta,"
              " case when c.mode = 'SOLO' then coalesce(k.headcount, 1) else 1 end as seats"  # 단독은 대표 한 명만 저장한다
              " from trip_passengers p join trip_parties y using (trip_party_id) join calls c on c.call_id = y.call_id"
              " left join call_conditions k on k.call_id = y.call_id left join trip_stops s"
              " on s.stop_id = p.dropoff_stop_id and s.trip_id = y.trip_id and s.kind = 'DROPOFF'"
              " where y.trip_id = %s and y.left_at is null order by p.participant_id", trip_id)


def _on_board(passengers: list[dict]) -> list[dict]:
    return [p for p in passengers if p["status"] == "BOARDED"]


def _next_stop(riders: list[dict]) -> dict | None:
    stop = min((p for p in riders if p["stop_id"]), key=lambda p: p["sequence"], default=None)
    return stop and {"sequence": stop["sequence"], "name": stop["name"], "arrive_at": stop["eta"] and utc_z(stop["eta"])}


async def _last_closed(conn: AsyncConnection, trip_id: str) -> dict | None:
    return await repo.row(
        conn, "select g.sequence, s.stop_id, s.sequence as stop_sequence, s.meter_total from trip_segments g join trip_stops s on s.stop_id = g.to_stop_id"
              " where g.trip_id = %s and g.status = 'CLOSED' order by g.sequence desc limit 1", trip_id)


async def _close_segment(conn: AsyncConnection, trip_id: str, stop_id: str, fare: int) -> None:
    await conn.execute("update trip_segments set status = 'CLOSED', to_stop_id = %s, meter_fare = %s where trip_id = %s and status = 'OPEN'",
                       (stop_id, fare, trip_id))


async def _unmetered(conn: AsyncConnection, trip_id: str) -> list[dict]:
    """금액 없이 닫은 구간. 앞에서부터 이어진다."""
    return await repo.rows(
        conn, "select g.segment_id, a.stop_id as from_id, st_y(a.location::geometry) as from_lat, st_x(a.location::geometry) as from_lng,"
              " b.stop_id as to_id, st_y(b.location::geometry) as to_lat, st_x(b.location::geometry) as to_lng, st_distance(a.location, b.location) as straight"
              " from trip_segments g join trip_stops a on a.stop_id = g.from_stop_id join trip_stops b on b.stop_id = g.to_stop_id"
              " where g.trip_id = %s and g.status = 'CLOSED' and b.meter_total is null order by g.sequence", trip_id)


async def _paid(conn: AsyncConnection, trip_id: str) -> int:
    return (await repo.row(conn, "select coalesce(max(meter_total), 0) as paid from trip_stops where trip_id = %s", trip_id))["paid"]


async def _measure(driver_id: str, trip_id: str, end: tuple[float, float] | None = None) -> dict[str | None, int] | None:
    """금액 없이 닫은 구간의 {도착 정차: 경로 거리}. 중단한 곳은 None이다. 오래 걸릴 수 있어 행을 잠그기 전에 부른다."""
    async with db.connection() as conn:
        found = await _unmetered(conn, trip_id) if await repo.row(
            conn, "select 1 from trips join shifts using (shift_id) where trip_id = %s and driver_id = %s and status = 'IN_PROGRESS'", trip_id, driver_id) else []
    if not found:
        return None
    first = found[0]
    points = [RoutePoint(point_id=first["from_id"], lat=first["from_lat"], lng=first["from_lng"]),
              *(RoutePoint(point_id=g["to_id"], lat=g["to_lat"], lng=g["to_lng"]) for g in found)]
    ids = [g["to_id"] for g in found]
    if end:
        points.append(RoutePoint(point_id="end", lat=end[0], lng=end[1]))
        ids.append(None)
    try:
        route = await navigation.calculate_route(RouteIn(
            depart_at=datetime.now(timezone.utc), origin=points[0], waypoints=points[1:-1], destination=points[-1]))
    except ValueError:  # 정차가 너무 많거나 좌표가 맞지 않는다
        return None
    return {i: leg.distance_meters for i, leg in zip(ids, route.legs, strict=True)} if route.status == "OK" else None


async def _spread(conn: AsyncConnection, trip_id: str, amount: int, meters: dict[str | None, int] | None, ended_at: str | None = None) -> None:
    """한 번에 받은 금액을 구간 거리로 나눈다. 경로 거리를 하나라도 모르면 모두 직선거리로 나눈다. 합은 받은 금액과 같다."""
    found = await _unmetered(conn, trip_id)
    keys = [None if g["to_id"] == ended_at else g["to_id"] for g in found]
    parts = [meters[k] for k in keys] if meters and meters.keys() >= set(keys) else [g["straight"] for g in found]
    whole = sum(parts)
    if whole <= 0:
        parts, whole = [1] * len(found), len(found)
    edges = [0, *(round(amount * done / whole) for done in accumulate(parts))]
    for g, start, stop in zip(found, edges, edges[1:]):
        await conn.execute("update trip_segments set meter_fare = %s where segment_id = %s", (stop - start, g["segment_id"]))


async def _get_off(conn: AsyncConnection, trip: dict, leaving: list[dict], staying: list[dict], stop_id: str, now: datetime) -> None:
    rides = [p["ride_id"] for p in leaving]
    await conn.execute("update trip_passengers set status = 'ALIGHTED', alighted_at = %s, dropoff_stop_id = %s where ride_id = any(%s)", (now, stop_id, rides))
    await conn.execute("update share_links set revoked_at = %s where ride_id = any(%s) and revoked_at is null", (now, rides))
    for call_id in sorted({p["call_id"] for p in leaving} - {p["call_id"] for p in staying}):
        await conn.execute("update calls set status = 'COMPLETED' where call_id = %s", (call_id,))
        await repo.note_call(conn, call_id, trip["calls"][call_id], "COMPLETED", None, "DRIVER", now)
        trip["calls"][call_id] = "COMPLETED"


async def arrive(driver_id: str, trip_id: str, body: ArrivalIn) -> dict:
    async with db.connection() as conn, conn.transaction():
        trip = await _lock_trip(conn, driver_id, trip_id)
        stop = await repo.row(
            conn, "select stop_id, arrived_at, st_distance(location, st_setsrid(st_makepoint(%s::float8, %s::float8), 4326)::geography) as meters"
                  " from trip_stops where trip_id = %s and kind = 'PICKUP' order by sequence limit 1", body.lng, body.lat, trip_id)
        if stop and stop["arrived_at"]:
            return {"trip_id": trip_id, "status": trip["status"], "arrived_at": utc_z(stop["arrived_at"]), "state_version": trip["state_version"]}
        if trip["status"] != "ASSIGNED" or trip["state_version"] != body.state_version:
            raise _state_changed()
        if not stop:
            raise _stops_not_ready()
        bay = await repo.row(conn, "select bay_id from reservations where proposal_id = %s and status = 'RESERVED' for update", trip["final_proposal_id"])
        if not bay or bay["bay_id"] != body.bay_id:
            raise ApiError(409, "WRONG_PICKUP_BAY", "배정된 정차 칸이 아닙니다.")
        if await repo.row(conn, "select 1 from reservations where bay_id = %s and status = 'OCCUPIED' limit 1", body.bay_id):
            raise ApiError(409, "WRONG_PICKUP_BAY", "다른 차량이 사용 중인 정차 칸입니다.")
        # 직접 누른 도착은 위치를 모를 때만 받는다. 정확한 위치가 멀면 누구도 도착할 수 없다
        is_known = body.accuracy_meters is not None and body.accuracy_meters <= ACCURACY_METERS
        if stop["meters"] > ARRIVAL_METERS if is_known else not body.is_manual:
            raise ApiError(422, "TOO_FAR_FROM_PICKUP", "승차 지점에 더 가까이 이동해 주세요.")

        now = await repo.clock(conn)
        pickup_at = (await repo.row(conn, "select pickup_at from proposals where proposal_id = %s", trip["final_proposal_id"]))["pickup_at"]
        deadline = max(pickup_at, now) + BOARDING_TIME
        await conn.execute("update trip_stops set arrived_at = %s, status = 'ARRIVED' where stop_id = %s", (now, stop["stop_id"]))
        await conn.execute("update trips set boarding_deadline_at = %s where trip_id = %s", (deadline, trip_id))
        await conn.execute("update reservations set status = 'OCCUPIED' where proposal_id = %s", (trip["final_proposal_id"],))
        await _note(conn, trip_id, "ARRIVED", now, reason=None if is_known else "MANUAL")
        data = {"trip_id": trip_id, "arrived_at": utc_z(now), "boarding_deadline_at": utc_z(deadline)}
        for call_id in trip["calls"]:
            await repo.emit(conn, "driver.arrived", "CALL", call_id, data, trip_id, trip["final_proposal_id"])  # 승차장이 바뀌면 다시 알린다
        await repo.emit(conn, "driver.arrived", "SHIFT", trip["shift_id"], data, trip_id, trip["final_proposal_id"])
        return {"trip_id": trip_id, "status": trip["status"], "arrived_at": data["arrived_at"], "state_version": await _version(conn, trip)}


async def start(driver_id: str, trip_id: str, body: StartIn) -> dict:
    async with db.connection() as conn, conn.transaction():
        trip = await _lock_trip(conn, driver_id, trip_id)
        if trip["state_version"] != body.state_version:
            raise _state_changed()
        if (trip["status"], trip["cancel_reason"]) == ("CANCELED", "ALL_NO_SHOW"):  # 모두 타지 않아 이미 끝낸 운행이다
            raise _no_passenger()
        if trip["status"] != "ASSIGNED":
            raise _state_changed()
        passengers = await _passengers(conn, trip_id)
        riders = _on_board(passengers)
        if any(p["status"] in WAITING for p in passengers):
            raise ApiError(409, "BOARDING_NOT_COMPLETED", "확인하지 않은 승객이 있습니다.")
        if not riders:
            raise _no_passenger()
        riding = {p["call_id"] for p in riders}
        if any(p["participant_id"] == p["current_rep_id"] and p["status"] == "NO_SHOW" and p["call_id"] in riding for p in passengers):
            raise ApiError(409, "REPRESENTATIVE_NOT_CONFIRMED", "새 대표의 확인을 기다리고 있습니다.")
        pickup = await repo.row(conn, "select stop_id from trip_stops where trip_id = %s and kind = 'PICKUP' order by sequence limit 1", trip_id)
        if not pickup or any(not p["stop_id"] or p["pickup_stop_id"] not in (None, pickup["stop_id"]) for p in riders):
            raise _stops_not_ready()

        await conn.execute("select 1 from reservations where proposal_id = %s for update", (trip["final_proposal_id"],))
        now = await repo.clock(conn)
        await conn.execute("update trips set status = 'IN_PROGRESS', started_at = %s where trip_id = %s", (now, trip_id))
        await conn.execute("update shifts set duty_status = 'ON_TRIP' where shift_id = %s", (trip["shift_id"],))
        await conn.execute("update reservations set status = 'RELEASED' where proposal_id = %s", (trip["final_proposal_id"],))
        await conn.execute("insert into trip_segments (trip_id, from_stop_id, sequence, rider_count) values (%s, %s, 1, %s)",
                           (trip_id, pickup["stop_id"], len(riders)))
        await _note(conn, trip_id, "STARTED", now)
        data = {"trip_id": trip_id, "status": "IN_PROGRESS", "started_at": utc_z(now)}
        for call_id in trip["calls"]:
            await repo.emit(conn, "trip.started", "CALL", call_id, data, trip_id)
        data |= {"duty_status": "ON_TRIP", "next_stop": _next_stop(riders)}
        await repo.emit(conn, "trip.started", "SHIFT", trip["shift_id"], data, trip_id)
        return {**data, "state_version": await _version(conn, trip)}


async def pass_via(driver_id: str, trip_id: str) -> dict:
    """기사가 직접 알린 경유지 통과. 여러 번 보내도 한 번만 남는다."""
    async with db.connection() as conn, conn.transaction():
        trip = await _lock_trip(conn, driver_id, trip_id)
        if trip["status"] != "IN_PROGRESS":
            raise ApiError(409, "INVALID_TRIP_STATUS", "운행 중일 때만 경유지를 지날 수 있습니다.")
        stopover = await via.of_trip(conn, trip_id)
        if not stopover:
            raise ApiError(404, "VIA_NOT_FOUND", "경유지가 없는 운행입니다.")
        if not stopover["is_passed"]:
            await _note(conn, trip_id, via.PASSED, await repo.clock(conn))
        return {"trip_id": trip_id, "via": {**stopover, "is_passed": True}}


async def alight(driver_id: str, call_id: str, body: AlightingIn, key: UUID, request_hash: str) -> dict:
    async with db.connection() as conn:
        return await once(conn, driver_id, key, request_hash, lambda: _alight(conn, driver_id, call_id, body))


async def _alight(conn: AsyncConnection, driver_id: str, call_id: str, body: AlightingIn) -> dict:
    trip_id, ids = body.trip_id, set(body.participant_ids)
    if not await repo.row(conn, "select 1 from calls where call_id = %s", call_id):
        raise call_not_found()
    if not await repo.row(conn, "select 1 from trip_parties where trip_id = %s and call_id = %s", trip_id, call_id):
        raise _not_assigned()
    trip = await _lock_trip(conn, driver_id, trip_id)
    if call_id not in trip["calls"]:
        raise _not_assigned()

    riders, last = _on_board(await _passengers(conn, trip_id)), await _last_closed(conn, trip_id)
    upcoming = _next_stop(riders)
    is_closed = last is not None and last["stop_sequence"] == body.stop_sequence
    if trip["status"] != "IN_PROGRESS" or not is_closed and (not upcoming or upcoming["sequence"] != body.stop_sequence):
        raise ApiError(409, "INVALID_STOP_SEQUENCE", "현재 정차 지점이 아닙니다.")
    leaving = [p for p in riders if p["call_id"] == call_id and p["participant_id"] in ids]
    if len(leaving) != len(ids):
        raise ApiError(409, "PASSENGER_NOT_ON_BOARD", "탑승 중인 승객이 아닙니다.")
    paid, meter = await _paid(conn, trip_id), body.meter_total_krw
    is_unknown = last is not None and last["meter_total"] is None
    if meter is not None and (is_unknown or meter < paid or is_closed and meter != paid):
        raise _wrong_meter()

    now = await repo.clock(conn)
    staying = [p for p in riders if p not in leaving]
    if is_closed:
        stop_id = last["stop_id"]
        await conn.execute("update trip_segments set rider_count = %s where trip_id = %s and status = 'OPEN'", (len(staying), trip_id))
        if not staying:
            await conn.execute("delete from trip_segments where trip_id = %s and status = 'OPEN'", (trip_id,))
    else:
        stop_id = next(p["stop_id"] for p in riders if p["sequence"] == body.stop_sequence)
        await conn.execute("update trip_stops set status = 'ARRIVED', arrived_at = %s, meter_total = %s where stop_id = %s", (now, meter, stop_id))
        await _close_segment(conn, trip_id, stop_id, 0 if meter is None else meter - paid)
        if staying:
            await conn.execute("insert into trip_segments (trip_id, from_stop_id, sequence, rider_count) values (%s, %s, %s, %s)",
                               (trip_id, stop_id, (last["sequence"] if last else 0) + 2, len(staying)))
    await _get_off(conn, trip, leaving, staying, stop_id, now)
    for p in leaving:
        is_early = p["stop_id"] != stop_id
        await _note(conn, trip_id, "EARLY_ALIGHTED" if is_early else "ALIGHTED", now, p["ride_id"], p["stop_id"] if is_early else None)

    left = [p["participant_id"] for p in leaving]
    for target in sorted({call_id, *(p["call_id"] for p in staying)}):
        await repo.emit(conn, "trip.stop_completed", "CALL", target, {
            "trip_id": trip_id, "call_id": target, "call_status": trip["calls"][target], "participant_ids": left if target == call_id else []}, trip_id, left[0])
    result = {"call_id": call_id, "call_status": trip["calls"][call_id], "next_stop": _next_stop(staying), "remaining_passenger_count": len(staying)}
    await repo.emit(conn, "trip.stop_completed", "SHIFT", trip["shift_id"], {"trip_id": trip_id, **result, "participant_ids": left}, trip_id, left[0])
    return {**result, "passengers": [{"participant_id": i, "status": "ALIGHTED", "alighted_at": utc_z(now)} for i in left],
            "state_version": await _version(conn, trip)}


async def _tell_settlement(conn: AsyncConnection, trip_id: str, status: str, now: datetime, meter: int, reason: str | None, interrupted: list[str]) -> None:
    segments = await repo.rows(
        conn, "select g.sequence, g.meter_fare as meter_fare_krw, g.rider_count, array(select p.participant_id"
              " from trip_segments last join trip_passengers p on p.dropoff_stop_id = last.to_stop_id join trip_parties y using (trip_party_id)"
              " where last.trip_id = g.trip_id and last.sequence >= g.sequence and y.trip_id = g.trip_id and y.left_at is null"
              " and p.status = 'ALIGHTED' order by p.participant_id) as participant_ids"
              " from trip_segments g where g.trip_id = %s order by g.sequence", trip_id)
    await add_event(conn, "trip.ended", "TRIP", trip_id, {
        "trip_id": trip_id, "status": status, "ended_at": utc_z(now), "meter_total_krw": meter, "segments": segments,
        "interruption_reason": reason, "interrupted_participant_ids": interrupted}, dedupe_key=f"trip.ended:{trip_id}")


async def complete(driver_id: str, trip_id: str, body: CompletionIn, key: UUID, request_hash: str) -> dict:
    meters = await _measure(driver_id, trip_id)
    async with db.connection() as conn:
        return await once(conn, driver_id, key, request_hash, lambda: _complete(conn, driver_id, trip_id, body, meters))


async def _complete(conn: AsyncConnection, driver_id: str, trip_id: str, body: CompletionIn, meters: dict[str | None, int] | None) -> dict:
    trip = await _lock_trip(conn, driver_id, trip_id)
    if trip["status"] != "IN_PROGRESS" or trip["state_version"] != body.state_version:
        raise _state_changed()
    passengers, last = await _passengers(conn, trip_id), await _last_closed(conn, trip_id)
    if _on_board(passengers):
        raise ApiError(409, "PASSENGER_STILL_ON_BOARD", "아직 내리지 않은 승객이 있습니다.")
    paid = await _paid(conn, trip_id)
    if last["meter_total"] is not None:
        if body.meter_total_krw != paid:
            raise _wrong_meter()
    elif body.meter_total_krw < max(paid, 1):
        raise _wrong_meter()
    else:
        await _spread(conn, trip_id, body.meter_total_krw - paid, meters)
        await conn.execute("update trip_stops set meter_total = %s where stop_id = %s", (body.meter_total_krw, last["stop_id"]))

    now = await repo.clock(conn)
    await conn.execute("update trips set status = 'COMPLETED', ended_at = %s where trip_id = %s", (now, trip_id))
    await conn.execute("update shifts set duty_status = 'ONLINE' where shift_id = %s", (trip["shift_id"],))
    await _note(conn, trip_id, "COMPLETED", now)
    await remember_trip(conn, trip_id)
    rode = [p for p in passengers if p["status"] == "ALIGHTED"]
    data = {"trip_id": trip_id, "status": "COMPLETED", "ended_at": utc_z(now)}
    for call_id in sorted({p["call_id"] for p in rode if p["stop_id"] == last["stop_id"]}):
        await repo.emit(conn, "trip.completed", "CALL", call_id, data, trip_id)
    data |= {"duty_status": "ONLINE", "total_fare_krw": body.meter_total_krw}
    await repo.emit(conn, "trip.completed", "SHIFT", trip["shift_id"], data, trip_id)
    await _tell_settlement(conn, trip_id, "COMPLETED", now, body.meter_total_krw, None, [])
    counts, fares = Counter(), await calculate_party_fares(conn, trip_id)
    for p in rode:
        counts[p["call_id"]] += p["seats"]
    return {**data, "parties": [{"call_id": i, "passenger_count": counts[i], "fare_krw": fares.get(i)} for i in sorted(counts)],
            "state_version": await _version(conn, trip)}


async def interrupt(driver_id: str, trip_id: str, body: InterruptionIn, key: UUID, request_hash: str) -> dict:
    meters = await _measure(driver_id, trip_id, (body.lat, body.lng))
    async with db.connection() as conn:
        return await once(conn, driver_id, key, request_hash, lambda: _interrupt(conn, driver_id, trip_id, body, meters))


async def _interrupt(conn: AsyncConnection, driver_id: str, trip_id: str, body: InterruptionIn, meters: dict[str | None, int] | None) -> dict:
    trip = await _lock_trip(conn, driver_id, trip_id)
    if trip["status"] != "IN_PROGRESS":
        raise ApiError(409, "INVALID_TRIP_STATUS", "운행 중일 때만 중단할 수 있습니다.")
    if trip["state_version"] != body.state_version:
        raise _state_changed()
    riders, last = _on_board(await _passengers(conn, trip_id)), await _last_closed(conn, trip_id)
    paid, is_unknown = await _paid(conn, trip_id), last is not None and last["meter_total"] is None
    if body.meter_total_krw < paid or not riders and not is_unknown and body.meter_total_krw != paid:
        raise _wrong_meter()

    now = await repo.clock(conn)
    stop = await repo.row(
        conn, "insert into trip_stops (trip_id, sequence, kind, name, location, status, arrived_at, meter_total)"
              " select %s, max(sequence) + 1, 'DROPOFF', '운행 중단 위치', st_setsrid(st_makepoint(%s, %s), 4326)::geography, 'INTERRUPTED', %s, %s"
              " from trip_stops where trip_id = %s returning stop_id", trip_id, body.lng, body.lat, now, None if is_unknown else body.meter_total_krw, trip_id)
    await _close_segment(conn, trip_id, stop["stop_id"], 0 if is_unknown else body.meter_total_krw - paid)
    if is_unknown:
        await _spread(conn, trip_id, body.meter_total_krw - paid, meters, stop["stop_id"])
        await conn.execute("update trip_stops set meter_total = %s where stop_id = %s", (body.meter_total_krw, stop["stop_id"]))
    await _get_off(conn, trip, riders, [], stop["stop_id"], now)
    for p in riders:
        await _note(conn, trip_id, "ALIGHTED", now, p["ride_id"], "INTERRUPTED")
    await conn.execute("update trips set status = 'INTERRUPTED', ended_at = %s, interruption_reason = %s, reason_detail = %s where trip_id = %s",
                       (now, body.reason, body.detail, trip_id))
    await conn.execute("update shifts set duty_status = 'OFFLINE', offline_at = %s where shift_id = %s", (now, trip["shift_id"]))
    await _note(conn, trip_id, "INTERRUPTED", now, reason=body.reason)

    left = [p["participant_id"] for p in riders]
    data = {"trip_id": trip_id, "status": "INTERRUPTED", "reason": body.reason, "interrupted_at": utc_z(now)}
    for call_id in sorted({p["call_id"] for p in riders}):
        own = [p["participant_id"] for p in riders if p["call_id"] == call_id]
        await repo.emit(conn, "trip.interrupted", "CALL", call_id, {**data, "participant_ids": own}, trip_id)
    await repo.emit(conn, "trip.interrupted", "SHIFT", trip["shift_id"], {**data, "duty_status": "OFFLINE", "participant_ids": left}, trip_id)
    await _tell_settlement(conn, trip_id, "INTERRUPTED", now, body.meter_total_krw, body.reason, left)
    return {**data, "duty_status": "OFFLINE", "alighted_participant_ids": left}
