"""중복 요청 방지: 같은 Idempotency-Key로 다시 오면 처음 결과를 그대로 준다.

    async def create(request: Request, user: Customer, key: IdempotencyKey, body: CallIn):
        async def work():
            ...  # 같은 conn으로 저장한다
            return ok(request, call, "호출 신청을 완료했습니다.")
        async with db.connection() as conn:
            return await once(conn, user, key, await fingerprint(request), work)

키와 업무 데이터를 한 트랜잭션에 저장한다. work가 실패하면 키도 사라져서 같은 키로 다시 시도할 수 있다.
shortcut: work 안에서 결제사 같은 외부 API를 부르면 그 호출은 취소되지 않는다. 결제는 작업(PaymentTask)을 저장하고 밖에서 부른다.
shortcut: 오래된 키를 지우지 않는다. 표가 커지면 created_at으로 지운다.
"""
from collections.abc import Awaitable, Callable
from typing import Annotated, Any
from uuid import UUID

from fastapi import Header, Request
from fastapi.encoders import jsonable_encoder
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from core.auth import keyed_hash
from core.http import ApiError

IdempotencyKey = Annotated[UUID, Header(alias="Idempotency-Key")]


async def fingerprint(request: Request) -> str:
    """같은 키로 다른 내용을 보냈는지 비교할 값."""
    return keyed_hash(f"{request.method} {request.url.path}?{request.url.query}\n".encode() + await request.body())


async def once(conn: AsyncConnection, user_id: str, key: UUID, request_hash: str, work: Callable[[], Awaitable[Any]]) -> Any:
    async with conn.transaction():
        # 같은 키가 동시에 오면 뒤에 온 쪽은 여기서 앞의 트랜잭션이 끝나기를 기다린다
        cur = await conn.execute(
            "insert into idempotency_keys (user_id, key, request_hash) values (%s, %s, %s) on conflict do nothing",
            (user_id, key, request_hash))
        if cur.rowcount == 0:
            cur = await conn.execute(
                "select request_hash, response from idempotency_keys where user_id = %s and key = %s", (user_id, key))
            saved_hash, response = await cur.fetchone()
            if saved_hash != request_hash:
                raise ApiError(409, "IDEMPOTENCY_KEY_REUSED", "같은 키로 다른 내용을 요청했습니다.")
            return response
        response = jsonable_encoder(await work())
        await conn.execute("update idempotency_keys set response = %s where user_id = %s and key = %s",
                           (Jsonb(response), user_id, key))
        return response
