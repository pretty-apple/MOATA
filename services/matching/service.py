"""대기 풀 → 조 편성 → 임시 확보 → 앱에 제안. worker_match가 한 차례씩 부른다."""
import json
import uuid

from core.config import HOLD_SECONDS
from core.redis import EVENTS, POOL, group_key, hold_key, req_key
from matching.rules import form_groups


async def tick(r):
    # 사람마다 따로 부르면 왕복이 2N번이라, 한 번에 묶어 보낸다 (pipeline)
    ids = await r.zrange(POOL, 0, -1)
    pipe = r.pipeline(transaction=False)
    for rid in ids:
        pipe.exists(hold_key(rid))
        pipe.hgetall(req_key(rid))
    replies = await pipe.execute()
    waiting = [{"id": rid, **{k: float(v) for k, v in fields.items()}}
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
        pipe.hset(group_key(gid), mapping={
            "members": ",".join(members), "lat": first["lat"], "lng": first["lng"]})
        pipe.expire(group_key(gid), HOLD_SECONDS)
        pipe.publish(EVENTS, json.dumps(
            {"type": "group.proposed", "group_id": gid, "members": members, "expires_in": HOLD_SECONDS}))
        await pipe.execute()
        formed += 1
    return len(waiting), formed
