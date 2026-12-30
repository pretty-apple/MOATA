from typing import Annotated, Literal, Self

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field, model_validator

from core.auth import Customer
from core.http import ok
from core.idempotency import IdempotencyKey, fingerprint
from matching import proposals

router = APIRouter(prefix="/api/v1/customer")

Version = Annotated[int, Field(ge=1)]


class PreferencesIn(BaseModel):
    version: Annotated[int, Field(ge=0, strict=True)]  # 화면이 본 state_version. 0부터 센다
    gender_rule: Literal["SAME_GENDER", "ANY"] = None
    max_size: Annotated[int, Field(ge=2, le=4)] = None
    walk_limit_minutes: Annotated[int, Field(ge=0, le=60)] = None
    wait_limit_minutes: Annotated[int, Field(ge=1, le=120)] = None
    detour_limit_minutes: Annotated[int, Field(ge=0, le=120)] = None

    @model_validator(mode="after")
    def changes_something(self) -> Self:
        if not self.model_fields_set - {"version"}:
            raise ValueError("바꿀 조건이 없다")
        return self


class ResponseIn(BaseModel):
    version: Version  # 화면이 본 제안의 version
    decision: Literal["ACCEPTED", "DECLINED"]


@router.get("/calls/{call_id}/matching")
async def read_matching(request: Request, user: Customer, call_id: str):
    return ok(request, await proposals.read_matching(user, call_id), "매칭 상태 조회를 완료했습니다.")


@router.patch("/calls/{call_id}/preferences")
async def edit_preferences(request: Request, user: Customer, call_id: str, key: IdempotencyKey, body: PreferencesIn):
    changes = body.model_dump(exclude_unset=True, exclude={"version"})
    return ok(request, await proposals.edit_preferences(user, call_id, body.version, changes, key, await fingerprint(request)),
              "매칭 조건 변경을 완료했습니다.")


@router.get("/dispatch-proposals/{proposal_id}")
async def read_proposal(request: Request, user: Customer, proposal_id: str):
    return ok(request, await proposals.read_proposal(user, proposal_id), "배차 제안 조회를 완료했습니다.")


@router.post("/dispatch-proposals/{proposal_id}/responses")
async def respond(request: Request, user: Customer, proposal_id: str, key: IdempotencyKey, body: ResponseIn):
    return ok(request, await proposals.respond(user, proposal_id, body.decision, body.version, key, await fingerprint(request)),
              "배차 제안 응답을 완료했습니다.")


@router.get("/calls/{call_id}/dispatch")
async def read_dispatch(request: Request, user: Customer, call_id: str):
    return ok(request, await proposals.read_dispatch(user, call_id), "배차 상태 조회를 완료했습니다.")
