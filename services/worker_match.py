"""동승 매칭 워커 (AI②): 30초마다 대기 풀 → 조 편성 → 임시 확보 → 이벤트 스트림으로 제안.

임시 확보는 SET NX EX. 기한 안에 확정이 안 되면 키가 저절로 사라지고,
그 사람은 대기 풀에 그대로 있으므로 다음 차례에 다시 배정된다.
"""
import asyncio
import os
import time
import uuid

from prometheus_client import start_http_server

import metrics
from common import EVENTS, EVENTS_MAXLEN, HOLD_SECONDS, POOL, event, get_redis, group_key, hold_key, req_key
from matching import form_groups

INTERVAL = int(os.getenv("MATCH_INTERVAL", "30"))


async def tick(r):
    # 사람마다 따로 부르면 왕복이 2N번이라, 한 번에 묶어 보낸다 (pipeline)
    ids = await r.zrange(POOL, 0, -1)
    pipe = r.pipeline(transaction=False)
    for rid in ids:
        pipe.exists(hold_key(rid))
        pipe.hgetall(req_key(rid))
    replies = await pipe.execute()
    waiting = [{"id": rid, "user": fields.pop("user", ""), **{k: float(v) for k, v in fields.items()}}
               for rid, held, fields in zip(ids, replies[::2], replies[1::2])
               if not held and fields]  # 이미 다른 조에 확보된 사람은 뺀다
    by_id = {q["id"]: q for q in waiting}

    formed = 0
    for members in form_groups(waiting):
        gid = uuid.uuid4().hex[:8]
        pipe = r.pipeline(transaction=False)
        for m in members:
            pipe.set(hold_key(m), gid, nx=True, ex=HOLD_SECONDS)
        got = await pipe.execute()
        if not all(got):  # 한 명이라도 못 잡으면 잡은 것도 푼다
            held = [m for m, ok in zip(members, got) if ok]
            if held:
                await r.delete(*[hold_key(m) for m in held])
            continue
        first = by_id[members[0]]
        pipe = r.pipeline(transaction=False)
        users = [by_id[m]["user"] for m in members]  # realtime·푸시가 이 사람들에게만 보낸다
        pipe.hset(group_key(gid), mapping={
            "members": ",".join(members), "users": ",".join(users), "lat": first["lat"], "lng": first["lng"]})
        pipe.expire(group_key(gid), HOLD_SECONDS)
        pipe.xadd(EVENTS, event({"type": "group.proposed", "group_id": gid, "members": members, "users": users,
                                 "expires_in": HOLD_SECONDS}), maxlen=EVENTS_MAXLEN, approximate=True)
        await pipe.execute()
        formed += 1
    return len(waiting), formed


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
