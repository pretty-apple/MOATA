from typing import Annotated

from fastapi import APIRouter, Query, Request

from core.auth import Driver
from core.http import ok
from core.idempotency import IdempotencyKey, fingerprint
from support import cases
from support.schemas import CaseIn, CaseQuery, FoundItemIn

router = APIRouter(prefix="/api/v1/driver")


@router.post("/cases", status_code=201)
async def ask(request: Request, user: Driver, key: IdempotencyKey, body: CaseIn):
    return ok(request, await cases.ask(user, body, key, await fingerprint(request)), "기사 문의 접수를 완료했습니다.")


@router.get("/cases")
async def read_cases(request: Request, user: Driver, query: Annotated[CaseQuery, Query()]):
    return ok(request, await cases.read_cases(user, query), "기사 문의 목록 조회를 완료했습니다.")


@router.get("/cases/{case_id}")
async def read_case(request: Request, user: Driver, case_id: str):
    return ok(request, await cases.read_case(user, case_id), "기사 문의 상세 조회를 완료했습니다.")


@router.post("/trips/{trip_id}/found-items", status_code=201)
async def report_found_item(request: Request, user: Driver, trip_id: str, key: IdempotencyKey, body: FoundItemIn):
    return ok(request, await cases.report_found_item(user, trip_id, body, key, await fingerprint(request)), "습득물 신고를 완료했습니다.")
