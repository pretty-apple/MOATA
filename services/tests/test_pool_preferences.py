"""P04 기본 동승 조건. 라우터가 아직 api.py에 없어 시험용 앱에만 연결하고, DB·인증·연결 풀은 실제 서버의 것을 쓴다."""
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import psycopg
import pytest
from test_boarding import key, person
from test_matching_api import pool_call, stored

PATH = "/customer/me/pool-preferences"
DEFAULTS = {"taxi_type": "MEDIUM", "gender_rule": "SAME_GENDER", "max_size": 3, "walk_limit_minutes": 8, "wait_limit_minutes": 10,
            "detour_limit_minutes": 10}


@pytest.fixture
def pool(api):
    from conftest import Api
    from fastapi import FastAPI

    from accounts.pool_preferences import router
    from core import http
    app = FastAPI()
    http.install(app)
    app.include_router(router)

    def request(method, path, **kw):
        async def send():
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                return await client.request(method, path, **kw)
        return api.client.portal.call(send)  # DB 연결 풀을 연 이벤트 루프에서 실행한다
    return Api(SimpleNamespace(request=request), api.conn)


def read(pool, who):
    return pool("GET", PATH, who.token)


def edit(pool, who, status=200, error=None, headers=None, **changes):
    return pool("PATCH", PATH, who.token, status, error, json=changes, headers=headers or {})


def rows(api, *people):
    return api.sql("select member_id, taxi_type, gender_rule, max_size, walk_limit, wait_limit, detour_limit from ride_preferences"
                   " where member_id = any(%s) order by member_id", [p.id for p in people])


def saved_keys(api, who):
    return api.sql("select count(*) from idempotency_keys where user_id = %s", who.id)[0][0]


@pytest.mark.parametrize("method", ["GET", "PATCH"])
def test_only_a_logged_in_customer(api, pool, method):
    body = {"json": {"walk_limit_minutes": 3}} if method == "PATCH" else {}
    pool(method, PATH, None, 401, "UNAUTHORIZED", **body)
    pool(method, PATH, "abc", 401, "UNAUTHORIZED", **body)
    pool(method, PATH, person(api, "driver").token, 401, "UNAUTHORIZED", **body)
    gone = person(api, "customer")
    api.sql("update sessions set revoked_at = now() where member_id = %s", gone.id)
    pool(method, PATH, gone.token, 401, "UNAUTHORIZED", **body)
    assert rows(api, gone) == []


def test_reading_does_not_save(api, pool):
    me = person(api, "customer")
    assert read(pool, me) == read(pool, me) == DEFAULTS
    assert rows(api, me) == []


def test_first_partial_edit_fills_the_rest_with_defaults(api, pool):
    me = person(api, "customer")
    assert edit(pool, me, walk_limit_minutes=3) == {**DEFAULTS, "walk_limit_minutes": 3} == read(pool, me)
    assert rows(api, me) == [(me.id, "MEDIUM", "SAME_GENDER", 3, 3, 10, 10)]


def test_later_edit_changes_only_the_sent_fields(api, pool):
    me = person(api, "customer")
    edit(pool, me, walk_limit_minutes=3, max_size=2)
    assert edit(pool, me, wait_limit_minutes=20) == {**DEFAULTS, "walk_limit_minutes": 3, "max_size": 2, "wait_limit_minutes": 20}
    everything = {"taxi_type": "MEDIUM", "gender_rule": "SAME_GENDER", "max_size": 3, "walk_limit_minutes": 10, "wait_limit_minutes": 5,
                  "detour_limit_minutes": 6}
    assert edit(pool, me, **everything) == read(pool, me) == everything
    assert rows(api, me) == [(me.id, "MEDIUM", "SAME_GENDER", 3, 10, 5, 6)]


@pytest.mark.parametrize("name, options", [
    ("walk_limit_minutes", (3, 5, 7, 8, 10)), ("wait_limit_minutes", (5, 10, 15, 20)), ("detour_limit_minutes", (3, 6, 10)), ("max_size", (2, 3))])
def test_only_the_offered_options(api, pool, name, options):
    me = person(api, "customer")
    for value in options:
        assert edit(pool, me, **{name: value})[name] == value
    before = rows(api, me)
    for value in {*range(-1, 25), 10**30} - set(options):
        edit(pool, me, 400, "INVALID_POOL_CONDITION", **{name: value})
    assert rows(api, me) == before


@pytest.mark.parametrize("changes", [{"gender_rule": "ANY"}, {"taxi_type": "LARGE"}, {"taxi_type": "medium"},
                                     {"walk_limit_minutes": 3, "wait_limit_minutes": 7}])
def test_unsupported_condition_saves_nothing(api, pool, changes):
    me, headers = person(api, "customer"), key()
    edit(pool, me, 400, "INVALID_POOL_CONDITION", headers=headers, **changes)
    assert rows(api, me) == [] and saved_keys(api, me) == 0


