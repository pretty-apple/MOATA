"""운영자 배차 조회 API (O1~O5). 팀 노션 명세를 확정하기 전의 로컬 형식이다."""
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from core.db import db
from core.http import ApiError, ok, text
from core.permissions import allowed
from dispatch import admin, zone_allocations

router = APIRouter(prefix="/api/v1/admin")
TripReader = Annotated[str, Depends(allowed("TRIP_READ"))]


class Page(BaseModel):
    page: int = Field(1, ge=1, le=100_000)
    size: int = Field(20, ge=1, le=admin.MAX_SIZE)


class VenueQuery(BaseModel):
    event_venue_id: text(50)


class CallQuery(Page):
    status: text(30) | None = None
    keyword: text(50, 0) | None = None


async def _read(query, operator_id: str, *args, missing: str = "CALL_NOT_FOUND"):
    try:
        async with db.connection() as conn:
            return await query(conn, operator_id, *args)
    except admin.NotFound:
        raise ApiError(404, missing, "대상을 찾을 수 없습니다.") from None


@router.get("/zone-allocations")
async def read_zone_allocations(request: Request, user: TripReader, q: Annotated[VenueQuery, Query()]):
    async with db.connection() as conn:
        return ok(request, await zone_allocations.latest(conn, q.event_venue_id), "승차장별 택시 배분 조회를 완료했습니다.")


@router.get("/calls")
async def read_calls(request: Request, user: TripReader, q: Annotated[CallQuery, Query()]):
    return ok(request, await _read(admin.list_calls, user, q.status, q.keyword, q.page, q.size), "호출 목록 조회를 완료했습니다.")


@router.get("/calls/{call_id}")
async def read_call(request: Request, user: TripReader, call_id: str):
    return ok(request, await _read(admin.call_detail, user, call_id), "호출 상세 조회를 완료했습니다.")


@router.get("/calls/{call_id}/dispatch-events")
async def read_dispatch_events(request: Request, user: TripReader, call_id: str, q: Annotated[Page, Query()]):
    return ok(request, await _read(admin.dispatch_events, user, call_id, q.page, q.size), "배차 이력 조회를 완료했습니다.")


@router.get("/calls/{call_id}/events")
async def read_call_events(request: Request, user: TripReader, call_id: str, q: Annotated[Page, Query()]):
    return ok(request, await _read(admin.call_events, user, call_id, q.page, q.size), "호출 이력 조회를 완료했습니다.")


@router.get("/trips/{trip_id}/events")
async def read_trip_events(request: Request, user: TripReader, trip_id: str, q: Annotated[Page, Query()]):
    return ok(request, await _read(admin.trip_events, user, trip_id, q.page, q.size, missing="TRIP_NOT_FOUND"),
              "운행 이력 조회를 완료했습니다.")
