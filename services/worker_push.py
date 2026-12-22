"""푸시 워커 (⑩): 이벤트 스트림을 소비자 그룹으로 읽어 조 제안·확정을 Expo 푸시로 보낸다.

소비자 그룹이라 워커를 여러 개 띄워도 이벤트 하나는 한 워커만 처리한다.
끝내면 XACK. 처리 중 죽으면 60초 뒤 다른 워커(또는 다시 뜬 자신)가 XAUTOCLAIM으로 가져간다.
부하 테스트 사용자(lt:*)는 users 표에 없어서 푸시가 나가지 않는다.
"""
import asyncio
import json
import os
import socket
import time

import httpx
from psycopg_pool import AsyncConnectionPool
from redis.exceptions import ResponseError

from common import EVENTS, database_url, get_redis

GROUP = "push"
EXPO_URL = "https://exp.host/--/api/v2/push/send"
BATCH = 25  # 한 번에 묶는 이벤트 수. 조는 최대 4명이라 Expo 한도(요청당 100건)를 넘지 않는다
RETRY_WAITS = (1, 3)  # Expo가 바쁠 때(429·5xx) 다시 보내기까지 초. 확정 시간 60초 안에 끝나야 한다
TEXTS = {
    "group.proposed": ("합승 조가 나왔어요", "{expires_in}초 안에 확정해 주세요."),
    "group.confirmed": ("합승이 확정됐어요", "탑승 장소를 확인해 주세요."),
}


def messages(e: dict, push_tokens: list[str]) -> list[dict]:
    if e["type"] not in TEXTS:
        return []
    title, body = TEXTS[e["type"]]
    return [{"to": t, "title": title, "body": body.format(**e), "data": e} for t in push_tokens]


def expired(entry_id: str, e: dict) -> bool:
    """확정 시간이 지난 제안. 스트림 번호 앞부분이 이벤트가 쌓인 시각(ms)이다."""
    return e["type"] == "group.proposed" and time.time() - int(entry_id.split("-")[0]) / 1000 >= e["expires_in"]


async def handle(db, http, entries: list) -> int:
    """이벤트 여러 개(BATCH 이하)를 요청 한 번으로 보낸다."""
    events = [e for i, fields in entries for e in [json.loads(fields["data"])]
              if e["type"] in TEXTS and e.get("users") and not expired(i, e)]
    if not events:
        return 0
    async with db.connection() as conn:
        rows = await (await conn.execute(
            "select user_id, push_token from users where user_id = any(%s) and push_token is not null",
            ([u for e in events for u in e["users"]],))).fetchall()
    push_tokens = dict(rows)
    msgs = [m for e in events for m in messages(e, [push_tokens[u] for u in dict.fromkeys(e["users"]) if u in push_tokens])]
    if msgs:
        await send(http, msgs)
    return len(msgs)


async def send(http, msgs: list[dict]) -> None:
    token = os.getenv("EXPO_ACCESS_TOKEN")  # Expo 보안 푸시를 켰을 때만 필요
    for wait in (*RETRY_WAITS, None):
        res = await http.post(EXPO_URL, json=msgs, headers={"Authorization": f"Bearer {token}"} if token else {})
        if wait is None or not busy(res):
            break
        await asyncio.sleep(wait)
    res.raise_for_status()
    # shortcut: 응답 안의 기기별 오류(DeviceNotRegistered 등)는 보지 않는다. 실사용자가 생기면 그 토큰을 지운다


def busy(res: httpx.Response) -> bool:
    return res.status_code == 429 or res.status_code >= 500


async def process(r, db, http, entries: list) -> None:
    try:
        sent = await handle(db, http, entries)
    except Exception as err:
        rejected = isinstance(err, (KeyError, ValueError)) or isinstance(err, httpx.HTTPStatusError) and not busy(err.response)
        if rejected and len(entries) > 1:  # 이벤트 하나가 잘못되면 묶음 전체가 거절된다. 나머지 조는 받게 하나씩 다시 보낸다
            for x in entries:
                await process(r, db, http, [x])
            return
        # shortcut: 계속 실패하는 이벤트는 60초마다 다시 시도된다. 많아지면 재시도 횟수를 보고 버린다
        print(f"푸시 실패 {[i for i, _ in entries]}: {err!r}", flush=True)
        return
    await r.xack(EVENTS, GROUP, *[i for i, _ in entries])
    if sent:
        print(f"푸시 {sent}건 (이벤트 {len(entries)}개)", flush=True)


async def main():
    r = get_redis()
    me = socket.gethostname()
    try:
        await r.xgroup_create(EVENTS, GROUP, id="$", mkstream=True)
    except ResponseError as err:
        if "BUSYGROUP" not in str(err):  # 이미 있으면 그대로 쓴다
            raise
    print(f"푸시 워커 시작 ({me})", flush=True)
    async with AsyncConnectionPool(database_url(), min_size=1, max_size=2) as db, httpx.AsyncClient(timeout=10) as http:
        while True:
            _, claimed, _ = await r.xautoclaim(EVENTS, GROUP, me, min_idle_time=60_000, count=100)
            fresh = await r.xreadgroup(GROUP, me, {EVENTS: ">"}, count=100, block=2000)  # redis-py 기본 소켓 시간 초과(5초)보다 짧게
            entries = claimed + [x for _, found in fresh or [] for x in found]
            for i in range(0, len(entries), BATCH):
                await process(r, db, http, entries[i:i + BATCH])


if __name__ == "__main__":
    asyncio.run(main())
