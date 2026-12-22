import asyncio
import os
import uuid

import pytest

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def test_schema_concurrent(monkeypatch):
    import psycopg
    from psycopg_pool import AsyncConnectionPool

    import api

    schema = f"test_{uuid.uuid4().hex[:8]}"
    url = os.environ["DATABASE_URL"]
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"create schema {schema}")

    async def run():
        pool = AsyncConnectionPool(url, min_size=5, max_size=5, open=False,
                                   kwargs={"options": f"-c search_path={schema},public"})
        monkeypatch.setattr(api, "db", pool)
        await pool.open()
        try:
            await asyncio.gather(*[api.ensure_schema() for _ in range(5)])  # api 파드 5개가 동시에 뜬 경우
        finally:
            await pool.close()

    try:
        asyncio.run(run())
    finally:
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(f"drop schema {schema} cascade")
