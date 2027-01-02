import importlib
import os
import subprocess
import sys

from core import config


def load(monkeypatch, **env):
    for k in ["DATABASE_URL", "DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD"]:
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return importlib.reload(config)


def test_database_url_prefers_full_url(monkeypatch):
    c = load(monkeypatch, DATABASE_URL="postgresql://a:b@h:1/d", DB_HOST="x")
    assert c.database_url() == "postgresql://a:b@h:1/d"


def test_database_url_from_parts(monkeypatch):
    c = load(monkeypatch, DB_HOST="db.internal", DB_USER="nmm", DB_PASSWORD="pw")
    assert c.database_url() == "postgresql://nmm:pw@db.internal:5432/nmm"


def test_database_url_escapes_password(monkeypatch):
    c = load(monkeypatch, DB_HOST="h", DB_USER="nmm", DB_PASSWORD="p@ss/w:rd#")
    assert c.database_url() == "postgresql://nmm:p%40ss%2Fw%3Ard%23@h:5432/nmm"


def test_routes_have_prefix():
    import api
    import realtime
    api_paths = set(api.app.openapi()["paths"])
    assert {"/api/health", "/api/requests", "/api/groups/{gid}/confirm"} <= api_paths
    assert "/requests" not in api_paths
    assert "/admin" in {getattr(r, "path", None) for r in api.app.routes}
    assert {"/ws", "/ws-health"} <= {r.path for r in realtime.app.routes}


def test_test_routes_are_closed_by_default():
    code = ("import api, realtime; paths = {getattr(r, 'path', None) for r in [*api.app.routes, *realtime.app.routes]};"
            " print(*sorted(p for p in paths if p in ('/api/requests', '/api/groups/{gid}/confirm', '/ws', '/ws-health', '/api/health')))")
    env = {k: v for k, v in os.environ.items() if k != "TEST_ROUTES"}
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True)
    assert done.stdout.split() == ["/api/health", "/ws-health"]
