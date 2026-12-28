import os
import uuid
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest

SECRET = "test-secret-test-secret-test-secret"
os.environ.pop("ITS_API_KEY", None)
os.environ.pop("NAV_TRAFFIC", None)


@contextmanager
def temp_db():
    from alembic import command
    from alembic.config import Config
    base = os.environ["DATABASE_URL"]
    name = f"test_{uuid.uuid4().hex[:8]}"
    url = base.rsplit("/", 1)[0] + "/" + name
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f"create database {name}")
    try:
        os.environ["DATABASE_URL"] = url
        try:
            command.upgrade(Config(str(Path(__file__).parents[1] / "alembic.ini")), "head")
        finally:
            os.environ["DATABASE_URL"] = base
        yield url
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f"drop database {name} with (force)")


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
