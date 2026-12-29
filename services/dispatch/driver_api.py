"""기사 앱의 근무·배차·설정 API (D1~D7). 팀 노션 명세를 확정하기 전의 로컬 형식이다."""
import time
from contextlib import asynccontextmanager
from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Header, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

from core.auth import Driver
from core.db import db
from core.http import ApiError, ok, text, utc_z
from core.idempotency import IdempotencyKey, fingerprint, once
from dispatch import cancel, finalize, pickup_change, pipeline, shifts
from dispatch import repository as repo
from dispatch.schemas import TripCancelIn

router = APIRouter(prefix="/api/v1/driver")
OptionalKey = Annotated[UUID | None, Header(alias="Idempotency-Key")]

REFUSED = {
    "DRIVER_NOT_FOUND": (404, "기사를 찾을 수 없습니다."),
    "DRIVER_NOT_ACTIVE": (403, "이용할 수 없는 계정입니다."),
    "DRIVER_NOT_APPROVED": (403, "심사를 통과한 뒤에 영업할 수 있습니다."),
    "INVALID_LOCATION": (400, "위치를 확인해 주세요."),
    "VEHICLE_NOT_REGISTERED": (409, "등록된 차량이 없습니다."),
    "SHIFT_VEHICLE_MISMATCH": (409, "영업 중인 차량과 등록 차량이 다릅니다."),
    "VEHICLE_IN_USE": (409, "다른 근무에서 사용 중인 차량입니다."),
    "SHIFT_NOT_ACTIVE": (409, "종료할 근무가 아닙니다. 근무 상태를 다시 확인해 주세요."),
    "ACTIVE_TRIP_EXISTS": (409, "진행 중인 운행이 있습니다."),
    "REQUEST_PENDING": (409, "답하지 않은 배정 요청이 있습니다."),
}
CLOSED_REPLY = "배정 요청에 응답할 수 없습니다."


class Start(BaseModel):
    lat: float = Field(ge=-90, le=90, strict=True, allow_inf_nan=False)
    lng: float = Field(ge=-180, le=180, strict=True, allow_inf_nan=False)
    accuracy_meters: float = Field(ge=0, strict=True, allow_inf_nan=False)


class End(BaseModel):
    shift_id: text(50)


class Reply(BaseModel):
    version: Annotated[StrictInt, Field(ge=1)]
    attempt_no: Annotated[StrictInt, Field(ge=1)]
    decision: Literal["ACCEPTED", "DECLINED"]
    decline_reason: text(50) | None = None


@asynccontextmanager
async def _refusals():
    try:
        yield
    except shifts.ShiftRefused as e:
        status, message = REFUSED[e.reason]
        raise ApiError(status, e.reason, message) from None


@router.get("/auth/me")
async def read_me(request: Request, user: Driver):
    async with _refusals(), db.connection() as conn:
        data = await shifts.read_me(conn, user)
    return ok(request, data, "기사 정보 조회를 완료했습니다.")


@router.post("/shifts")
async def start_shift(request: Request, user: Driver, body: Start, key: OptionalKey = None):
    async with _refusals(), db.connection() as conn:
        async def work():
            return ok(request, await shifts.start(conn, user, body.model_dump()), "영업을 시작했습니다.")
        return await once(conn, user, key, await fingerprint(request), work) if key else await work()


@router.post("/shifts/current/end")
async def end_shift(request: Request, user: Driver, key: IdempotencyKey, body: End):
    async with _refusals(), db.connection() as conn:
        async def work():
            return ok(request, await shifts.end(conn, user, body.shift_id), "영업을 종료했습니다.")
        return await once(conn, user, key, await fingerprint(request), work)


