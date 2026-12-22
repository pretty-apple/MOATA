"""혼잡 예측 워커 (AI①): 1분마다 5·10분 뒤 혼잡도를 Redis에 쓴다.

shortcut: 지금은 현재 대기 인원을 그대로 예측값으로 쓴다. 학습된 모델(S3)이 생기면 predict()만 바꾼다.
"""
import asyncio
import json
import os
import time

from common import POOL, get_redis

INTERVAL = int(os.getenv("PREDICT_INTERVAL", "60"))


def predict(waiting_now):
    return {"in_5m": waiting_now, "in_10m": waiting_now}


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
