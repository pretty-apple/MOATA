"""이벤트 발행 워커: DB의 outbox 표에 쌓인 이벤트를 Redis Pub/Sub으로 보낸다. 순서를 지키려고 1대만 띄운다.

shortcut: 0.2초마다 표를 확인한다. 더 빨라야 하면 Postgres LISTEN/NOTIFY로 바꾼다.
"""
import asyncio
import logging

import psycopg
from psycopg_pool import AsyncConnectionPool
from redis.exceptions import RedisError

from core.config import database_url
from core.outbox import publish_pending
from core.redis import get_redis
from notifications import sender
from support import reply_delivery

BATCH = 100
log = logging.getLogger(__name__)


def _finished(task: asyncio.Task) -> None:
    if task.cancelled():
        log.info("%s 작업 취소", task.get_name())
    elif error := task.exception():
        log.error("%s 작업 중단: %s", task.get_name(), type(error).__name__)
    elif task.get_name() == "replies":
        log.error("문의 답변 작업이 예기치 않게 종료됨")


async def main():
    r = get_redis()
    tasks = [asyncio.create_task(sender.run(), name="push"), asyncio.create_task(reply_delivery.run(), name="replies")]
    for task in tasks:
        task.add_done_callback(_finished)
    try:
        await _publish(r)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _publish(r):
    async with AsyncConnectionPool(database_url(), min_size=1, max_size=1, open=False) as db:
        print("이벤트 발행 워커 시작", flush=True)
        while True:
            try:
                async with db.connection() as conn:
                    sent = await publish_pending(conn, r, BATCH)
            except (psycopg.Error, RedisError, OSError) as e:  # 이벤트는 DB에 남아 있다. 잠시 뒤 다시 보낸다
                print(f"보내지 못함, 다시 시도: {type(e).__name__}: {e}", flush=True)
                await asyncio.sleep(2)
                continue
            if sent < BATCH:
                await asyncio.sleep(0.2)


if __name__ == "__main__":
    asyncio.run(main())
