import importlib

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
    assert "/admin" in {getattr(r, "path", None) for r in api.app.routes}  # 관리자 웹(web/)
    assert {"/ws", "/ws-health"} <= {r.path for r in realtime.app.routes}
