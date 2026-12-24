"""합승 신청 → 대기 풀, 조 확정 → Postgres."""
import json
import time
import uuid

from fastapi import HTTPException

from core.db import db
from core.redis import EVENTS, POOL, group_key, hold_key, r, req_key
from rides.schemas import RideRequest


async def create_request(req: RideRequest):
    rid = uuid.uuid4().hex[:8]
    await r.hset(req_key(rid), mapping={**req.model_dump(), "created": time.time()})
    await r.geoadd(POOL, (req.lng, req.lat, rid))
    return {"request_id": rid}


async def confirm_group(gid: str):
    group = await r.hgetall(group_key(gid))
    if not group:
        raise HTTPException(410, "확보 시간이 지났어요. 다시 배정을 기다려 주세요.")
    members = group["members"].split(",")
    async with db.connection() as conn:
        cur = await conn.execute(
            "insert into confirmed_groups (group_id, members, pickup)"
            " values (%s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography)"
            " on conflict do nothing returning group_id",
            (gid, members, float(group["lng"]), float(group["lat"])),
        )
        if await cur.fetchone() is None:
            raise HTTPException(409, "이미 확정된 조예요.")
    # DB에 남긴 다음에 Redis를 정리한다. 순서가 반대면 실패 시 확정이 사라진다.
    await r.zrem(POOL, *members)
    await r.delete(group_key(gid), *[hold_key(m) for m in members], *[req_key(m) for m in members])
    await r.publish(EVENTS, json.dumps({"type": "group.confirmed", "group_id": gid}))
    return {"confirmed": gid, "members": members}
