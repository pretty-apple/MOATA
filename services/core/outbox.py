"""놓치면 안 되는 이벤트(실시간 통신 명세서의 등급 A)를 DB에 먼저 저장하고 나중에 보낸다.

업무 데이터를 바꾸는 트랜잭션 안에서 add_event를 부른다. worker_outbox가 꺼내 Redis로 보낸다.
같은 이벤트가 두 번 갈 수 있다(보낸 직후 워커가 죽으면). 앱은 event_id로 거른다.
"""
import json

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from core.http import utc_z
from core.redis import STREAM_EVENTS


async def add_event(conn: AsyncConnection, type: str, scope: str, scope_id: str, data: dict,
                    state_version: int | None = None) -> None:
    await conn.execute(
        "insert into outbox (type, scope, scope_id, state_version, data) values (%s, %s, %s, %s, %s)",
        (type, scope, scope_id, state_version, Jsonb(data)))


async def publish_pending(conn: AsyncConnection, r, limit: int = 100) -> int:
    async with conn.transaction():  # 보내다 실패하면 삭제가 취소되어 다음에 다시 보낸다
        cur = await conn.execute(
            "delete from outbox where id in (select id from outbox order by id limit %s)"
            " returning id, event_id, type, occurred_at, scope, scope_id, state_version, data", (limit,))
        rows = sorted(await cur.fetchall(), key=lambda row: row[0])  # returning은 순서를 지켜 주지 않는다
        for _, event_id, type, occurred_at, scope, scope_id, state_version, data in rows:
            await r.publish(STREAM_EVENTS, json.dumps({
                "event_id": event_id, "type": type, "occurred_at": utc_z(occurred_at), "scope": scope,
                "scope_id": scope_id, "state_version": state_version, "data": data}, ensure_ascii=False))
    return len(rows)
