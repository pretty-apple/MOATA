"""API 서버: 로그인, 합승 신청 → 대기 풀, 조 확정 → Postgres, 장소 검색."""
import os
import secrets
import time
import uuid
from typing import Literal

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

import auth
import kakao
import metrics
from common import EVENTS, EVENTS_MAXLEN, POOL, database_url, event, get_redis, group_key, hold_key, req_key

r = get_redis()
# 요청마다 Postgres 연결을 새로 열면 확정이 몰릴 때 느려지고 연결 한도(100)에 걸린다. 미리 열어 두고 돌려 쓴다.
db = AsyncConnectionPool(database_url(), min_size=2, max_size=10, open=False)
POINT = "ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography"  # 인자 순서: 경도, 위도


@asynccontextmanager
async def lifespan(app):
    await db.open()  # 테이블은 배포 전에 마이그레이션(alembic upgrade head)이 만든다
    yield
    await db.close()
    await kakao.client.aclose()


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


# --- 로그인 (⑪ 카카오 + 우리 JWT) ---

class KakaoLogin(BaseModel):
    access_token: str = Field(min_length=1, max_length=500)


class Refresh(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=100)


class LoadtestLogin(BaseModel):
    sub: str = Field(pattern=r"^[\w-]{1,40}$")
    role: Literal["passenger", "driver", "loadtest"] = "passenger"


class PushToken(BaseModel):
    token: str = Field(pattern=r"^Expo(nent)?PushToken\[[^\]]+\]$", max_length=200)


def refresh_key(token): return f"refresh:{token}"


async def tokens(uid: str, role: str) -> dict:
    refresh = secrets.token_urlsafe(32)
    await r.set(refresh_key(refresh), uid, ex=auth.REFRESH_SECONDS)
    return {"access_token": auth.issue(uid, role), "refresh_token": refresh, "expires_in": auth.ACCESS_SECONDS}


@app.post("/api/auth/kakao")
async def login_kakao(body: KakaoLogin):
    uid = await kakao.user_id(body.access_token)
    async with db.connection() as conn:  # 처음이면 승객으로 가입
        cur = await conn.execute(
            "insert into users (user_id) values (%s) on conflict (user_id) do update set user_id = excluded.user_id returning role", (uid,))
        (role,) = await cur.fetchone()
    return await tokens(uid, role)


@app.post("/api/auth/refresh")
async def refresh(body: Refresh):
    uid = await r.getdel(refresh_key(body.refresh_token))  # 한 번 쓰면 바뀐다. 훔친 토큰을 계속 쓸 수 없다
    if uid is None:
        raise HTTPException(401, "다시 로그인해 주세요.")
    async with db.connection() as conn:
        row = await (await conn.execute("select role from users where user_id = %s", (uid,))).fetchone()
    if row is None:
        raise HTTPException(401, "다시 로그인해 주세요.")
    return await tokens(uid, row[0])  # 운영자가 바꾼 역할(기사 승인)이 여기서 반영된다


@app.post("/api/auth/logout", status_code=204)
async def logout(body: Refresh):
    key = refresh_key(body.refresh_token)
    if uid := await r.get(key):
        # 이 폰에 알림이 더 가지 않게 한다. 토큰보다 먼저 지워야 실패했을 때 다시 로그아웃할 수 있다
        # shortcut: 푸시 주소는 사용자당 하나라, 폰 두 대를 쓰면 다른 폰 알림도 앱을 다시 켤 때까지 끊긴다. 여러 기기를 지원할 때 기기별 표로 나눈다
        async with db.connection() as conn:
            await conn.execute("update users set push_token = null where user_id = %s", (uid,))
        await r.delete(key)


@app.post("/api/auth/loadtest")
async def login_loadtest(body: LoadtestLogin):
    """k6·시뮬레이터는 카카오 로그인을 못 해서 쓰는 가짜 로그인. LOADTEST_AUTH=1일 때만 있고, 실서비스는 꺼 둔다."""
    if os.getenv("LOADTEST_AUTH") != "1":
        raise HTTPException(404)
    return {"access_token": auth.issue(f"lt:{body.sub}", body.role), "expires_in": auth.ACCESS_SECONDS}


@app.put("/api/me/push-token", status_code=204)
async def set_push_token(body: PushToken, user: dict = Depends(auth.current_user)):
    async with db.connection() as conn:
        # 폰 하나의 알림은 마지막에 로그인한 사람만 받는다: 같은 주소가 남은 다른 사용자에게서는 지운다
        await conn.execute(
            "update users set push_token = case when user_id = %(uid)s then %(token)s end where user_id = %(uid)s or push_token = %(token)s",
            {"uid": user["sub"], "token": body.token})


# --- 장소 검색 (⑨ 카카오 로컬). 키를 앱에 넣지 않으려고 api가 대신 부른다 ---

@app.get("/api/places")
async def places(q: str = Query(min_length=1, max_length=50), lat: float | None = None, lng: float | None = None,
                 user: dict = Depends(auth.current_user)):
    return await kakao.places(q, lat, lng)


# --- 합승 ---

@app.post("/api/requests", status_code=201)
async def create_request(req: RideRequest, user: dict = Depends(auth.current_user)):
    rid = uuid.uuid4().hex  # 자르면 신청이 쌓일수록 겹쳐서 저장이 실패한다
    # 수요 예측이 쓸 기록. Redis보다 먼저 남겨야 대기 풀에만 있고 기록은 없는 신청이 생기지 않는다
    async with db.connection() as conn:
        await conn.execute(
            f"insert into ride_requests (request_id, origin, dest) values (%s, {POINT}, {POINT})",
            (rid, req.lng, req.lat, req.dest_lng, req.dest_lat),
        )
    await r.hset(req_key(rid), mapping={**req.model_dump(), "created": time.time(), "user": user["sub"]})
    await r.geoadd(POOL, (req.lng, req.lat, rid))
    return {"request_id": rid}


@app.post("/api/groups/{gid}/confirm")
async def confirm_group(gid: str, user: dict = Depends(auth.current_user)):
    group = await r.hgetall(group_key(gid))
    if not group:
        raise HTTPException(410, "확보 시간이 지났어요. 다시 배정을 기다려 주세요.")
    members = group["members"].split(",")
    users = group["users"].split(",")
    if user["sub"] not in users and user["role"] not in auth.WATCHERS:
        raise HTTPException(403, "내 조가 아니에요.")
    async with db.connection() as conn, conn.transaction():  # 조와 조원은 같이 남거나 같이 안 남는다
        cur = await conn.execute(
            f"insert into trips (group_id, pickup) values (%s, {POINT}) on conflict do nothing returning group_id",
            (gid, float(group["lng"]), float(group["lat"])),
        )
        if await cur.fetchone() is None:
            raise HTTPException(409, "이미 확정된 조예요.")
        async with conn.cursor() as cur:
            await cur.executemany("insert into trip_members (group_id, request_id) values (%s, %s)", [(gid, m) for m in members])
    # DB에 남긴 다음에 Redis를 정리한다. 순서가 반대면 실패 시 확정이 사라진다.
    await r.zrem(POOL, *members)
    await r.delete(group_key(gid), *[hold_key(m) for m in members], *[req_key(m) for m in members])
    await r.xadd(EVENTS, event({"type": "group.confirmed", "group_id": gid, "users": users}), maxlen=EVENTS_MAXLEN, approximate=True)
    return {"confirmed": gid, "members": members}

