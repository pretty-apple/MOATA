from fastapi import APIRouter, Request

from calls import service
from core.auth import Customer
from core.http import ok

from calls.create import create_call
from calls.schemas import CallIn
from core.idempotency import IdempotencyKey

router = APIRouter(prefix="/api/v1/customer")


@router.post("/calls", status_code=201)
async def create(request: Request, user: Customer, key: IdempotencyKey, body: CallIn):
    return await create_call(request, user, key, body)


@router.get("/calls/current")
async def read_current(request: Request, user: Customer):
    return ok(request, await service.read_current(user), "진행 중인 호출 조회를 완료했습니다.")
