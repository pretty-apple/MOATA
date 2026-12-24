"""혼잡 예측 워커 (AI①): 1분마다 5·10분 뒤 혼잡도를 Redis에 쓴다."""
import asyncio
import json
import os
import time

from core.redis import POOL, get_redis
from prediction.service import predict

INTERVAL = int(os.getenv("PREDICT_INTERVAL", "60"))


async def main():
    r = get_redis()
    print(f"예측 워커 시작 ({INTERVAL}초마다)", flush=True)
    while True:
        waiting = await r.zcard(POOL)
        value = {"at": time.time(), "waiting": waiting, **predict(waiting)}
        await r.set("pred:jamsil", json.dumps(value), ex=INTERVAL * 2)
        await asyncio.sleep(INTERVAL)


if __name__ == "__main__":
    asyncio.run(main())
