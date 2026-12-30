from fastapi import APIRouter, Request

from core.auth import Driver
from core.http import ok
from core.idempotency import IdempotencyKey, fingerprint
from trips import service
from trips.schemas import AlightingIn, ArrivalIn, CompletionIn, InterruptionIn, StartIn

router = APIRouter(prefix="/api/v1/driver")


@router.post("/trips/{trip_id}/arrivals")
async def arrive(request: Request, user: Driver, trip_id: str, body: ArrivalIn):
    return ok(request, await service.arrive(user, trip_id, body), "승차장 도착 처리를 완료했습니다.")


@router.post("/trips/{trip_id}/start")
async def start(request: Request, user: Driver, trip_id: str, body: StartIn):
    return ok(request, await service.start(user, trip_id, body), "운행 시작을 완료했습니다.")


@router.post("/trips/{trip_id}/via-pass")
async def pass_via(request: Request, user: Driver, trip_id: str):
    return ok(request, await service.pass_via(user, trip_id), "경유지 통과 처리를 완료했습니다.")


@router.post("/calls/{call_id}/alighting")
async def alight(request: Request, user: Driver, call_id: str, key: IdempotencyKey, body: AlightingIn):
    return ok(request, await service.alight(user, call_id, body, key, await fingerprint(request)), "승객 하차 처리를 완료했습니다.")


@router.post("/trips/{trip_id}/completion")
async def complete(request: Request, user: Driver, trip_id: str, key: IdempotencyKey, body: CompletionIn):
    return ok(request, await service.complete(user, trip_id, body, key, await fingerprint(request)), "운행 종료를 완료했습니다.")


@router.post("/trips/{trip_id}/interruption")
async def interrupt(request: Request, user: Driver, trip_id: str, key: IdempotencyKey, body: InterruptionIn):
    return ok(request, await service.interrupt(user, trip_id, body, key, await fingerprint(request)), "운행 중단을 완료했습니다.")
