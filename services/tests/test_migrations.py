"""마이그레이션을 빈 DB에 올리고 내리고 다시 올린다. Postgres가 있어야 돈다 (DATABASE_URL)."""
import os
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def test_upgrade_downgrade_upgrade(monkeypatch):
    import psycopg
    from alembic import command
    from alembic.config import Config

    base = os.environ["DATABASE_URL"]
    name = f"test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f"create database {name}")
    url = base.rsplit("/", 1)[0] + "/" + name
    monkeypatch.setenv("DATABASE_URL", url)
    cfg = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    try:
        command.upgrade(cfg, "head")
        with psycopg.connect(url) as conn:
            conn.execute("insert into confirmed_groups (group_id, members, pickup) values ('g1', '{a,b}', 'SRID=4326;POINT(127.07 37.51)')")
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")  # 내린 뒤 다시 올라가야 한다
        with psycopg.connect(url) as conn:
            assert conn.execute("select count(*) from confirmed_groups").fetchone() == (0,)
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f"drop database {name} with (force)")
