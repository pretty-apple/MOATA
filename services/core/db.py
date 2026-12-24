"""api가 쓰는 Postgres 연결 풀. api.py의 lifespan이 열고 닫는다."""
from psycopg_pool import AsyncConnectionPool

from core.config import database_url

# 요청마다 Postgres 연결을 새로 열면 확정이 몰릴 때 느려지고 연결 한도(100)에 걸린다. 미리 열어 두고 돌려 쓴다.
db = AsyncConnectionPool(database_url(), min_size=2, max_size=10, open=False)
