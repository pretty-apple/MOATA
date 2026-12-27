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


def tables(conn):
    names = [n for (n,) in conn.execute("select tablename from pg_tables where schemaname = 'public' and tablename <> 'spatial_ref_sys' order by 1")]
    return {n: sorted(map(str, conn.execute(f"select * from {n}").fetchall())) for n in names}


@pytest.fixture
def world(monkeypatch):
    """0012에 호출·기사·근무가 이미 있는 DB. move(버전)으로 올리고 내린다."""
    import psycopg
    from alembic import command
    from alembic.config import Config
    from conftest import temp_db
    from dispatch_world import World, install_clock
    with temp_db() as url, monkeypatch.context() as patch:
        patch.setenv("DATABASE_URL", url)
        config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
        with psycopg.connect(url, autocommit=True) as conn:
            install_clock(conn)
        with psycopg.connect(url, autocommit=True) as conn:
            w = World(conn).build()
            w.dsn, w.up, w.down = url, lambda to: command.upgrade(config, to), lambda to: command.downgrade(config, to)
            w.set("13:04:02")
            yield w


def test_dispatch_tables_keep_existing_data(world):
    w = world
    w.sql("delete from dispatch_pickup_policy")
    w.down("0012")
    w.add("outbox", event_type="t", entity_kind="CALL", entity_key="C-1042", state_version=7, payload="{}", dedupe_key="a")
    w.add("outbox", event_type="t", entity_kind="SHIFT", entity_key="S-V1", state_version=4, payload="{}", dedupe_key="b")
    before = tables(w.conn)
    w.up("head")
    assert w.sql("select state_version from calls order by call_id") == [(7,), (0,)] and w.one("select state_version from shifts") == 4
    w.down("0012")
    assert tables(w.conn) == before
    w.up("head")


@pytest.mark.parametrize("number, decision", [(1, None), (4, "ACCEPTED")])
def test_unclear_driver_request_stops_the_upgrade(world, number, decision):
    from sqlalchemy.exc import DBAPIError
    w = world
    w.sql("delete from dispatch_pickup_policy")
    w.down("0012")
    pid = w.add("proposals", pickup_at=w.at("13:10:00"), expires_at=w.at("13:04:10"), status="DRIVER_PENDING", route_plan="{}", entrance="동문")
    w.add("driver_requests", proposal_id=pid, attempt_no=number, shift_id="S-V1", requested_at=w.at("13:03:50"), expires_at=w.at("13:04:05"),
          decision=decision, replied_at=decision and w.at("13:04:00"))
    before = tables(w.conn)
    with pytest.raises(DBAPIError, match=pid):
        w.up("head")
    assert tables(w.conn) == before


def test_job_without_a_basis_is_searched_again(world):
    import test_dispatch_store as steps
    from psycopg.types.json import Jsonb

    from dispatch import search
    w = world
    w.down("0013")
    w.sql("insert into dispatch_jobs (job_id, request_body) values ('J17', %s)", Jsonb(w.j["request"]))
    w.sql("update calls set dispatch_job_id = 'J17', dispatch_generation = 1")
    w.up("head")
    assert steps.record(w)["outcome"] == "APPLIED"
    assert steps.ask_quote(w, w.quote())["error"] == "JOB_OUTDATED"
    w.set("13:05:00")
    assert steps.run(w, lambda c: search.waiting_calls(c)) == ["C-1042", "C-1043"]


@pytest.mark.parametrize("is_held, to", [(False, "0013"), (True, "0012")])
def test_work_in_progress_stops_the_downgrade(world, is_held, to):
    import test_dispatch_store as steps
    from sqlalchemy.exc import DBAPIError
    w = world
    steps.select_j17(w)
    if is_held:
        assert steps.hold(w)["outcome"] == "APPLIED"
    before = tables(w.conn)
    with pytest.raises(DBAPIError, match=w.pid() if is_held else "J17"):
        w.down(to)
    assert tables(w.conn) == before
