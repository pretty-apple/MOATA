from fastapi import APIRouter, Request

from backoffice.schemas import PathId
from core.auth import Customer
from core.http import ok
from saved_places import service
from saved_places.schemas import FavoriteEdit, FavoriteIn

router = APIRouter(prefix="/api/v1/customer/me")


@router.get("/favorite-places")
async def list_favorites(request: Request, user: Customer):
    return ok(
        request,
        await service.list_favorites(user),
        "즐겨찾기 목록 조회를 완료했습니다.",
    )


@router.post("/favorite-places", status_code=201)
async def create_favorite(request: Request, user: Customer, body: FavoriteIn):
    return ok(
        request,
        await service.create_favorite(user, body),
        "즐겨찾기 등록을 완료했습니다.",
    )


@router.patch("/favorite-places/{place_id}")
async def update_favorite(
    request: Request, user: Customer, place_id: PathId, body: FavoriteEdit
):
    return ok(
        request,
        await service.update_favorite(user, place_id, body),
        "즐겨찾기 수정을 완료했습니다.",
    )


@router.delete("/favorite-places/{place_id}")
async def delete_favorite(request: Request, user: Customer, place_id: PathId):
    return ok(
        request,
        await service.delete_favorite(user, place_id),
        "즐겨찾기 삭제를 완료했습니다.",
    )


@router.get("/recent-places")
async def list_recent(request: Request, user: Customer):
    return ok(
        request,
        await service.list_recent(user),
        "최근 이용 장소 조회를 완료했습니다.",
    )


@router.delete("/recent-places/{place_id}")
async def delete_recent(request: Request, user: Customer, place_id: PathId):
    return ok(
        request,
        await service.delete_recent(user, place_id),
        "최근 이용 장소 삭제를 완료했습니다.",
    )
