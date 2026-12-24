"""동승 매칭 워커 (AI②): 30초마다 대기 풀 → 조 편성 → 임시 확보 → 앱에 제안.

임시 확보는 SET NX EX. 기한 안에 확정이 안 되면 키가 저절로 사라지고,
그 사람은 대기 풀에 그대로 있으므로 다음 차례에 다시 배정된다.
"""
import asyncio
import os
import time

from prometheus_client import start_http_server

from core import metrics
from core.redis import get_redis
from matching.service import tick

INTERVAL = int(os.getenv("MATCH_INTERVAL", "30"))


def record_tick(waiting: int, groups: int, seconds: float) -> None:
    metrics.pool_waiting.set(waiting)  # KEDA가 이 값으로 워커 수를 정한다
    metrics.match_groups.inc(groups)
    metrics.match_tick_seconds.observe(seconds)


async def main():
    r = get_redis()
    start_http_server(9100)
    print(f"매칭 워커 시작 ({INTERVAL}초마다)", flush=True)
    while True:
        t0 = time.perf_counter()
        waiting, groups = await tick(r)
        seconds = time.perf_counter() - t0
        record_tick(waiting, groups, seconds)
        print(f"tick {seconds:.2f}s 대기 {waiting} 조 {groups}", flush=True)  # 부하 테스트 때 병목 확인용
        await asyncio.sleep(INTERVAL)


if __name__ == "__main__":
    asyncio.run(main())
