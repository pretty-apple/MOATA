from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from core.auth import Customer, Driver
from core.http import ok, text
from navigation import service
from navigation.schemas import Coordinate, Heading, RouteIn, RoutePoint
from prediction import views

router = APIRouter(prefix="/api/v1")


class VenueQuery(BaseModel):
    event_venue_id: text(50)


class EstimateQuery(VenueQuery):
    lat: Annotated[float, Field(ge=-90, le=90)]
    lng: Annotated[float, Field(ge=-180, le=180)]
    walk_limit_minutes: Literal["3", "5", "7", "8", "10"] | None = None
    wait_limit_minutes: Literal["5", "10", "15", "20"] | None = None


class PositionIn(Coordinate):
    heading_degrees: Heading | None = None


@router.get("/customer/pickup-zones")
async def list_zones(
    request: Request, user: Customer, query: Annotated[VenueQuery, Query()]
):
    return ok(
        request,
        await views.list_zones(query.event_venue_id),
        "승차장 현황 조회를 완료했습니다.",
    )


@router.get("/customer/pickup-zones/estimates")
async def list_zone_estimates(
    request: Request, user: Customer, query: Annotated[EstimateQuery, Query()]
):
    limits = (
        int(n) if n else None
        for n in (query.walk_limit_minutes, query.wait_limit_minutes)
    )
    return ok(
        request,
        await views.list_zone_estimates(
            user, query.event_venue_id, query.lat, query.lng, *limits
        ),
        "승차 지점별 소요 시간 비교를 완료했습니다.",
    )


@router.get("/driver/event-venues")
async def list_venues(request: Request, user: Driver):
    return ok(request, await views.list_venues(), "행사장 목록 조회를 완료했습니다.")


@router.get("/driver/entrances/congestion")
async def list_entrances(
    request: Request, user: Driver, query: Annotated[VenueQuery, Query()]
):
    return ok(
        request,
        await views.list_entrances(query.event_venue_id),
        "진입로별 혼잡도 조회를 완료했습니다.",
    )


@router.get("/driver/pickup-zones")
async def list_driver_zones(request: Request, user: Driver):
    return ok(
        request, await views.list_driver_zones(), "승차장 위치 조회를 완료했습니다."
    )


@router.post("/driver/pickup-zones/{pickup_zone_id}/route")
async def read_zone_route(
    request: Request, user: Driver, pickup_zone_id: str, body: PositionIn
):
    destination = await views.find_zone_point(pickup_zone_id, user)
    route = RouteIn(
        depart_at=datetime.now(timezone.utc),
        origin=RoutePoint(point_id="start", **body.model_dump()),
        destination=destination,
    )
    return ok(
        request,
        await service.calculate_route(route),
        "승차장 경로 계산을 완료했습니다.",
    )
