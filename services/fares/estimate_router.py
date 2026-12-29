from typing import Annotated

from fastapi import APIRouter, Query, Request

from core.auth import Customer
from core.http import ok
from fares import quotes
from fares.estimate_schemas import PoolEstimateIn, RouteEstimateIn

router = APIRouter(prefix="/api/v1/customer")


@router.get("/route-estimates")
async def estimate_route(request: Request, user: Customer, query: Annotated[RouteEstimateIn, Query()]):
    return ok(request, await quotes.estimate_route(query), "경로·예상 요금 조회를 완료했습니다.")


@router.get("/pool-estimates")
async def estimate_pool(request: Request, user: Customer, query: Annotated[PoolEstimateIn, Query()]):
    return ok(request, await quotes.estimate_pool(query), "동승 예상 조회를 완료했습니다.")


@router.get("/dispatch-proposals/{proposal_id}/fare-estimates")
async def read_proposal_fares(request: Request, user: Customer, proposal_id: str):
    return ok(request, await quotes.read_proposal_fares(user, proposal_id), "제안 예상 요금 조회를 완료했습니다.")
