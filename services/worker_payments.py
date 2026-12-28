"""정산·결제 워커: 끝난 운행을 정산하고, 밀린 재확인과 환불을 처리한다. 1대만 띄운다."""

import asyncio
import os

import psycopg
from redis.exceptions import RedisError

from core.db import db
from fares.service import WAITING, SettlementError, settle_trip
from payments.service import run_tasks

INTERVAL = float(os.getenv("PAYMENT_INTERVAL", "2"))
told = {}  # 정산하지 못한 운행. 같은 말을 2초마다 적지 않는다


async def settle_waiting() -> int:
    async with db.connection() as conn:
        done = 0
        for (trip_id,) in await (await conn.execute(WAITING)).fetchall():
            try:
                done += await settle_trip(conn, trip_id)
            except SettlementError as e:
                if told.get(trip_id) != str(e):
                    told[trip_id] = str(e)
                    print(f"정산하지 못함, 확인 필요: {e}", flush=True)
    return done


async def main():
    await db.open()
    print("정산·결제 워커 시작", flush=True)
    while True:
        try:
            await settle_waiting()
            await run_tasks()
        except (psycopg.Error, RedisError, OSError) as e:
            print(f"처리하지 못함, 다시 시도: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(INTERVAL)


if __name__ == "__main__":
    asyncio.run(main())
