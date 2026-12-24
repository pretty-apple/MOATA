"""/api/v1 공통 규칙: 응답 형식, 오류 코드, 앱별 토큰 (노션 API 명세서의 "공통 규칙")."""
import re
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.testclient import TestClient

from core import auth, http
from core.auth import Admin, Customer, Driver, create_access_token
from core.idempotency import IdempotencyKey, fingerprint

SECRET = "test-secret-test-secret-test-secret"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", SECRET)

    async def alive(app, user_id, sid): pass  # 세션 확인은 test_accounts.py에서 실제 DB로 본다
    monkeypatch.setattr(auth, "check_session", alive)
    router = APIRouter(prefix="/api/v1/customer/things")

    @router.post("", status_code=201)
    async def create(request: Request, user: Customer) -> http.Envelope[dict]:
        return http.ok(request, {"owner": user}, "만들었습니다.")

    @router.get("/{n}")
    async def read(request: Request, n: int) -> http.Envelope[dict]:
        if n == 0:
            raise http.ApiError(409, "ACTIVE_CALL_EXISTS", "진행 중인 호출이 있습니다.")
        if n == 1:
            raise RuntimeError("비밀이 든 내부 오류")
        return http.ok(request, {"n": n}, "조회했습니다.")

    @router.post("/{n}/pay")
    async def pay(request: Request, n: int, key: IdempotencyKey, body: dict) -> http.Envelope[str]:
        return http.ok(request, await fingerprint(request), "결제했습니다.")

    app = FastAPI()
    http.install(app)
    app.include_router(router)

    @app.get("/api/v1/driver/me")
    async def driver(user: Driver): return user

    @app.get("/api/v1/admin/me")
    async def admin(user: Admin): return user

    @app.get("/api/old/{n}")
    async def old(n: int): return n

    return TestClient(app, raise_server_exceptions=False)


def bearer(app, subject="mem_42"):
    return {"Authorization": f"Bearer {create_access_token(app, subject, "ses_1")[0]}"}


def failed(res, status, error):
    body = res.json()
    assert set(body) == {"status_code", "timestamp", "path", "message", "data", "error"}
    assert (res.status_code, body["status_code"], body["data"], body["error"]) == (status, status, None, error)
    return body


def test_success_envelope(client):
    res = client.post("/api/v1/customer/things", headers=bearer("customer"))
    body = res.json()
    assert res.status_code == 201
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", body.pop("timestamp"))
    assert body == {"status_code": 201, "path": "/api/v1/customer/things", "message": "만들었습니다.",
                    "data": {"owner": "mem_42"}, "error": None}
    assert client.get("/api/v1/customer/things/5").json()["status_code"] == 200


def test_error_envelope(client):
    assert failed(client.get("/api/v1/customer/things/0"), 409, "ACTIVE_CALL_EXISTS")["message"] == "진행 중인 호출이 있습니다."
    failed(client.get("/api/v1/customer/things/abc"), 400, "INVALID_REQUEST")  # FastAPI 기본값은 422
    failed(client.get("/api/v1/customer/nothing"), 404, "NOT_FOUND")
    body = failed(client.get("/api/v1/customer/things/1"), 500, "INTERNAL_SERVER_ERROR")
    assert "비밀" not in body["message"]


def test_idempotency_key_header(client):
    def pay(n, body, key="6d2f6a1e-2b0c-4b7e-9a57-0d0c7d5e8f11"):
        return client.post(f"/api/v1/customer/things/{n}/pay", json=body, headers={"Idempotency-Key": key} if key else {})
    failed(pay(1, {"a": 1}, key=None), 400, "INVALID_REQUEST")
    failed(pay(1, {"a": 1}, key="not-a-uuid"), 400, "INVALID_REQUEST")
    first = pay(1, {"a": 1}).json()["data"]
    assert pay(1, {"a": 1}).json()["data"] == first
    assert first not in (pay(1, {"a": 2}).json()["data"], pay(2, {"a": 1}).json()["data"])


def test_old_paths_keep_fastapi_errors(client):
    assert client.get("/api/old/abc").status_code == 422
    assert client.get("/api/none").json() == {"detail": "Not Found"}


def test_tokens_do_not_cross_apps(client):
    paths = {"driver": "/api/v1/driver/me", "admin": "/api/v1/admin/me"}
    for app, path in paths.items():
        assert client.get(path, headers=bearer(app, "x_1")).json() == "x_1"
        for other in {"customer", "driver", "admin"} - {app}:
            failed(client.get(path, headers=bearer(other)), 401, "UNAUTHORIZED")


def test_bad_tokens(client):
    now = datetime.now(timezone.utc)
    good = {"sub": "mem_42", "aud": "customer", "sid": "ses_1", "exp": now + timedelta(hours=1)}
    bad = [
        jwt.encode({**good, "exp": now - timedelta(seconds=1)}, SECRET, "HS256"),  # 만료
        jwt.encode(good, "other-secret-other-secret-other-secret", "HS256"),       # 다른 키
        jwt.encode({k: v for k, v in good.items() if k != "exp"}, SECRET, "HS256"),  # 만료 시각 없음
        jwt.encode({k: v for k, v in good.items() if k != "sid"}, SECRET, "HS256"),  # 세션 번호 없음
        jwt.encode(good, None, "none"),                                            # 서명 없음
        "abc",
    ]
    for token in bad:
        failed(client.post("/api/v1/customer/things", headers={"Authorization": f"Bearer {token}"}), 401, "UNAUTHORIZED")
    failed(client.post("/api/v1/customer/things"), 401, "UNAUTHORIZED")


def test_access_token_lasts_an_hour(client):
    _, expires_at = create_access_token("customer", "mem_42", "ses_1")
    assert abs(expires_at - datetime.now(timezone.utc) - timedelta(hours=1)) < timedelta(seconds=5)


@pytest.mark.parametrize("secret", [None, "", "short"])
def test_weak_secret_is_refused(monkeypatch, secret):
    monkeypatch.delenv("JWT_SECRET", raising=False)
    if secret is not None:
        monkeypatch.setenv("JWT_SECRET", secret)
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        create_access_token("customer", "mem_42", "ses_1")


def test_new_paths_follow_spec():
    import api
    old = {"/api/health", "/api/requests", "/api/groups/{gid}/confirm"}
    new = set(api.app.openapi()["paths"]) - old
    assert all(re.match(r"/api/v1/(customer|driver|admin)/", p) for p in new), new


def test_api_uses_common_errors():
    import api
    failed(TestClient(api.app).get("/api/v1/customer/nothing"), 404, "NOT_FOUND")
