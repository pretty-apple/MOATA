from typing import Annotated

from fastapi import APIRouter, Query, Request

from backoffice.schemas import PathId
from core.auth import Customer
from core.http import ok
from core.idempotency import IdempotencyKey, fingerprint
from support import customer_cases
from support.customer_schemas import CustomerCaseIn, LostItemIn
from support.schemas import CaseQuery

router = APIRouter(prefix="/api/v1/customer")


@router.post("/cases", status_code=201)
async def create_case(
    request: Request, user: Customer, key: IdempotencyKey, body: CustomerCaseIn
):
    return ok(
        request,
        await customer_cases.create_case(user, body, key, await fingerprint(request)),
        "문의·불편 신고 접수를 완료했습니다.",
    )


@router.get("/cases")
async def list_cases(
    request: Request, user: Customer, query: Annotated[CaseQuery, Query()]
):
    return ok(
        request,
        await customer_cases.list_cases(user, query),
        "문의 목록 조회를 완료했습니다.",
    )


@router.get("/cases/{case_id}")
async def get_case(request: Request, user: Customer, case_id: PathId):
    return ok(
        request,
        await customer_cases.get_case(user, case_id),
        "문의 상세 조회를 완료했습니다.",
    )


@router.post("/trips/{trip_id}/lost-items", status_code=201)
async def create_lost_item(
    request: Request,
    user: Customer,
    trip_id: PathId,
    key: IdempotencyKey,
    body: LostItemIn,
):
    return ok(
        request,
        await customer_cases.create_lost_item(
            user, trip_id, body, key, await fingerprint(request)
        ),
        "분실물 접수를 완료했습니다.",
    )
