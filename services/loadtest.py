"""부하 테스트: LOAD_TOTAL명이 LOAD_SECONDS초 동안 고르게 신청한다.

제안된 조는 바로 확정한다 (모두 동의한다고 가정). 보는 숫자:
- 신청 응답 시간 (p50/p95/p99), 실패 수, 실제 초당 신청 수
- 신청부터 조 제안까지 기다린 시간 = 승객이 체감하는 대기
- 끝났을 때 아직 묶이지 못한 사람 수
"""
import asyncio
import json
import os
import random
import time

import httpx
import websockets

from common import loadtest_token

API = os.getenv("API_URL", "http://localhost:8000/api")
WS = os.getenv("WS_URL", "ws://localhost:8001/ws")
TOTAL = int(os.getenv("LOAD_TOTAL", "50000"))
SECONDS = int(os.getenv("LOAD_SECONDS", "600"))
DRAIN = int(os.getenv("MATCH_INTERVAL", "30")) + 10  # 마지막 신청이 묶일 때까지 기다리는 시간

JAMSIL = (37.5148, 127.0736)
DESTS = [(37.4979, 127.0276), (37.5446, 127.0557), (37.5145, 127.1059),
         (37.5665, 126.9780), (37.4837, 127.0324), (37.5400, 127.1238)]  # 강남 성수 송파 시청 서초 강동

sent_at, latencies, waits, confirm_codes = {}, [], [], {}
errors = {}
proposed = confirmed = 0
watcher = ""  # 모든 조 이벤트를 받고 확정하는 부하 테스트 토큰


def pct(values, p):
    if not values:
        return float("nan")
    s = sorted(values)
    return s[min(len(s) - 1, int(len(s) * p))]


async def send_one(http):
    dest = random.choice(DESTS)
    body = {"lat": JAMSIL[0] + random.uniform(-0.003, 0.003), "lng": JAMSIL[1] + random.uniform(-0.003, 0.003),
            "dest_lat": dest[0], "dest_lng": dest[1]}
    t0 = time.perf_counter()
    try:
        res = await http.post("/requests", json=body)
        res.raise_for_status()
        sent_at[res.json()["request_id"]] = time.perf_counter()
        latencies.append(time.perf_counter() - t0)
    except Exception as e:
        errors[type(e).__name__] = errors.get(type(e).__name__, 0) + 1


async def confirm(http, gid):
    global confirmed
    try:
        code = (await http.post(f"/groups/{gid}/confirm", headers={"Authorization": f"Bearer {watcher}"})).status_code
    except Exception as e:
        code = type(e).__name__
    confirm_codes[code] = confirm_codes.get(code, 0) + 1
    if code == 200:
        confirmed += 1


async def listen(http):
    global proposed
    async with websockets.connect(WS, max_size=None) as ws:
        await ws.send(watcher)
        async for raw in ws:
            event = json.loads(raw)
            if event["type"] == "group.proposed":
                proposed += 1
                now = time.perf_counter()
                waits.extend(now - sent_at[m] for m in event["members"] if m in sent_at)
                asyncio.create_task(confirm(http, event["group_id"]))


def report(label, start):
    elapsed = time.perf_counter() - start
    print(f"[{label} {elapsed:5.0f}s] 신청 {len(latencies)}/{TOTAL} 실패 {sum(errors.values())} "
          f"응답 p95 {pct(latencies, .95) * 1000:.0f}ms | 조 제안 {proposed} 확정 {confirmed} "
          f"| 대기 p95 {pct(waits, .95):.0f}s", flush=True)


async def main():
    random.seed(7)
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=200)
    global watcher
    async with httpx.AsyncClient(base_url=API, limits=limits, timeout=30) as http:
        # shortcut: 접속 토큰은 30분짜리라 LOAD_SECONDS가 25분을 넘으면 중간에 401이 난다
        watcher = await loadtest_token(http, "load-watcher", "loadtest")
        http.headers["Authorization"] = f"Bearer {await loadtest_token(http, 'load-rider', 'passenger')}"
        listener = asyncio.create_task(listen(http))
        await asyncio.sleep(1)  # WebSocket 연결 먼저
        start = time.perf_counter()
        tasks, next_report = [], start + 30
        for i in range(TOTAL):
            delay = start + i * SECONDS / TOTAL - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            tasks.append(asyncio.create_task(send_one(http)))
            if time.perf_counter() >= next_report:
                report("진행", start)
                next_report += 30
        await asyncio.gather(*tasks)
        send_elapsed = time.perf_counter() - start
        print(f"신청 끝. 마지막 조 편성 기다리는 중 ({DRAIN}초)", flush=True)
        await asyncio.sleep(DRAIN)
        listener.cancel()

    grouped = len(waits)
    print("\n===== 결과 =====")
    print(f"신청: {len(latencies)}건 성공, 실패 {errors or 0}, 실제 {len(latencies) / send_elapsed:.1f}건/초 "
          f"(목표 {TOTAL / SECONDS:.1f}건/초)")
    print(f"신청 응답: p50 {pct(latencies, .5) * 1000:.0f}ms  p95 {pct(latencies, .95) * 1000:.0f}ms  "
          f"p99 {pct(latencies, .99) * 1000:.0f}ms  최대 {max(latencies, default=0) * 1000:.0f}ms")
    print(f"조 제안 {proposed}개, 확정 {confirmed}개, 확정 응답 {confirm_codes}")
    print(f"조에 들어간 사람 {grouped}명 / 못 묶인 사람 {len(latencies) - grouped}명")
    print(f"신청→조 제안 대기: p50 {pct(waits, .5):.1f}s  p95 {pct(waits, .95):.1f}s  최대 {max(waits, default=0):.1f}s")


if __name__ == "__main__":
    asyncio.run(main())
