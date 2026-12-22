"""마이그레이션을 빈 DB에 올리고 내리고 다시 올린다. Postgres가 있어야 돈다 (DATABASE_URL)."""
import os
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def test_upgrade_moves_members_and_downgrade_restores(monkeypatch):
    import psycopg
    from alembic import command
    from alembic.config import Config

    base = os.environ["DATABASE_URL"]
    name = f"test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f"create database {name}")
    url = base.rsplit("/", 1)[0] + "/" + name
    monkeypatch.setenv("DATABASE_URL", url)
    cfg = Config(str(Path(__file__).parent / "alembic.ini"))
    try:
        command.upgrade(cfg, "0001")
        with psycopg.connect(url) as conn:
            conn.execute("insert into trips (group_id, members, pickup) values ('g1', '{b,a}', 'SRID=4326;POINT(127.07 37.51)')")

        command.upgrade(cfg, "head")
        with psycopg.connect(url) as conn:
            assert conn.execute("select request_id from trip_members order by 1").fetchall() == [("a",), ("b",)]
            conn.execute("insert into ride_requests (request_id, origin, dest) values ('a', 'SRID=4326;POINT(127 37)', 'SRID=4326;POINT(127.1 37.1)')")

        command.downgrade(cfg, "0001")
        with psycopg.connect(url) as conn:
            assert conn.execute("select members from trips").fetchone() == (["a", "b"],)

        command.upgrade(cfg, "head")  # 내린 뒤 다시 올라가야 한다
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f"drop database {name} with (force)")
