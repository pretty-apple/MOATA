from fastapi import APIRouter, Request

from core.auth import Driver
from core.http import ok
from trips import service
from trips.schemas import ArrivalIn, StartIn

router = APIRouter(prefix="/api/v1/driver")


@router.post("/trips/{trip_id}/arrivals")
async def arrive(request: Request, user: Driver, trip_id: str, body: ArrivalIn):
    return ok(request, await service.arrive(user, trip_id, body), "승차장 도착 처리를 완료했습니다.")


@router.post("/trips/{trip_id}/start")
async def start(request: Request, user: Driver, trip_id: str, body: StartIn):
    return ok(request, await service.start(user, trip_id, body), "운행 시작을 완료했습니다.")
