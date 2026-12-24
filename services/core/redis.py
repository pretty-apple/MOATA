"""Redis 연결과 키 이름."""
import logging

import redis.asyncio as redis

from core.config import REDIS_URL

POOL = "pool:geo"          # 대기 풀 (GEO). member = 요청 id
EVENTS = "events"          # Pub/Sub 채널. realtime 서버가 앱으로 넘긴다
# /api/v1 이벤트 채널. 옛 /ws는 EVENTS를 로그인 없이 모두에게 보내므로 섞지 않는다
STREAM_EVENTS = "events:v1"
REVOKED = "sessions:revoked"  # 폐기한 세션 번호. realtime이 받아 그 연결을 닫는다
def req_key(rid): return f"req:{rid}"        # 요청 내용 (hash)
def hold_key(rid): return f"hold:{rid}"      # 임시 확보 (SET NX EX)
def group_key(gid): return f"group:{gid}"    # 동의 기다리는 조 (hash, TTL)


def get_redis():
    return redis.from_url(REDIS_URL, decode_responses=True)


r = get_redis()  # api가 요청마다 돌려 쓴다. 실제 연결은 처음 쓸 때 열린다


async def forget(*keys: str) -> None:
    """DB 저장이 끝난 뒤의 정리. 실패해도 이미 끝난 일을 오류로 만들지 않는다 (만료 시각이 있는 키만 넘긴다)."""
    try:
        await r.delete(*keys)
    except Exception:
        logging.getLogger("uvicorn.error").exception("Redis 키를 지우지 못함")
