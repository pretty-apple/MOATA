from fastapi import APIRouter, Request

from backoffice.schemas import PathId
from boarding.schemas import Lat, Lng
from core.auth import Customer
from core.http import ok
from trips import destination, history, passenger_route
from trips.customer_schemas import DestinationIn, ReviewIn

router = APIRouter(prefix="/api/v1/customer")


@router.get("/trips/{trip_id}")
async def get_trip(request: Request, user: Customer, trip_id: PathId):
    return ok(
        request,
        await history.get_trip(user, trip_id),
        "이용 상세 조회를 완료했습니다.",
    )


@router.get("/trips/{trip_id}/route")
async def get_route(request: Request, user: Customer, trip_id: PathId):
    return ok(
        request,
        await passenger_route.get_route(user, trip_id),
        "운행 경로 조회를 완료했습니다.",
    )


@router.get("/trips/{trip_id}/destination-estimate")
async def preview_destination(
    request: Request, user: Customer, trip_id: PathId, lat: Lat, lng: Lng
):
    return ok(
        request,
        await destination.preview(user, trip_id, (lat, lng)),
        "새 목적지의 예상 요금 조회를 완료했습니다.",
    )


@router.patch("/trips/{trip_id}/destination")
async def change_destination(
    request: Request, user: Customer, trip_id: PathId, body: DestinationIn
):
    return ok(
        request,
        await destination.change(user, trip_id, body),
        "목적지 변경을 완료했습니다.",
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
