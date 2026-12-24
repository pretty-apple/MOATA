"""DB가 있어야 확인되는 공통 규칙: Outbox, 중복 요청. Postgres가 있어야 돈다 (DATABASE_URL)."""
import asyncio
import json
import os
import uuid
from pathlib import Path

import psycopg
import pytest

from core.http import ApiError
from core.idempotency import once
from core.outbox import add_event, publish_pending
from core.redis import STREAM_EVENTS

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


@pytest.fixture(scope="module")
def url():
    from alembic import command
    from alembic.config import Config
    base = os.environ["DATABASE_URL"]
    name = f"test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f"create database {name}")
    os.environ["DATABASE_URL"] = base.rsplit("/", 1)[0] + "/" + name
    try:
        command.upgrade(Config(str(Path(__file__).parents[1] / "alembic.ini")), "head")
        yield os.environ["DATABASE_URL"]
    finally:
        os.environ["DATABASE_URL"] = base
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f"drop database {name} with (force)")


class FakeRedis:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    async def publish(self, channel, text):
        if self.fail:
            raise ConnectionError("Redis 끊김")
        self.sent.append((channel, json.loads(text)))


def run(url, fn):
    async def main():
        async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
            return await fn(conn)
    return asyncio.run(main())


def test_outbox(url):
    async def go(conn):
        async with conn.transaction():
            await add_event(conn, "dispatch.assigned", "CALL", "call_1", {"이름": "값"}, state_version=7)
            await add_event(conn, "message.received", "SHIFT", "shift_1", {})
        with pytest.raises(ZeroDivisionError):  # 업무 처리가 취소되면 이벤트도 나가지 않는다
            async with conn.transaction():
                await add_event(conn, "never", "CALL", "call_1", {})
                1 / 0

        with pytest.raises(ConnectionError):
            await publish_pending(conn, FakeRedis(fail=True))
        r = FakeRedis()
        assert await publish_pending(conn, r) == 2  # 실패한 것이 그대로 남아 있다
        assert await publish_pending(conn, r) == 0  # 한 번 보낸 것은 다시 보내지 않는다
        return r.sent

    sent = run(url, go)
    assert [c for c, _ in sent] == [STREAM_EVENTS] * 2
    first, second = (e for _, e in sent)
    assert first.pop("event_id").startswith("evt_") and first.pop("occurred_at").endswith("Z")
    assert first == {"type": "dispatch.assigned", "scope": "CALL", "scope_id": "call_1", "state_version": 7, "data": {"이름": "값"}}
    assert (second["type"], second["state_version"]) == ("message.received", None)


def test_outbox_keeps_order_across_batches(url):
    async def go(conn):
        for n in range(5):
            await add_event(conn, "x", "CALL", "c", {"n": n})
        r = FakeRedis()
        assert [await publish_pending(conn, r, limit=2) for _ in range(4)] == [2, 2, 1, 0]
        return [e["data"]["n"] for _, e in r.sent]
    assert run(url, go) == [0, 1, 2, 3, 4]


def test_once_returns_first_result(url):
    calls = []

    async def work():
        calls.append(1)
        return {"call_id": f"call_{len(calls)}"}

    async def go(conn):
        key = uuid.uuid4()
        first = await once(conn, "mem_1", key, "POST /calls {a}", work)
        assert await once(conn, "mem_1", key, "POST /calls {a}", work) == first == {"call_id": "call_1"}
        with pytest.raises(ApiError) as e:
            await once(conn, "mem_1", key, "POST /calls {b}", work)
        assert (e.value.status_code, e.value.error) == (409, "IDEMPOTENCY_KEY_REUSED")
        assert await once(conn, "mem_2", key, "POST /calls {a}", work) == {"call_id": "call_2"}  # 남의 결과를 주지 않는다
    run(url, go)


def test_once_retries_after_failure(url):
    async def bad():
        raise ApiError(409, "ACTIVE_CALL_EXISTS", "진행 중인 호출이 있습니다.")

    async def good():
        return {"ok": True}

    async def go(conn):
        key = uuid.uuid4()
        with pytest.raises(ApiError):
            await once(conn, "mem_1", key, "x", bad)
        assert await once(conn, "mem_1", key, "x", good) == {"ok": True}
    run(url, go)


def test_once_when_two_requests_arrive_together(url):
    calls = []

    async def main():
        key = uuid.uuid4()

        async def slow():
            calls.append(1)
            await asyncio.sleep(0.3)
            return {"n": len(calls)}

        async def request():
            async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
                return await once(conn, "mem_1", key, "x", slow)
        return await asyncio.gather(*[request() for _ in range(5)])

    assert asyncio.run(main()) == [{"n": 1}] * 5
    assert len(calls) == 1
