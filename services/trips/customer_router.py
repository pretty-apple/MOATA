from fastapi import APIRouter, Request

from backoffice.schemas import PathId
from core.auth import Customer
from core.http import ok
from trips import history
from trips.customer_schemas import ReviewIn

router = APIRouter(prefix="/api/v1/customer")


@router.get("/trips/{trip_id}")
async def get_trip(request: Request, user: Customer, trip_id: PathId):
    return ok(
        request,
        await history.get_trip(user, trip_id),
        "이용 상세 조회를 완료했습니다.",
    )


@router.post("/trips/{trip_id}/reviews", status_code=201)
async def create_review(
    request: Request, user: Customer, trip_id: PathId, body: ReviewIn
):
    return ok(
        request,
        await history.create_review(user, trip_id, body),
        "이용 평가 등록을 완료했습니다.",
    )