@router.get("/dispatch/current")
async def read_current(request: Request, user: Driver):
    data = await pipeline.driver_current(db.connection, user)
    data["duty_status"] = data["duty_status"] or "OFFLINE"  # 앱은 근무가 없으면 OFFLINE을 기다린다
    async with db.connection() as conn:
        data["pickup_change"] = await pickup_change.read_for_driver(conn, data["trip"]["trip_id"]) if data["trip"] else None
    return ok(request, data, "현재 배차 조회를 완료했습니다.")


@router.post("/dispatch-proposals/{proposal_id}/responses")
async def reply_proposal(request: Request, user: Driver, proposal_id: str, key: IdempotencyKey, body: Reply):
    async with db.connection() as conn:
        if await pickup_change.is_change(conn, proposal_id):
            data = await pickup_change.respond_as_driver(conn, user, proposal_id, body.model_dump(), key, await fingerprint(request))
            return ok(request, data, "승차장 변경 응답을 완료했습니다.")
    started = getattr(request.state, "started", None) or time.monotonic()  # 인증 전에 잰 수신 시각
    try:
        reply = await pipeline.driver_respond(db.connection, user, proposal_id, body.model_dump(), key, await fingerprint(request), started)
    except (finalize.EvidenceStale, repo.DispatchLost):
        raise ApiError(503, "DISPATCH_UNAVAILABLE", "지금은 처리할 수 없습니다. 잠시 후 다시 시도해 주세요.") from None
    if error := reply["error"]:
        raise ApiError(503 if reply["outcome"] == "DEFERRED" else 410 if error == "ATTEMPT_EXPIRED" else 409, error, CLOSED_REPLY)
    return ok(request, reply["data"], "배정 요청 응답을 완료했습니다.")


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_pool_dispatch_enabled: StrictBool = None
    is_dispatch_notification_enabled: StrictBool = None

    @model_validator(mode="after")
    def changes_something(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("바꿀 설정이 없다")
        return self


PREFERENCES = "is_pool_dispatch_enabled, is_dispatch_notification_enabled, dispatch_preferences_updated_at"


def _preferences(row: dict) -> dict:
    return {**row, "dispatch_preferences_updated_at": utc_z(row["dispatch_preferences_updated_at"])}


@router.get("/me/dispatch-preferences")
async def read_preferences(request: Request, user: Driver):
    async with db.connection() as conn:
        row = await repo.row(conn, f"select {PREFERENCES} from drivers where driver_id = %s", user)
    return ok(request, _preferences(row), "배차 설정 조회를 완료했습니다.")


@router.patch("/me/dispatch-preferences")
async def edit_preferences(request: Request, user: Driver, body: Preferences):
    wanted = {"pool": body.is_pool_dispatch_enabled, "notify": body.is_dispatch_notification_enabled, "driver": user}
    async with db.connection() as conn, conn.transaction():
        await repo.lock(conn)  # 합승 후보를 고르거나 확보하는 중에는 바꾸지 않는다
        await conn.execute(
            "update drivers set is_pool_dispatch_enabled = coalesce(%(pool)s::boolean, is_pool_dispatch_enabled),"
            " is_dispatch_notification_enabled = coalesce(%(notify)s::boolean, is_dispatch_notification_enabled),"
            " dispatch_preferences_updated_at = clock_timestamp() where driver_id = %(driver)s"
            " and (is_pool_dispatch_enabled, is_dispatch_notification_enabled) is distinct from"
            " (coalesce(%(pool)s::boolean, is_pool_dispatch_enabled), coalesce(%(notify)s::boolean, is_dispatch_notification_enabled))", wanted)
        row = await repo.row(conn, f"select {PREFERENCES} from drivers where driver_id = %s", user)
    return ok(request, _preferences(row), "배차 설정을 저장했습니다.")


@router.post("/trips/{trip_id}/cancellation")
async def cancel_trip(request: Request, user: Driver, trip_id: str, key: IdempotencyKey, body: TripCancelIn):
    data = await cancel.cancel_by_driver(user, trip_id, body, key, await fingerprint(request))
    return ok(request, data, "운행 취소를 완료했습니다.")
