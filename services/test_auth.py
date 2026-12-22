"""로그인·권한. DB·Redis가 필요한 것은 DATABASE_URL이 있을 때만 (compose 컨테이너 안에서)."""
import asyncio
import os
import time

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

import auth

needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres·Redis 없음")


@pytest.fixture(scope="module")
def live():
    """lifespan(DB 연결 풀)은 한 프로세스에서 한 번만 열 수 있어서 모듈에서 같이 쓴다."""
    import api
    with TestClient(api.app) as client:
        yield client


def bearer(sub, role):
    return {"Authorization": f"Bearer {auth.issue(sub, role)}"}


def test_token_roundtrip_and_rejects_bad():
    claims = auth.verify(auth.issue("kakao:1", "driver"))
    assert (claims["sub"], claims["role"]) == ("kakao:1", "driver")
    expired = jwt.encode({"sub": "kakao:1", "role": "passenger", "exp": int(time.time()) - 1}, auth.SECRET, algorithm="HS256")
    forged = jwt.encode({"sub": "kakao:1", "role": "operator", "exp": int(time.time()) + 60}, "other-secret-of-at-least-32-bytes!!", algorithm="HS256")
    for bad in (expired, forged, "", "garbage"):
        with pytest.raises(jwt.InvalidTokenError):
            auth.verify(bad)


def test_loadtest_login_is_off_unless_enabled(monkeypatch):
    import api
    client = TestClient(api.app)  # with 없이: lifespan(DB·Redis) 건너뜀
    monkeypatch.delenv("LOADTEST_AUTH", raising=False)
    assert client.post("/api/auth/loadtest", json={"sub": "x"}).status_code == 404
    monkeypatch.setenv("LOADTEST_AUTH", "1")
    res = client.post("/api/auth/loadtest", json={"sub": "x", "role": "loadtest"})
    assert auth.verify(res.json()["access_token"])["sub"] == "lt:x"
    assert client.post("/api/auth/loadtest", json={"sub": "x", "role": "operator"}).status_code == 422  # 운영자는 못 만든다


def test_protected_routes_need_token():
    import api
    client = TestClient(api.app)
    assert client.post("/api/requests", json={}).status_code == 401
    assert client.post("/api/groups/g/confirm").status_code == 401
    assert client.get("/api/places", params={"q": "잠실"}).status_code == 401
    assert client.post("/api/requests", json={}, headers={"Authorization": "Bearer garbage"}).status_code == 401


def test_kakao_token_must_be_for_our_app(monkeypatch):
    import kakao
    monkeypatch.setenv("KAKAO_APP_ID", "1234")
    answers = {"ours": {"id": 99, "app_id": 1234}, "theirs": {"id": 99, "app_id": 5678}}
    monkeypatch.setattr(kakao, "client", httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json=answers[req.headers["Authorization"].removeprefix("Bearer ")]))))
    assert asyncio.run(kakao.user_id("ours")) == "kakao:99"
    with pytest.raises(Exception) as err:
        asyncio.run(kakao.user_id("theirs"))
    assert err.value.status_code == 401


@needs_db
def test_kakao_login_refresh_rotates(monkeypatch, live):
    import kakao

    async def fake_user_id(token):
        return "kakao:test-refresh"
    monkeypatch.setattr(kakao, "user_id", fake_user_id)
    client = live
    first = client.post("/api/auth/kakao", json={"access_token": "t"}).json()
    assert auth.verify(first["access_token"])["role"] == "passenger"
    second = client.post("/api/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert second.status_code == 200
    assert client.post("/api/auth/refresh", json={"refresh_token": first["refresh_token"]}).status_code == 401  # 한 번만
    client.post("/api/auth/logout", json={"refresh_token": second.json()["refresh_token"]})
    assert client.post("/api/auth/refresh", json={"refresh_token": second.json()["refresh_token"]}).status_code == 401

    h = bearer("kakao:test-refresh", "passenger")
    assert client.put("/api/me/push-token", json={"token": "ExponentPushToken[abc]"}, headers=h).status_code == 204
    assert client.put("/api/me/push-token", json={"token": "not-a-token"}, headers=h).status_code == 422
    import psycopg
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        assert conn.execute("delete from users where user_id = 'kakao:test-refresh' returning push_token").fetchone() == ("ExponentPushToken[abc]",)


@needs_db
def test_only_members_confirm(live):
    import redis
    from common import REDIS_URL, group_key
    r = redis.from_url(REDIS_URL, decode_responses=True)
    r.hset(group_key("authtest"), mapping={"members": "r1,r2", "users": "kakao:a,kakao:b", "lat": 37.5, "lng": 127.0})
    try:
        assert live.post("/api/groups/authtest/confirm", headers=bearer("kakao:c", "passenger")).status_code == 403
        assert live.post("/api/groups/authtest/confirm", headers=bearer("kakao:a", "passenger")).status_code == 200
    finally:
        r.delete(group_key("authtest"))
        import psycopg
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            conn.execute("delete from trips where group_id = 'authtest'")
