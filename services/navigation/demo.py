import os
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request

from core.auth import Driver
from core.http import ok, utc_z
from navigation import service
from navigation.schemas import RouteIn


def _only_in_demo() -> None:
    if os.getenv("NAV_DEMO") != "1":
        raise HTTPException(404)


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
    return ok(request, await service.calculate_route(body), "시연 경로 계산을 완료했습니다.")
