from fastapi import APIRouter

from rides import service
from rides.schemas import RideRequest

router = APIRouter(prefix="/api")  # include_router가 아니라 여기에 적어야 지표에 전체 주소가 남는다


@router.post("/requests", status_code=201)
async def create_request(req: RideRequest):
    return await service.create_request(req)


@router.post("/groups/{gid}/confirm")
async def confirm_group(gid: str):
    return await service.confirm_group(gid)
