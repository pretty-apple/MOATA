"""모든 서비스가 같이 쓰는 설정과 Redis 키 이름."""
import json
import os
from urllib.parse import quote

import redis.asyncio as redis

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
HOLD_SECONDS = int(os.getenv("HOLD_SECONDS", "60"))

# Redis 키
POOL = "pool:geo"          # 대기 풀 (GEO). member = 요청 id
EVENTS = "events"          # 이벤트 스트림 (Redis Streams). realtime 파드는 각자 전부 읽고, 푸시 워커는 소비자 그룹으로 나눠 읽는다
EVENTS_MAXLEN = 10000      # 오래된 이벤트는 대략 이 개수에서 잘라낸다
def req_key(rid): return f"req:{rid}"        # 요청 내용 (hash)
def hold_key(rid): return f"hold:{rid}"      # 임시 확보 (SET NX EX)
def group_key(gid): return f"group:{gid}"    # 동의 기다리는 조 (hash, TTL)


def database_url():
    """로컬은 DATABASE_URL 하나로, AWS는 비밀번호를 Secrets Manager에서 따로 받아 조립한다."""
    if url := os.getenv("DATABASE_URL"):
        return url
    if not os.getenv("DB_HOST"):
        return "postgresql://nmm:nmm_local@localhost:5432/nmm"
    user = quote(os.environ["DB_USER"], safe="")
    password = quote(os.environ["DB_PASSWORD"], safe="")  # 특수문자가 주소를 깨지 않게
    port = os.getenv("DB_PORT", "5432")
    name = os.getenv("DB_NAME", "nmm")
    return f"postgresql://{user}:{password}@{os.environ['DB_HOST']}:{port}/{name}"


def event(e: dict) -> dict:
    """XADD에 넣을 필드. 쓰는 곳: r.xadd(EVENTS, event({...}), maxlen=EVENTS_MAXLEN, approximate=True)"""
    return {"data": json.dumps(e)}


async def loadtest_token(http, sub: str, role: str) -> str:
    """시뮬레이터·부하 테스트용 로그인 (api에 LOADTEST_AUTH=1일 때만 열림). http는 API_URL 기준 httpx 클라이언트."""
    res = await http.post("/auth/loadtest", json={"sub": sub, "role": role})
    res.raise_for_status()
    return res.json()["access_token"]


def get_redis():
    return redis.from_url(REDIS_URL, decode_responses=True)
