from fastapi import APIRouter, Request

from calls import service
from core.auth import Customer
from core.http import ok

router = APIRouter(prefix="/api/v1/customer")


@router.get("/calls/current")
async def read_current(request: Request, user: Customer):
    return ok(request, await service.read_current(user), "진행 중인 호출 조회를 완료했습니다.")
