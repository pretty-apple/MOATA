"""로그인·권한. DB·Redis가 필요한 것은 DATABASE_URL이 있을 때만 (compose 컨테이너 안에서)."""
import asyncio
import os
import time
import uuid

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


@pytest.fixture
def conn():
    import psycopg
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as c:
        yield c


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


def test_kakao_outage_is_not_a_login_problem(monkeypatch):
    import kakao
    monkeypatch.setenv("KAKAO_APP_ID", "1234")
    monkeypatch.setenv("KAKAO_REST_KEY", "k")

    def status_when(answer):
        monkeypatch.setattr(kakao, "client", httpx.AsyncClient(transport=httpx.MockTransport(answer)))
        for call in (lambda: kakao.user_id("t"), lambda: kakao.places("잠실", None, None)):
            with pytest.raises(kakao.HTTPException) as err:
                asyncio.run(call())
            yield err.value.status_code

    def timeout(req):
        raise httpx.ReadTimeout("느림", request=req)
    assert list(status_when(timeout)) == [502, 502]
    assert list(status_when(lambda req: httpx.Response(503))) == [502, 502]
    assert next(status_when(lambda req: httpx.Response(401))) == 401  # 진짜 만료만 다시 로그인


@needs_db
def test_kakao_login_refresh_rotates(monkeypatch, live, conn):
    import kakao
    uid, push = f"kakao:test-{uuid.uuid4().hex}", f"ExponentPushToken[{uuid.uuid4().hex}]"  # 동시에 돌려도 안 겹치게

    async def fake_user_id(token):
        return uid
    monkeypatch.setattr(kakao, "user_id", fake_user_id)
    client = live
    try:
        first = client.post("/api/auth/kakao", json={"access_token": "t"}).json()
        assert auth.verify(first["access_token"])["role"] == "passenger"
        second = client.post("/api/auth/refresh", json={"refresh_token": first["refresh_token"]})
        assert second.status_code == 200
        assert client.post("/api/auth/refresh", json={"refresh_token": first["refresh_token"]}).status_code == 401  # 한 번만

        h = bearer(uid, "passenger")
        assert client.put("/api/me/push-token", json={"token": push}, headers=h).status_code == 204
        assert client.put("/api/me/push-token", json={"token": "not-a-token"}, headers=h).status_code == 422
        saved = "select push_token from users where user_id = %s"
        assert conn.execute(saved, (uid,)).fetchone() == (push,)

        client.post("/api/auth/logout", json={"refresh_token": second.json()["refresh_token"]})
        assert client.post("/api/auth/refresh", json={"refresh_token": second.json()["refresh_token"]}).status_code == 401
        assert conn.execute(saved, (uid,)).fetchone() == (None,)  # 로그아웃한 폰에는 푸시가 안 간다
    finally:
        conn.execute("delete from users where user_id = %s", (uid,))


@needs_db
def test_push_token_moves_to_last_user_of_the_phone(live, conn):
    a, b, other = (f"kakao:test-{uuid.uuid4().hex}" for _ in range(3))
    phone, phone2 = (f"ExponentPushToken[{uuid.uuid4().hex}]" for _ in range(2))
    try:
        for u in (a, b, other):
            conn.execute("insert into users (user_id) values (%s)", (u,))
        for u, token in ((other, phone2), (a, phone), (b, phone)):  # a가 로그아웃 없이 앱을 지워도 b만 받는다
            assert live.put("/api/me/push-token", json={"token": token}, headers=bearer(u, "passenger")).status_code == 204
        got = dict(conn.execute("select user_id, push_token from users where user_id = any(%s)", ([a, b, other],)).fetchall())
        assert got == {a: None, b: phone, other: phone2}
    finally:
        conn.execute("delete from users where user_id = any(%s)", ([a, b, other],))


@needs_db
def test_requests_with_same_first_8_chars_both_saved(monkeypatch, live, conn):
    import api
    import redis
    from common import POOL, REDIS_URL, req_key
    head = uuid.uuid4().hex[:8]
    ids = [uuid.UUID(head + uuid.uuid4().hex[8:]) for _ in range(2)]
    left = iter(ids)
    monkeypatch.setattr(api.uuid, "uuid4", lambda: next(left))
    body = {"lat": 37.5, "lng": 127.0, "dest_lat": 37.4, "dest_lng": 127.1}
    try:
        assert [live.post("/api/requests", json=body, headers=bearer("lt:t", "passenger")).status_code for _ in ids] == [201, 201]
    finally:
        made = [head] + [i.hex for i in ids]
        r = redis.from_url(REDIS_URL)
        r.zrem(POOL, *made)
        r.delete(*map(req_key, made))
        conn.execute("delete from ride_requests where request_id = any(%s)", (made,))


@needs_db
def test_only_members_confirm(live, conn):
    import redis
    from common import REDIS_URL, group_key
    gid = f"authtest-{uuid.uuid4().hex}"
    r = redis.from_url(REDIS_URL, decode_responses=True)
    r.hset(group_key(gid), mapping={"members": "r1,r2", "users": "kakao:a,kakao:b", "lat": 37.5, "lng": 127.0})
    try:
        assert live.post(f"/api/groups/{gid}/confirm", headers=bearer("kakao:c", "passenger")).status_code == 403
        assert live.post(f"/api/groups/{gid}/confirm", headers=bearer("kakao:a", "passenger")).status_code == 200
    finally:
        r.delete(group_key(gid))
        conn.execute("delete from trips where group_id = %s", (gid,))
