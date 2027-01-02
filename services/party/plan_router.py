"""P06 일행 경로 주소. 만들기·조회·순서 변경·본인 확인과 일행의 최신 경로 조회만 연다.

잠금 순서는 calls/create.py와 같다: 멱등 키 → 일행 → 참여자 → 경로 → 회원 → 세션.
"""
from typing import Literal

from fastapi import APIRouter, Request
from psycopg import AsyncConnection
from pydantic import BaseModel, field_validator

from core.auth import Customer
from core.db import db
from core.http import Envelope, ok
from core.idempotency import IdempotencyKey, fingerprint, once
from party import plans
from party.groups import _lock_login, save_pool_consent

router = APIRouter(prefix="/api/v1/customer", tags=["route-plans"])


async def _write(request: Request, user: str, key, work, check_replay) -> dict:
    """work는 처음 온 요청만 실행한다. 같은 키로 다시 온 요청은 지금의 권한과 버전을 확인한 뒤에 저장한 답을 준다."""
    is_new = False
    async with db.connection() as conn, conn.transaction():
        async def run():
            nonlocal is_new
            is_new = True
            return await work(conn)
        try:
            response = await once(conn, user, key, await fingerprint(request), run)
            if not is_new:
                await check_replay(conn, response["data"])
            return response
        finally:
            # 기다리는 사이에 로그인이 끊겼으면 저장된 답도 다른 오류도 주지 않고 401로 바꾼다
            await _lock_login(conn, user, request.state.session_id)


def _check_saved(request: Request, user: str):
    async def check(conn, saved):
        await plans.check_replay(conn, user, request.state.session_id, saved["route_plan_id"], saved["route_version"])
    return check


@router.post("/route-plans", status_code=201)
async def create_plan(request: Request, user: Customer, key: IdempotencyKey, body: plans.PlanIn) -> Envelope[plans.PlanOut]:
    async def work(conn):
        return ok(request, await plans.save(conn, user, request.state.session_id, body), "일행 경로 만들기를 완료했습니다.")
    return await _write(request, user, key, work, _check_saved(request, user))


@router.get("/route-plans/{route_plan_id}")
async def read_plan(request: Request, user: Customer, route_plan_id: str) -> Envelope[plans.PlanOut]:
    async with db.connection() as conn:
        found = await plans.read(conn, user, route_plan_id)
    return ok(request, found, "일행 경로 조회를 완료했습니다.")


@router.patch("/route-plans/{route_plan_id}/stops")
async def change_stops(request: Request, user: Customer, key: IdempotencyKey, route_plan_id: str, body: plans.OrderIn) -> Envelope[plans.PlanOut]:
    async def work(conn):
        return ok(request, await plans.save(conn, user, request.state.session_id, body, route_plan_id), "하차 순서 변경을 완료했습니다.")
    return await _write(request, user, key, work, _check_saved(request, user))


@router.post("/route-plans/{route_plan_id}/confirmations")
async def confirm_plan(request: Request, user: Customer, key: IdempotencyKey, route_plan_id: str,
                       body: plans.ConfirmationIn) -> Envelope[plans.PlanOut]:
    """경로만 확인한다. 외부 동승 동의(pool_consent_at)는 본인이 따로 하므로 여기서 남기지 않는다."""
    async def work(conn):
        return ok(request, await plans.confirm(conn, user, request.state.session_id, route_plan_id, body), "일행 경로 확인을 완료했습니다.")

    async def check(conn, _):
        await plans.confirm(conn, user, request.state.session_id, route_plan_id, body, replay=True)
    return await _write(request, user, key, work, check)


class PoolConsentIn(plans.ConfirmationIn):
    is_pool_agreed: Literal[True]

    @field_validator("is_pool_agreed", mode="before")
    @classmethod
    def require_true(cls, value: object) -> bool:
        if value is not True:
            raise ValueError("외부 동승에 동의해 주세요.")
        return True


class PoolConsentOut(BaseModel):
    group_id: str
    participant_id: str
    route_version: int
    is_pool_agreed: bool


@router.post("/groups/{group_id}/pool-consent", summary="본인의 외부 동승 동의 저장")
async def agree_to_pool(
    request: Request, user: Customer, group_id: str, key: IdempotencyKey,
    body: PoolConsentIn,
) -> Envelope[PoolConsentOut]:
    args = (user, request.state.session_id, group_id, body.route_version)

    async def work(conn: AsyncConnection) -> dict:
        consent = await save_pool_consent(conn, *args)
        return ok(request, consent, "외부 동승 동의를 저장했습니다.")

    async def check(conn: AsyncConnection, _: dict) -> None:
        await save_pool_consent(conn, *args, replay=True)

    return await _write(request, user, key, work, check)


@router.get("/groups/{group_id}/route-plan")
async def read_current_plan(request: Request, user: Customer, group_id: str) -> Envelope[plans.CurrentPlanOut]:
    async with db.connection() as conn:
        found = await plans.current_plan(conn, user, group_id)
    return ok(request, found, "일행의 현재 경로 조회를 완료했습니다.")
