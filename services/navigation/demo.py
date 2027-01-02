import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from core.auth import Driver
from core.http import ApiError, ok, utc_z
from navigation import service
from navigation.schemas import RouteIn
from navigation.traffic import MAX_KMH, MIN_KMH

CONGESTION_SECONDS = 30 * 60
_clock = time.monotonic


class Congestion(BaseModel):
    road_name: str
    kmh: Annotated[float, Field(ge=MIN_KMH, le=MAX_KMH, allow_inf_nan=False)]


@dataclass(frozen=True)
class Jam:
    road_name: str
    kmh: float
    until: float


# shortcut: 서버 한 대의 메모리에만 둔다, 시연 서버가 여러 대면 Redis로 옮긴다
_jams: dict[str, Jam] = {}


def _is_on() -> bool:
    return os.getenv("NAV_DEMO") == "1"


def _only_in_demo() -> None:
    if not _is_on():
        raise HTTPException(404)


def jam_of(driver_id: str) -> service.Jam | None:
    jam = _jams.get(driver_id)
    return (jam.road_name, jam.kmh) if _is_on() and jam and _clock() < jam.until else None


router = APIRouter(prefix="/api/v1/driver/nav-demo", dependencies=[Depends(_only_in_demo)])


def _stop(sequence: int, name: str, lat: float, lng: float, passenger: str,
          call_id: str) -> dict:
    return {"stop_id": f"stop_{sequence}", "sequence": sequence, "name": name,
            "lat": lat, "lng": lng, "passengers": [{
                "participant_id": f"ptc_{sequence}", "call_id": call_id,
                "display_name": passenger, "status": "WAITING"}]}


TRIP = {
    "trip_id": "T-2408",
    "status": "ASSIGNED",
    "state_version": 12,
    "driver_start": {"lat": 37.5088, "lng": 127.0631},
    "pickup": {"pickup_zone_id": "zone_b", "name": "B구역", "bay_id": "bay_3",
               "bay_name": "3번 칸", "lat": 37.5154, "lng": 127.0731},
    "origin_name": "잠실종합운동장",
    "passenger_count": 3,
    "party_count": 2,
    "stops": [_stop(1, "잠실새내역", 37.5113, 127.0863, "민지", "C-1042"),
              _stop(2, "잠실역", 37.5122, 127.1007, "윤서", "C-1042"),
              _stop(3, "석촌역", 37.5054, 127.1069, "지호", "C-1043")],
}


@router.get("/trip")
async def read_trip(request: Request, user: Driver):
    pickup_at = utc_z(datetime.now(timezone.utc) + timedelta(minutes=10))
    return ok(request, {**TRIP, "pickup_at": pickup_at}, "시연 운행 조회를 완료했습니다.")


@router.post("/route")
async def read_route(request: Request, user: Driver, body: RouteIn):
    jam = jam_of(user)
    now = await service.congested(*jam) if jam else None
    return ok(request, await service.calculate_route(body, now), "시연 경로 계산을 완료했습니다.")


@router.put("/traffic")
async def start_congestion(request: Request, user: Driver, body: Congestion):
    try:
        await service.congested(body.road_name, body.kmh)
    except ValueError:
        raise ApiError(400, "INVALID_REQUEST", "그 이름의 도로가 없습니다.") from None
    _jams[user] = Jam(body.road_name, body.kmh, _clock() + CONGESTION_SECONDS)
    return ok(request, body, "시연용 정체를 켰습니다.")


@router.delete("/traffic")
async def stop_congestion(request: Request, user: Driver):
    _jams.pop(user, None)
    return ok(request, None, "시연용 정체를 껐습니다.")
