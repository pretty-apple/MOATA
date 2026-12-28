"""P04 기본 동승 조건: 다음 호출에 쓸 값만 저장한다. 진행 중인 호출의 조건(call_conditions)은 건드리지 않는다."""
from typing import Annotated, Self
from uuid import UUID

from fastapi import APIRouter, Header, Request
from psycopg import AsyncConnection
from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from core.auth import Customer
from core.db import db
from core.http import ApiError, ok
from core.idempotency import fingerprint, once

router = APIRouter(prefix="/api/v1")

DEFAULTS = {"taxi_type": "MEDIUM", "gender_rule": "SAME_GENDER", "max_size": 3, "walk_limit_minutes": 8, "wait_limit_minutes": 10,
            "detour_limit_minutes": 10}
OPTIONS = {"taxi_type": ("MEDIUM",), "gender_rule": ("SAME_GENDER",), "max_size": (2, 3), "walk_limit_minutes": (3, 5, 7, 8, 10),
           "wait_limit_minutes": (5, 10, 15, 20), "detour_limit_minutes": (3, 6, 10)}
COLUMNS = {name: name.removesuffix("_minutes") for name in DEFAULTS}  # DB의 한도 컬럼도 분 단위다

Code = Annotated[str, Field(strict=True, min_length=1)]


class PoolPreferencesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    taxi_type: Code = None
    gender_rule: Code = None
    max_size: StrictInt = None
    walk_limit_minutes: StrictInt = None
    wait_limit_minutes: StrictInt = None
    detour_limit_minutes: StrictInt = None

    @model_validator(mode="after")
    def changes_something(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("바꿀 조건이 없다")
        return self


def _shown(row: tuple | None) -> dict:
    return {name: default if value is None else value for (name, default), value in zip(DEFAULTS.items(), row or [None] * len(DEFAULTS))}


async def read(member_id: str) -> dict:
    async with db.connection() as conn:
        cur = await conn.execute(f"select {', '.join(COLUMNS.values())} from ride_preferences where member_id = %s", (member_id,))
        return _shown(await cur.fetchone())


async def _save(conn: AsyncConnection, member_id: str, changes: dict) -> dict:
    """처음이면 나머지를 기본값으로 채워 넣고, 이미 있으면 보낸 필드만 바꾼다. 문장 하나라 동시에 와도 서로 덮지 않는다."""
    columns = ", ".join(COLUMNS.values())
    sent = ", ".join(f"{COLUMNS[name]} = excluded.{COLUMNS[name]}" for name in changes)
    cur = await conn.execute(
        f"insert into ride_preferences (member_id, {columns}) values (%s{', %s' * len(COLUMNS)})"
        f" on conflict (member_id) do update set {sent} returning {columns}", (member_id, *(DEFAULTS | changes).values()))
    return _shown(await cur.fetchone())


async def edit(member_id: str, changes: dict, key: UUID | None, request_hash: str) -> dict:
    if any(value not in OPTIONS[name] for name, value in changes.items()):
        raise ApiError(400, "INVALID_POOL_CONDITION", "선택할 수 없는 동승 조건입니다.")
    async with db.connection() as conn:
        if key:
            return await once(conn, member_id, key, request_hash, lambda: _save(conn, member_id, changes))
        async with conn.transaction():
            return await _save(conn, member_id, changes)


@router.get("/customer/me/pool-preferences")
async def read_pool_preferences(request: Request, user: Customer):
    return ok(request, await read(user), "기본 동승 조건 조회를 완료했습니다.")


@router.patch("/customer/me/pool-preferences")
async def edit_pool_preferences(request: Request, user: Customer, body: PoolPreferencesIn,
                                key: Annotated[UUID | None, Header(alias="Idempotency-Key")] = None):
    return ok(request, await edit(user, body.model_dump(exclude_unset=True), key, await fingerprint(request)), "기본 동승 조건 수정을 완료했습니다.")
