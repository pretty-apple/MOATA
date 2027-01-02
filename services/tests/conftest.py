import os
import uuid
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest

SECRET = "test-secret-test-secret-test-secret"
os.environ["TEST_ROUTES"] = "1"
os.environ.pop("ITS_API_KEY", None)
os.environ.pop("NAV_TRAFFIC", None)
os.environ.pop("SEOUL_API_KEY", None)


_templates = {}  # 관리 DB 주소 → 마이그레이션을 마친 템플릿 DB 이름


def _admin(base, query, *args):
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(query, args or None)


def _db_url(base, name):
    return base.rsplit("/", 1)[0] + "/" + name


def _template(base):
    """pytest 프로세스마다 한 번만 마이그레이션한다."""
    if base not in _templates:
        from alembic import command
        from alembic.config import Config
        name = f"template_{uuid.uuid4().hex[:8]}"
        _admin(base, f"create database {name}")
        try:
            os.environ["DATABASE_URL"] = _db_url(base, name)
            try:
                command.upgrade(Config(str(Path(__file__).parents[1] / "alembic.ini")), "head")
            finally:
                os.environ["DATABASE_URL"] = base
            # 접속이 남아 있으면 복사할 수 없다. 마이그레이션 엔진의 풀이 연결 하나를 쥐고 있다
            _admin(base, "select pg_terminate_backend(pid, 5000) from pg_stat_activity where datname = %s", name)
        except BaseException:
            _admin(base, f"drop database {name} with (force)")
            raise
        _templates[base] = name
    return _templates[base]


@contextmanager
def temp_db():
    base = os.environ["DATABASE_URL"]
    template = _template(base)
    name = f"test_{uuid.uuid4().hex[:8]}"
    _admin(base, f"create database {name} template {template}")
    try:
        yield _db_url(base, name)
    finally:
        _admin(base, f"drop database {name} with (force)")


def pytest_sessionfinish():
    while _templates:
        base, name = _templates.popitem()
        _admin(base, f"drop database {name} with (force)")


@pytest.fixture(scope="module")
def url():
    with temp_db() as url:
        yield url


class Api:
    def __init__(self, client, conn):
        self.client, self.conn = client, conn

    def __call__(self, method, path, token=None, status=200, error=None, **kw):
        headers = {**({"Authorization": f"Bearer {token}"} if token else {}), **kw.pop("headers", {})}
        res = self.client.request(method, "/api/v1" + path, headers=headers, **kw)
        body = res.json()
        assert (res.status_code, body["error"]) == (status, error), body
        return body["data"]

    def sql(self, query, *args):
        cur = self.conn.execute(query, args)
        return cur.fetchall() if cur.description else None


@pytest.fixture(scope="session")
def api():
    if not os.getenv("DATABASE_URL") or not os.getenv("REDIS_URL"):
        pytest.skip("Postgres나 Redis 없음")
    from fastapi.testclient import TestClient

    import api as server
    from core.db import db
    before = os.environ.get("JWT_SECRET")
    os.environ["JWT_SECRET"] = SECRET
    try:
        with temp_db() as url, psycopg.connect(url, autocommit=True) as conn:
            db.conninfo = url
            with TestClient(server.app, raise_server_exceptions=False) as client:
                yield Api(client, conn)
    finally:
        os.environ.pop("JWT_SECRET") if before is None else os.environ.update(JWT_SECRET=before)


@pytest.fixture(autouse=True)
def no_fakes(monkeypatch):
    from boarding import shares, voice
    from payments import pg
    monkeypatch.setattr(pg, "FAKE", False)
    monkeypatch.setattr(voice, "FAKE", False)
    monkeypatch.setattr(shares, "FAKE_SAFE_NUMBER", False)


@pytest.fixture
def redis_():
    if not os.getenv("REDIS_URL"):
        pytest.skip("Redis 없음")
    import redis
    return redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
