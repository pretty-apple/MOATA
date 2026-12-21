"""API 서버: 합승 신청 → 대기 풀, 조 확정 → Postgres."""
import json
import time
import uuid

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

import metrics
from common import EVENTS, database_url, POOL, get_redis, group_key, hold_key, req_key

r = get_redis()
# 요청마다 Postgres 연결을 새로 열면 확정이 몰릴 때 느려지고 연결 한도(100)에 걸린다. 미리 열어 두고 돌려 쓴다.
db = AsyncConnectionPool(database_url(), min_size=2, max_size=10, open=False)


@asynccontextmanager
async def lifespan(app):
    await db.open()
    await ensure_schema()
    yield
    await db.close()


app = FastAPI(title="nmm api", lifespan=lifespan)
app.add_api_route("/metrics", metrics.endpoint, include_in_schema=False)


@app.middleware("http")
async def record(request: Request, call_next):
    t0 = time.perf_counter()
    res = await call_next(request)
    route = request.scope.get("route")
    path = route.path if route else "other"  # /api/groups/{gid}/confirm 처럼 템플릿으로 묶어야 지표가 폭증하지 않는다
    if path != "/metrics":
        metrics.http_requests.labels(path, res.status_code).inc()
        metrics.http_seconds.labels(path).observe(time.perf_counter() - t0)
    return res


async def ensure_schema():
    """RDS에는 compose의 init 스크립트가 없으므로 시작할 때 스키마를 맞춘다 (여러 번 실행해도 같음)."""
    async with db.connection() as conn, conn.transaction():
        await conn.execute("select pg_advisory_xact_lock(42)")  # api 파드 여럿이 동시에 떠도 한 번에 하나만
        await conn.execute((Path(__file__).parent / "schema.sql").read_text(encoding="utf-8"))


class RideRequest(BaseModel):
    # 한국 범위 밖 좌표는 거절
    lat: float = Field(ge=33, le=39)
    lng: float = Field(ge=124, le=132)
    dest_lat: float = Field(ge=33, le=39)
    dest_lng: float = Field(ge=124, le=132)


@app.get("/api/health")  # ALB가 경로 앞부분을 떼지 않으므로 모든 경로를 /api 아래에 둔다
async def health():
    await r.ping()
    async with db.connection() as conn:
        await conn.execute("select 1")
    return {"ok": True}


@app.post("/api/requests", status_code=201)
async def create_request(req: RideRequest):
    rid = uuid.uuid4().hex[:8]
    await r.hset(req_key(rid), mapping={**req.model_dump(), "created": time.time()})
    await r.geoadd(POOL, (req.lng, req.lat, rid))
    return {"request_id": rid}


@app.post("/api/groups/{gid}/confirm")
async def confirm_group(gid: str):
    group = await r.hgetall(group_key(gid))
    if not group:
        raise HTTPException(410, "확보 시간이 지났어요. 다시 배정을 기다려 주세요.")
    members = group["members"].split(",")
    async with db.connection() as conn:
        cur = await conn.execute(
            "insert into trips (group_id, members, pickup)"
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

