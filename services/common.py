"""모든 서비스가 같이 쓰는 설정과 Redis 키 이름."""
import os

import redis.asyncio as redis

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://nmm:nmm_local@localhost:5432/nmm")
HOLD_SECONDS = int(os.getenv("HOLD_SECONDS", "60"))

# Redis 키
POOL = "pool:geo"          # 대기 풀 (GEO). member = 요청 id
EVENTS = "events"          # Pub/Sub 채널. realtime 서버가 앱으로 넘긴다
def req_key(rid): return f"req:{rid}"        # 요청 내용 (hash)
def hold_key(rid): return f"hold:{rid}"      # 임시 확보 (SET NX EX)
def group_key(gid): return f"group:{gid}"    # 동의 기다리는 조 (hash, TTL)


def get_redis():
    return redis.from_url(REDIS_URL, decode_responses=True)
