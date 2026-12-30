from typing import Annotated

from fastapi import APIRouter, Query, Request

from calls import conversion, detail, service
from core.auth import Customer
from core.http import ok

from calls.create import create_call
from calls.schemas import CallIn, ConversionIn, ConversionQuery
from core.idempotency import IdempotencyKey

router = APIRouter(prefix="/api/v1/customer")


@router.post("/calls", status_code=201)
async def create(request: Request, user: Customer, key: IdempotencyKey, body: CallIn):
    return await create_call(request, user, key, body)


@router.get("/calls/current")
async def read_current(request: Request, user: Customer):
    return ok(request, await service.read_current(user), "진행 중인 호출 조회를 완료했습니다.")


@router.get("/calls/{call_id}")  # /calls/current보다 아래에 둔다. 위에 두면 current를 호출 ID로 읽는다
async def read_detail(request: Request, user: Customer, call_id: str):
    return ok(request, await detail.read_detail(user, call_id), "호출 상세 조회를 완료했습니다.")


@router.get("/calls/{call_id}/conversion-estimates")
async def estimate_conversion(request: Request, user: Customer, call_id: str, query: Annotated[ConversionQuery, Query()]):
    return ok(request, await conversion.estimate(user, call_id, query), "호출 방식 전환 견적 조회를 완료했습니다.")


@router.post("/calls/{call_id}/conversions", status_code=201)
async def convert(request: Request, user: Customer, call_id: str, key: IdempotencyKey, body: ConversionIn):
    return await conversion.convert(request, user, call_id, key, body)
