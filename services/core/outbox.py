"""놓치면 안 되는 이벤트(실시간 통신 명세서의 등급 A)를 DB에 먼저 저장하고 나중에 보낸다.

업무 데이터를 바꾸는 트랜잭션 안에서 add_event를 부른다. worker_outbox가 꺼내 Redis로 보낸다.
같은 이벤트가 두 번 갈 수 있다(보낸 직후 워커가 죽으면). 앱은 event_id로 거른다.
"""
import json

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from core.http import utc_z
from core.redis import STREAM_EVENTS
from notifications.events import make_notices


async def add_event(conn: AsyncConnection, type: str, scope: str, scope_id: str, data: dict,
                    state_version: int | None = None, dedupe_key: str | None = None) -> None:
    """같은 사건이 두 번 저장될 수 있으면 dedupe_key를 준다. 같은 키의 두 번째 이벤트는 저장하지 않는다."""
    await conn.execute(
        "insert into outbox (event_type, entity_kind, entity_key, state_version, payload, dedupe_key)"
        " values (%s, %s, %s, %s, %s, coalesce(%s, gen_random_uuid()::text)) on conflict (dedupe_key) do nothing",
        (type, scope, scope_id, state_version, Jsonb(data), dedupe_key))


async def publish_pending(conn: AsyncConnection, r, limit: int = 100) -> int:
    # shortcut: 보낸 줄을 지우지 않는다(notices가 가리킨다). 표가 커지면 notices와 함께 오래된 것부터 지운다
    failure, sent = None, []
    async with conn.transaction():
        cur = await conn.execute(
            "select outbox_id, event_id, event_type, created_at, entity_kind, entity_key, state_version, payload"
            " from outbox where published_at is null order by outbox_id limit %s for update", (limit,))
        rows = await cur.fetchall()
        for outbox_id, event_id, type, occurred_at, scope, scope_id, state_version, data in rows:
            try:
                await r.publish(STREAM_EVENTS, json.dumps({
                    "event_id": event_id, "type": type, "occurred_at": utc_z(occurred_at), "scope": scope,
                    "scope_id": scope_id, "state_version": state_version, "data": data}, ensure_ascii=False))
            except Exception as e:  # 여기서 멈춰야 순서가 지켜진다. 시도 횟수를 저장한 뒤 다시 던진다
                failure = e
                await conn.execute("update outbox set attempt_count = attempt_count + 1 where outbox_id = %s", (outbox_id,))
                break
            sent.append(outbox_id)
        await make_notices(conn, sent)
        await conn.execute(
            "update outbox set published_at = now(), attempt_count = attempt_count + 1 where outbox_id = any(%s)", (sent,))
    if failure:
        raise failure
    return len(sent)