@pytest.mark.parametrize("body", [
    {}, [], None, "", {"member_id": "mem_other", "walk_limit_minutes": 3}, {"walk_limit": 3}, {"walk_limit_minutes": 3, "unknown": 1},
    {"walk_limit_minutes": None}, {"gender_rule": None}, {"max_size": 3, "taxi_type": None}, {"gender_rule": ""},
    {"walk_limit_minutes": "3"}, {"walk_limit_minutes": 3.0}, {"max_size": True}, {"max_size": [3]}, {"taxi_type": 1}])
def test_malformed_body(api, pool, body):
    me = person(api, "customer")
    pool("PATCH", PATH, me.token, 400, "INVALID_REQUEST", json=body)
    assert rows(api, me) == []


def test_others_are_untouched(api, pool):
    me, other = person(api, "customer"), person(api, "customer")
    edit(pool, other, walk_limit_minutes=5)
    before = rows(api, other)
    edit(pool, me, walk_limit_minutes=10, max_size=2)
    assert rows(api, other) == before and read(pool, other) == {**DEFAULTS, "walk_limit_minutes": 5}


def test_conflict_keeps_what_the_other_request_saved(api, pool):
    """첫 저장 둘이 겹치면 늦은 쪽은 기다렸다가 자기가 보낸 필드만 바꾼다. 기본값으로 덮지 않는다."""
    me = person(api, "customer")
    with ThreadPoolExecutor(1) as threads, psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute("insert into ride_preferences (member_id, taxi_type, gender_rule, max_size, walk_limit, wait_limit, detour_limit)"
                      " values (%s, 'MEDIUM', 'SAME_GENDER', 2, 3, 20, 6)", (me.id,))
        asked = threads.submit(edit, pool, me, walk_limit_minutes=5)
        with pytest.raises(TimeoutError):
            asked.result(timeout=1)
        other.commit()
        assert asked.result(timeout=10) == {**DEFAULTS, "max_size": 2, "walk_limit_minutes": 5, "wait_limit_minutes": 20, "detour_limit_minutes": 6}
    assert rows(api, me) == [(me.id, "MEDIUM", "SAME_GENDER", 2, 5, 20, 6)]


def test_edits_at_the_same_time_are_all_kept(api, pool):
    changes = {"walk_limit_minutes": 3, "wait_limit_minutes": 20, "detour_limit_minutes": 6, "max_size": 2}
    for _ in range(3):
        me = person(api, "customer")
        with ThreadPoolExecutor(4) as threads:
            list(threads.map(lambda change, me=me: edit(pool, me, **dict([change])), changes.items()))
        assert read(pool, me) == {**DEFAULTS, **changes} and len(rows(api, me)) == 1


def test_key_is_optional_but_honored(api, pool):
    me, headers = person(api, "customer"), key()
    edit(pool, me, max_size=2)
    assert saved_keys(api, me) == 0
    first = edit(pool, me, headers=headers, walk_limit_minutes=3)
    edit(pool, me, walk_limit_minutes=10)
    before = rows(api, me)
    assert edit(pool, me, headers=headers, walk_limit_minutes=3) == first  # 처음 결과를 주고 다시 바꾸지 않는다
    edit(pool, me, 409, "IDEMPOTENCY_KEY_REUSED", headers=headers, walk_limit_minutes=5)
    edit(pool, me, 400, "INVALID_REQUEST", headers={"Idempotency-Key": "abc"}, walk_limit_minutes=5)
    assert rows(api, me) == before and saved_keys(api, me) == 1


def test_same_key_at_the_same_time(api, pool):
    me, headers = person(api, "customer"), key()
    with ThreadPoolExecutor(3) as threads:
        done = list(threads.map(lambda _: edit(pool, me, headers=headers, walk_limit_minutes=3), range(3)))
    assert done == [{**DEFAULTS, "walk_limit_minutes": 3}] * 3 and saved_keys(api, me) == 1 and len(rows(api, me)) == 1


def test_key_belongs_to_one_member(api, pool):
    me, other, headers = person(api, "customer"), person(api, "customer"), {"Idempotency-Key": str(uuid.uuid4())}
    edit(pool, me, headers=headers, walk_limit_minutes=3)
    assert edit(pool, other, headers=headers, walk_limit_minutes=5)["walk_limit_minutes"] == 5
    assert read(pool, me)["walk_limit_minutes"] == 3


def test_call_in_progress_keeps_its_own_conditions(api, pool):
    call = pool_call(api, SimpleNamespace(lat=60))
    try:
        before = stored(api, call)
        edit(pool, call.rep, walk_limit_minutes=10, wait_limit_minutes=20, detour_limit_minutes=3, max_size=2)
        assert stored(api, call) == before
    finally:
        api.sql("update calls set status = 'CANCELED' where call_id = %s", call.id)
