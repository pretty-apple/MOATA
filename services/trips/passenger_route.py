import asyncio
import logging
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Annotated
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, Field, NonNegativeInt, ValidationError
from redis.exceptions import RedisError

from core.db import db
from core.http import ApiError, utc_z
from core.redis import r
from dispatch import repository as repo
from dispatch import via
from dispatch.presence import read_cached
from fares.trip_estimates import read_my_estimate
from navigation import service
from navigation.schemas import Coordinate, RouteIn, RoutePoint

log = logging.getLogger("uvicorn.error")

FRESH = timedelta(seconds=60)
CLOCK_SKEW = timedelta(seconds=5)
SAVE_SECONDS = 15
LOCK_SECONDS = 5
WAIT_SECONDS = 3
POLL_SECONDS = 0.1
REDIS_SECONDS = 0.5

_FINISH = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
if ARGV[2] ~= '' then redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3]) end
return redis.call('DEL', KEYS[1])
"""


class SavedLeg(Coordinate):
    stop_id: str
    meters: NonNegativeInt
    seconds: Annotated[int, Field(ge=0, le=86400)]


class SavedRoute(BaseModel):
    computed_at: AwareDatetime
    origin_at: AwareDatetime
    legs: list[SavedLeg]
    goes_via: bool = False
    polyline: Annotated[list[Coordinate], Field(min_length=1)]


class _Cache:
    def __init__(self):
        self.is_alive = True

    async def ask(self, command: str, *args, **options):
        if not self.is_alive:
            return None
        try:
            return await asyncio.wait_for(getattr(r, command)(*args, **options), REDIS_SECONDS)
        except (RedisError, OSError, UnicodeDecodeError) as e:
            self.is_alive = False
            log.warning("운행 경로 캐시를 쓰지 못함: %s", type(e).__name__)
            return None

    async def hgetall(self, key: str):
        return await self.ask("hgetall", key)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _invalid_status(message: str) -> ApiError:
    return ApiError(409, "INVALID_TRIP_STATUS", message)


async def _read(member_id: str, trip_id: str) -> dict:
    async with db.connection() as conn, conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        trip = await repo.row(
            conn, "select t.trip_id, t.status as trip_status, t.shift_id, me.*, d.sequence as my_sequence, w.recorded_at, w.seq,"
                  " st_y(w.position::geometry) as lat, st_x(w.position::geometry) as lng from trips t"
                  " left join lateral (select p.ride_id, p.status, p.boarded_at, p.dropoff_stop_id, y.trip_party_id, y.left_at"
                  " from trip_parties y join trip_passengers p using (trip_party_id) join party_members m using (participant_id)"
                  " where y.trip_id = t.trip_id and m.member_id = %s and m.invite_status = 'ACCEPTED') me on true"
                  " left join trip_stops d on d.stop_id = me.dropoff_stop_id and d.trip_id = t.trip_id and d.kind = 'DROPOFF'"
                  " left join dispatch_presence w on w.shift_id = t.shift_id and w.recorded_at >= me.boarded_at"
                  " where t.trip_id = %s", member_id, trip_id)
        if not trip:
            raise ApiError(404, "TRIP_NOT_FOUND", "운행을 찾을 수 없습니다.")
        if not trip["ride_id"]:
            raise ApiError(403, "NOT_TRIP_PASSENGER", "본인이 이용한 운행만 볼 수 있습니다.")
        if trip["status"] in ("ALIGHTED", "NO_SHOW") or trip["left_at"] or trip["trip_status"] not in ("ASSIGNED", "IN_PROGRESS"):
            raise ApiError(403, "TRIP_ACCESS_ENDED", "하차 후에는 운행 경로를 볼 수 없습니다.")
        if trip["trip_status"] != "IN_PROGRESS" or trip["status"] != "BOARDED":
            raise _invalid_status("운행 중에만 경로를 볼 수 있습니다.")
        if trip["my_sequence"] is None:
            raise _invalid_status("내 하차지를 확인할 수 없습니다.")
        stops = await repo.rows(
            conn, "select s.stop_id, s.sequence, s.name, st_y(s.location::geometry) as lat, st_x(s.location::geometry) as lng,"
                  " case when bool_or(p.ride_id = %s) then 'ME' when bool_or(y.trip_party_id = %s) then 'PARTY' else 'OTHER' end as owner"
                  " from trip_stops s join trip_passengers p on p.dropoff_stop_id = s.stop_id"
                  " join trip_parties y on y.trip_party_id = p.trip_party_id and y.trip_id = s.trip_id"
                  " where s.trip_id = %s and s.kind = 'DROPOFF' and s.sequence <= %s and p.status = 'BOARDED' and y.left_at is null"
                  " group by s.stop_id order by s.sequence", trip["ride_id"], trip["trip_party_id"], trip_id, trip["my_sequence"])
        stopover = await via.of_trip(conn, trip_id)
        fare = await read_my_estimate(conn, trip_id, member_id)
    return {**trip, "stops": stops, "via": stopover if stopover and not stopover["is_passed"] else None, "fare": fare}


def is_fresh(view: dict) -> bool:
    return view["recorded_at"] is not None and _now() - view["recorded_at"] <= FRESH


def _is_usable(route: SavedRoute | None, view: dict) -> bool:
    now = _now()
    return (route is not None and route.goes_via == bool(view["via"]) and is_fresh(view) and view["boarded_at"] <= route.origin_at
            and now - route.origin_at <= FRESH and route.origin_at - CLOCK_SKEW <= route.computed_at <= now + CLOCK_SKEW
            and [(leg.stop_id, leg.lat, leg.lng) for leg in route.legs] == [(stop["stop_id"], stop["lat"], stop["lng"]) for stop in view["stops"]])


def _parse(text: str | None) -> SavedRoute | None:
    try:
        return SavedRoute.model_validate_json(text) if text else None
    except ValidationError:
        return None


async def _calculate(cache: _Cache, view: dict) -> SavedRoute | None:
    known = await read_cached(cache, view["shift_id"], view["seq"], view["recorded_at"])
    if not is_fresh(view):
        return None
    now = _now()
    points = [RoutePoint(point_id=stop["stop_id"], lat=stop["lat"], lng=stop["lng"]) for stop in view["stops"]]
    found = via.hide(await service.calculate_route(RouteIn(
        depart_at=now, origin=RoutePoint(point_id="vehicle", lat=view["lat"], lng=view["lng"], heading_degrees=known and known["heading_degrees"]),
        waypoints=[*([via.point(view["via"])] if view["via"] else []), *points[:-1]], destination=points[-1])))
    if found.status != "OK" or not found.polyline:
        return None
    return SavedRoute(computed_at=now, origin_at=view["recorded_at"], polyline=found.polyline, goes_via=bool(view["via"]),
                      legs=[SavedLeg(stop_id=leg.to, lat=point.lat, lng=point.lng, meters=leg.distance_meters, seconds=leg.duration_seconds)
                            for leg, point in zip(found.legs, points)])


async def _find_route(view: dict) -> SavedRoute | None:
    if not is_fresh(view):
        return None
    cache = _Cache()
    key = f"trip-route:{view['trip_id']}:{','.join(stop['stop_id'] for stop in view['stops'])}{':via' if view['via'] else ''}"
    lock, token = f"{key}:lock", uuid4().hex
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        route = _parse(await cache.ask("get", key))
        if _is_usable(route, view):
            return route
        holds, text = True, ""
        try:
            is_locked = await cache.ask("set", lock, token, nx=True, ex=LOCK_SECONDS)
            holds = bool(is_locked) or not cache.is_alive
            if holds:
                saved = await cache.ask("get", key)
                route = _parse(saved)
                if _is_usable(route, view):
                    return route
                if saved:
                    await cache.ask("delete", key)
                route = await _calculate(cache, view)
                text = route.model_dump_json() if route else ""
                return route
        finally:
            if holds:
                await cache.ask("eval", _FINISH, 2, lock, key, token, text, SAVE_SECONDS)
        while True:
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(POLL_SECONDS)
            found = await cache.ask("mget", key, lock)
            if not found:
                break
            route = _parse(found[0])
            if _is_usable(route, view):
                return route
            if not found[1]:
                if not found[0]:
                    return None
                break


def _present(view: dict, route: SavedRoute | None) -> dict:
    stops, seconds = [], 0
    for number, stop in enumerate(view["stops"]):
        arrive_at = None
        if route:
            seconds += route.legs[number].seconds
            arrive_at = route.computed_at + timedelta(seconds=seconds)
        is_other = stop["owner"] == "OTHER"
        stops.append({"sequence": stop["sequence"], "owner": stop["owner"], **{k: None if is_other else stop[k] for k in ("name", "lat", "lng")},
                      "status": "PLANNED", "arrive_at": arrive_at and utc_z(arrive_at)})
    return {
        "trip_id": view["trip_id"],
        "trip_status": view["trip_status"],
        "vehicle_location": {"lat": view["lat"], "lng": view["lng"], "recorded_at": utc_z(view["recorded_at"])} if view["recorded_at"] else None,
        "next_stop": {k: stops[0][k] for k in ("sequence", "owner", "name", "arrive_at")},
        "stops": stops,
        "my_dropoff": {
            "sequence": view["my_sequence"],
            "remaining_distance_meters": sum(leg.meters for leg in route.legs) if route else None,
            "remaining_seconds": max(0, math.ceil((arrive_at - _now()).total_seconds())) if route else None,
        },
        "polyline": [point.model_dump() for point in route.polyline] if route else [],
        "my_provisional_fare_krw": view["fare"],
    }


async def get_route(member_id: str, trip_id: str) -> dict:
    route = await _find_route(await _read(member_id, trip_id))
    view = await _read(member_id, trip_id)
    return _present(view, route if _is_usable(route, view) else None)
