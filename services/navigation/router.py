from fastapi import APIRouter
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException

from navigation import service
from navigation.schemas import PickupEtasIn, PickupEtasOut


class InternalRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def refuse_bad_input(request):
            try:
                return await handle(request)
            except (RequestValidationError, HTTPException):
                raise HTTPException(422, "INVALID_REQUEST") from None
        return refuse_bad_input


router = APIRouter(prefix="/internal", route_class=InternalRoute, include_in_schema=False)


@router.post("/pickup-etas")
async def read_pickup_etas(body: PickupEtasIn) -> PickupEtasOut:
    return await service.estimate_pickup_etas(body)
