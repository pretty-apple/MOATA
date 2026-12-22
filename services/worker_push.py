"""푸시 워커 (⑩): 이벤트 스트림을 소비자 그룹으로 읽어 조 제안·확정을 Expo 푸시로 보낸다.

소비자 그룹이라 워커를 여러 개 띄워도 이벤트 하나는 한 워커만 처리한다.
끝내면 XACK. 처리 중 죽으면 60초 뒤 다른 워커(또는 다시 뜬 자신)가 XAUTOCLAIM으로 가져간다.
부하 테스트 사용자(lt:*)는 users 표에 없어서 푸시가 나가지 않는다.
"""
import asyncio
import json
import os
import socket

import httpx
from psycopg_pool import AsyncConnectionPool
from redis.exceptions import ResponseError

from common import EVENTS, database_url, get_redis

GROUP = "push"
EXPO_URL = "https://exp.host/--/api/v2/push/send"
TEXTS = {
    "group.proposed": ("합승 조가 나왔어요", "{expires_in}초 안에 확정해 주세요."),
    "group.confirmed": ("합승이 확정됐어요", "탑승 장소를 확인해 주세요."),
}


def messages(e: dict, push_tokens: list[str]) -> list[dict]:
    if e["type"] not in TEXTS:
        return []
    title, body = TEXTS[e["type"]]
    return [{"to": t, "title": title, "body": body.format(**e), "data": e} for t in push_tokens]


async def handle(db, http, e: dict) -> int:
    if e["type"] not in TEXTS or not e.get("users"):
        return 0
    async with db.connection() as conn:
        rows = await (await conn.execute(
            "select push_token from users where user_id = any(%s) and push_token is not null", (e["users"],))).fetchall()
    msgs = messages(e, [t for (t,) in rows])
    if msgs:
        token = os.getenv("EXPO_ACCESS_TOKEN")  # Expo 보안 푸시를 켰을 때만 필요
        res = await http.post(EXPO_URL, json=msgs, headers={"Authorization": f"Bearer {token}"} if token else {})
        res.raise_for_status()
        # shortcut: 응답 안의 기기별 오류(DeviceNotRegistered 등)는 보지 않는다. 실사용자가 생기면 그 토큰을 지운다
    return len(msgs)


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
            for entry_id, fields in claimed + [x for _, entries in fresh or [] for x in entries]:
                try:
                    sent = await handle(db, http, json.loads(fields["data"]))
                except Exception as err:
                    # shortcut: 계속 실패하는 이벤트는 60초마다 다시 시도된다. 많아지면 재시도 횟수를 보고 버린다
                    print(f"푸시 실패 {entry_id}: {err!r}", flush=True)
                    continue
                await r.xack(EVENTS, GROUP, entry_id)
                if sent:
                    print(f"푸시 {sent}건 {entry_id}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
