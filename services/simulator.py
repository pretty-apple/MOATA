"""가상 승객 시뮬레이터: 잠실에서 합승 신청 → 조 제안을 WebSocket으로 받기 → 확정까지 한 바퀴."""
import asyncio
import json
import os
import random

import httpx
import websockets

from common import loadtest_token

API = os.getenv("API_URL", "http://localhost:8000/api")
WS = os.getenv("WS_URL", "ws://localhost:8001/ws")
N = int(os.getenv("SIM_N", "12"))
WAIT = int(os.getenv("MATCH_INTERVAL", "30")) * 3

JAMSIL = (37.5148, 127.0736)  # 잠실종합운동장 부근
DESTS = [(37.4979, 127.0276), (37.5446, 127.0557), (37.5145, 127.1059)]  # 강남, 성수, 송파


async def main():
    random.seed(1)
    async with websockets.connect(WS) as ws, httpx.AsyncClient(base_url=API) as http:
        # 승객 한 명이 N건을 신청하고, 그 사람으로 WebSocket에 붙어 자기 조 제안을 받는다
        http.headers["Authorization"] = f"Bearer {await loadtest_token(http, 'sim-rider', 'passenger')}"
        await ws.send(http.headers["Authorization"].removeprefix("Bearer "))
        for _ in range(N):
            dest = random.choice(DESTS)
            body = {"lat": JAMSIL[0] + random.uniform(-0.002, 0.002),
                    "lng": JAMSIL[1] + random.uniform(-0.002, 0.002),
                    "dest_lat": dest[0], "dest_lng": dest[1]}
            (await http.post("/requests", json=body)).raise_for_status()
        print(f"신청 {N}건 보냄. 조 편성을 기다리는 중 (최대 {WAIT}초)")

        while True:
            event = json.loads(await asyncio.wait_for(ws.recv(), timeout=WAIT))
            print("이벤트:", event)
            if event["type"] == "group.proposed":
                res = await http.post(f"/groups/{event['group_id']}/confirm")
                print("확정 요청:", res.status_code, res.json())
            elif event["type"] == "group.confirmed":
                print("한 바퀴 통과: 신청 → 대기 풀 → 조 편성 → 임시 확보 → 확정")
                return


if __name__ == "__main__":
    asyncio.run(main())
