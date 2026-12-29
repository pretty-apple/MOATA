from typing import Annotated

from fastapi import APIRouter, Query, Request

from core.auth import Customer
from core.http import ok
from places import service
from places.schemas import PlaceQuery

router = APIRouter(prefix="/api/v1/customer")


@router.get("/places")
async def list_places(
    request: Request, user: Customer, place_query: Annotated[PlaceQuery, Query()]
):
    places = await service.list_places(place_query)
    return ok(request, {"items": places}, "장소 검색을 완료했습니다.")
