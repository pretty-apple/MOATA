"""모든 서비스가 같이 쓰는 설정과 Redis 키 이름."""
import os
from datetime import datetime, timezone
from urllib.parse import quote

import redis.asyncio as redis

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
HOLD_SECONDS = int(os.getenv("HOLD_SECONDS", "60"))

# Redis 키
POOL = "pool:geo"          # 대기 풀 (GEO). member = 요청 id
EVENTS = "events"          # Pub/Sub 채널. realtime 서버가 앱으로 넘긴다
# /api/v1 이벤트 채널. 옛 /ws는 EVENTS를 로그인 없이 모두에게 보내므로 섞지 않는다
STREAM_EVENTS = "events:v1"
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


def utc_z(at: datetime | None = None) -> str:
    """명세의 시각 표기: UTC, 초까지, 끝에 Z."""
    return (at or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_redis():
    return redis.from_url(REDIS_URL, decode_responses=True)
