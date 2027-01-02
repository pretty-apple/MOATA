"""일행 만들기·구성원 조회·초대 조회와 응답·제외와 나가기. 실제 HTTP와 이 실행만의 임시 DB로 본다. 줄은 시험마다 새로 만든다."""
import copy
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.types.json import Jsonb
from test_accounts import new_phone
from test_call_create import group as confirmed_group, post as request_call, together

POINT = "SRID=4326;POINT(127.0731 37.5154)"
READY = datetime(2100, 1, 1, 9, 0, 30, 123456, tzinfo=timezone(timedelta(hours=9)))
ORIGIN = {"name": "잠실종합운동장", "address": "서울 송파구 올림픽로 25", "lat": 37.5154, "lng": 127.0731}
DROPOFF = {"name": "강남역", "address": "서울 강남구 강남대로 396", "lat": 37.4979, "lng": 127.0276}
BODY = {"mode": "PARTY_ONLY", "origin": ORIGIN, "dropoff": DROPOFF}
MISSING = object()
LOGIN_LOST = ["sessions set revoked_at = now()", "sessions set expires_at = now()", "members set status = 'SUSPENDED'"]
SESSION_MOVED = "sessions set member_id = (select m.member_id from members m where m.member_id <> sessions.member_id limit 1)"


def key():
    return {"Idempotency-Key": str(uuid.uuid4())}


def add(api, table, **columns):
    names, marks = ", ".join(columns), ", ".join(["%s"] * len(columns))
    return api.sql(f"insert into {table} ({names}) values ({marks}) returning *", *columns.values())[0][0]


def person(api, name="김윤서", verified=True):
    from core.auth import create_access_token
    phone = new_phone()
    user = add(api, "members", phone=phone, name=name, gender="FEMALE", birth_date="2001-03-15", phone_verified=verified)
    session = add(api, "sessions", member_id=user, refresh_token_hash=uuid.uuid4().hex, expires_at=datetime.now(timezone.utc) + timedelta(days=1))
    return SimpleNamespace(id=user, phone=phone, session=session, token=create_access_token("customer", user, session)[0])


def join(api, group, who, status="ACCEPTED", role="MEMBER", **columns):
    """who가 None이면 아직 회원을 모르는 초대다. 받은 동의가 지워지는지 보려고 수락자는 동의를 채워 둔다."""
    now = datetime.now(timezone.utc)
    given = {"party_id": group, "member_id": who and who.id, "role": role, "invite_status": status, "invite_seq": 1 if role == "REPRESENTATIVE" else 2}
    if role == "MEMBER":
        given |= {"invite_channel": "LINK", "invite_expires_at": now + timedelta(days=1)}
    if status == "ACCEPTED":
        given |= {"confirmed_route_version": 1, "pool_consent_at": now, "mixed_consent_at": now}
    return add(api, "party_members", **{**given, **columns})


def make_group(api, *others, **columns):
    """대표 한 명과 others 상태의 일행. people[0]이 대표다."""
    group = add(api, "parties", **{"party_status": "ACTIVE", "mode": "PARTY_ONLY", "origin": POINT, "origin_name": ORIGIN["name"],
                                   "origin_address": ORIGIN["address"], "ready_at": READY, **columns})
    people = [person(api) for _ in range(len(others) + 1)]
    people[0].participant = join(api, group, people[0], role="REPRESENTATIVE")
    for p, status in zip(people[1:], others):
        p.participant = join(api, group, p, status)
    return SimpleNamespace(id=group, people=people)


def make_policy(api):
    return add(api, "fare_policies", policy_name=uuid.uuid4().hex, version=1, region="서울", valid_from=datetime.now(timezone.utc),
               eligibility="{}", fare_rule="{}")


def add_call(api, group, status="REQUESTED", policy=None):
    return add(api, "calls", party_id=group, policy_id=policy or make_policy(api), origin=POINT, origin_name="잠실", mode="PARTY_ONLY",
               payment_type="CARD", request_key=uuid.uuid4().hex, status=status)


def create(api, who, status=201, error=None, body=BODY, headers=None):
    return api("POST", "/customer/groups", who.token, status, error, json=body, headers=headers or key())


def leave(api, group, participant, who, status=200, error=None):
    return api("DELETE", f"/customer/groups/{group}/members/{participant}", who.token, status, error)


def invitation(api, participant):
    return api.sql("select invitation_id from party_members where participant_id = %s", participant)[0][0]


def read(api, participant, who, status=200, error=None):
    return api("GET", f"/customer/invitations/{invitation(api, participant)}", who.token, status, error)


def state(api, group):
    return SimpleNamespace(
        party=api.sql("select party_status, route_version from parties where party_id = %s", group)[0],
        people={x[0]: x[1:] for x in api.sql("select participant_id, invite_status, confirmed_route_version, pool_consent_at, mixed_consent_at"
                                             " from party_members where party_id = %s", group)},
        events=api.sql("select participant_id, action from invitation_events join party_members using (participant_id)"
                       " where party_id = %s order by occurred_at, participant_id, action", group))


@contextmanager
def other_conn(api):
    """먼저 끝나지 않은 다른 거래. 닫으면 되돌린다."""
    conn = psycopg.connect(api.conn.info.dsn, password=api.conn.info.password)

    def sql(query, *args):
        cur = conn.execute(query, args)
        return cur.fetchall() if cur.description else None
    try:
        yield SimpleNamespace(conn=conn, sql=sql)
    finally:
        conn.close()


def wait_blocked(api, side, count=1):
    """side를 기다리는 요청이 있고, 그 뒤에 선 요청까지 count개가 멈출 때까지 기다린다."""
    for _ in range(100):
        direct, total = api.sql(
            "select count(*) filter (where %s = any(pg_blocking_pids(pid))), count(*) filter (where cardinality(pg_blocking_pids(pid)) > 0)"
            " from pg_stat_activity where datname = current_database()", side.conn.info.backend_pid)[0]
        if direct and total >= count:
            return
        time.sleep(0.05)
    raise AssertionError("잠금을 기다리는 요청이 없음")


# ---- 인증


@pytest.mark.parametrize("method, path", [("POST", "/customer/groups"), ("GET", "/customer/invitations/inv_none"),
                                          ("DELETE", "/customer/groups/pty_none/members/ptc_none"),
                                          ("GET", "/customer/groups/pty_none/members"), ("POST", "/customer/invitations/inv_none/responses"),
                                          ("GET", "/customer/groups/current"), ("POST", "/customer/groups/pty_none/invitations")])
def test_needs_customer_login(api, method, path):
    from core.auth import create_access_token
    who = person(api)
    kw = {"json": BODY, "headers": key()} if method == "POST" else {}
    api(method, path, None, 401, "UNAUTHORIZED", **copy.deepcopy(kw))
    api(method, path, create_access_token("driver", who.id, who.session)[0], 401, "UNAUTHORIZED", **copy.deepcopy(kw))
    api.sql("update sessions set revoked_at = now() where session_id = %s", who.session)
    api(method, path, who.token, 401, "UNAUTHORIZED", **copy.deepcopy(kw))


@pytest.mark.parametrize("change", ["revoked_at = now()", "expires_at = now()"])
@pytest.mark.parametrize("action", ["create", "leave"])
def test_session_is_checked_again_after_waiting(api, action, change):
    """인증을 지난 뒤 회원 잠금을 기다리는 사이에 로그아웃하거나 만료된 세션은 아무것도 바꾸지 못한다."""
    who = person(api)
    group = None
    if action == "leave":
        x = make_group(api)
        who, group = x.people[0], x.id
        before = state(api, group)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        side.sql("select 1 from members where member_id = %s for update", who.id)
        if group:
            waiting = pool.submit(leave, api, group, who.participant, who, 401, "UNAUTHORIZED")
        else:
            waiting = pool.submit(create, api, who, 401, "UNAUTHORIZED")
        wait_blocked(api, side)
        side.sql(f"update sessions set {change} where session_id = %s", who.session)
        side.conn.commit()
        waiting.result(10)
    if group:
        assert state(api, group) == before
    else:
        assert api.sql("select 1 from party_members where member_id = %s", who.id) == []


@pytest.mark.parametrize("change", LOGIN_LOST)
@pytest.mark.parametrize("mode", ["PARTY_ONLY", "EXTERNAL_POOL"])
def test_replay_checks_login_again(api, mode, change):
    """같은 키를 기다리는 사이에 로그인이 끊기면 저장된 결과도, 다른 내용에 쓴 키라는 사실도 주지 않는다."""
    who, headers = person(api), key()
    create(api, who, headers=headers)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        # 저장된 키를 다른 거래가 막 넣은 것처럼 만든다
        *saved, response = side.sql("delete from idempotency_keys where user_id = %s returning user_id, key, request_hash, response", who.id)[0]
        side.sql("insert into idempotency_keys (user_id, key, request_hash, response) values (%s, %s, %s, %s)", *saved, Jsonb(response))
        waiting = pool.submit(create, api, who, 401, "UNAUTHORIZED", {**BODY, "mode": mode}, headers)
        wait_blocked(api, side)
        side.sql(f"update {change} where member_id = %s", who.id)
        side.conn.commit()
        waiting.result(10)
    assert api.sql("select count(*) from party_members where member_id = %s", who.id) == [(1,)]
    assert api.sql("select response from idempotency_keys where user_id = %s", who.id) == [(response,)]


@pytest.mark.parametrize("change", [*LOGIN_LOST, SESSION_MOVED])
@pytest.mark.parametrize("target", ["own", "others", "none"])
def test_invitation_checks_login_in_the_same_read(api, target, change):
    """인증을 지난 뒤 초대를 읽기 직전에 로그인이 끊기면 초대가 있는지도 알리지 않는다."""
    x = make_group(api, "PENDING", "PENDING")
    who = x.people[1]
    wanted = {"own": invitation(api, who.participant), "others": invitation(api, x.people[2].participant), "none": "inv_none"}[target]
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        side.sql("lock table party_members in access exclusive mode")  # 인증은 이 표를 읽지 않으므로 초대 조회만 멈춘다
        waiting = pool.submit(api, "GET", f"/customer/invitations/{wanted}", who.token, 401, "UNAUTHORIZED")
        wait_blocked(api, side)
        side.sql(f"update {change} where member_id = %s", who.id)
        side.conn.commit()
        assert waiting.result(10) is None


@pytest.mark.parametrize("table, column, id_column, status, error", [
    ("sessions", "expires_at", "session_id", 401, "UNAUTHORIZED"),
    ("party_members", "invite_expires_at", "participant_id", 410, "INVITATION_CLOSED")])
def test_invitation_expires_while_waiting(api, table, column, id_column, status, error):
    """초대 조회가 잠금을 기다리는 사이에 기한이 저절로 지나면, 거래를 시작한 때가 아니라 실제로 읽는 때의 시각으로 막는다."""
    x = make_group(api, "PENDING")
    who = x.people[1]
    wanted, target = invitation(api, who.participant), who.session if table == "sessions" else who.participant
    deadline = api.sql("select clock_timestamp() + interval '2 seconds'")[0][0]
    api.sql(f"update {table} set {column} = %s where {id_column} = %s", deadline, target)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        side.sql("lock table party_members in access exclusive mode")
        waiting = pool.submit(api, "GET", f"/customer/invitations/{wanted}", who.token, status, error)
        wait_blocked(api, side)
        # 조회 거래는 기한 전에 시작했다. 그래서 now()로 보면 아직 유효하다
        assert api.sql("select xact_start < %s from pg_stat_activity where %s = any(pg_blocking_pids(pid))",
                       deadline, side.conn.info.backend_pid) == [(True,)]
        api.sql("select pg_sleep_until(%s::timestamptz + interval '50 milliseconds')", deadline)
        assert api.sql("select clock_timestamp() > %s", deadline) == [(True,)]
        side.conn.rollback()
        assert waiting.result(10) is None
    assert api.sql(f"select {column} from {table} where {id_column} = %s", target) == [(deadline,)]


# ---- 만들기


@pytest.mark.parametrize("mode", ["PARTY_ONLY", "EXTERNAL_POOL"])
@pytest.mark.parametrize("verified", [True, False])
def test_creates_group_with_representative(api, mode, verified):
    who = person(api, verified=verified)
    body = {**BODY, "mode": mode, "origin": {**ORIGIN, "name": f"  {ORIGIN['name']} "}}
    res = api.client.post("/api/v1/customer/groups", headers={"Authorization": f"Bearer {who.token}", **key()}, json=body)
    sent = res.json()
    assert (res.status_code, sent["status_code"], sent["message"], sent["error"]) == (201, 201, "일행 만들기를 완료했습니다.", None)
    data = sent["data"]
    participant = data["members"][0]["participant_id"]
    assert data == {"group_id": data["group_id"], "mode": mode, "members": [
        {"participant_id": participant, "display_name": "김윤서", "role": "REPRESENTATIVE", "invite_status": "ACCEPTED",
         "dropoff": DROPOFF, "is_phone_verified": verified}]}
    assert api.sql("select party_status, mode, route_version, ready_at, origin_name, origin_address, st_y(origin::geometry), st_x(origin::geometry)"
                   " from parties where party_id = %s", data["group_id"]) == [
        ("ACTIVE", mode, 1, None, ORIGIN["name"], ORIGIN["address"], ORIGIN["lat"], ORIGIN["lng"])]
    assert api.sql("select participant_id, member_id, role, invite_status, invite_seq, dropoff_name, dropoff_address, st_y(dropoff::geometry),"
                   " st_x(dropoff::geometry), confirmed_route_version, pool_consent_at, mixed_consent_at, method_id"
                   " from party_members where party_id = %s", data["group_id"]) == [
        (participant, who.id, "REPRESENTATIVE", "ACCEPTED", 1, DROPOFF["name"], DROPOFF["address"], DROPOFF["lat"], DROPOFF["lng"], None, None, None, None)]


@pytest.mark.parametrize("path, value", [
    (("mode",), MISSING), (("mode",), "SOLO"), (("mode",), "party_only"), (("mode",), None),
    (("origin",), MISSING), (("origin",), None), (("dropoff",), MISSING), (("dropoff",), "강남역"),
    *[((place, field), value) for place in ("origin", "dropoff") for field, value in [
        ("name", MISSING), ("name", ""), ("name", "  "), ("name", 1), ("name", None), ("name", "가\x00"),
        ("address", MISSING), ("address", "\t\n"), ("address", None), ("address", ["서울"]),
        ("lat", MISSING), ("lat", None), ("lat", "37.5"), ("lat", True), ("lat", 90.1), ("lat", -90.1),
        ("lng", MISSING), ("lng", "127"), ("lng", False), ("lng", 180.1), ("lng", -180.1)]]])
def test_create_refuses_bad_body(api, path, value):
    who, body = person(api), copy.deepcopy(BODY)
    target = body
    for name in path[:-1]:
        target = target[name]
    if value is MISSING:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    create(api, who, 400, "INVALID_REQUEST", body)
    assert api.sql("select 1 from party_members where member_id = %s", who.id) == []


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e400"])
@pytest.mark.parametrize("field", ["lat", "lng"])
def test_create_refuses_infinite_coordinates(api, field, number):
    body = copy.deepcopy(BODY)
    body["dropoff"][field] = "@"
    api("POST", "/customer/groups", person(api).token, 400, "INVALID_REQUEST", content=json.dumps(body).replace('"@"', number).encode(),
        headers={**key(), "Content-Type": "application/json"})


def test_create_accepts_edge_coordinates(api):
    edge = {**DROPOFF, "lat": -90, "lng": 180}
    assert create(api, person(api), body={**BODY, "dropoff": edge})["members"][0]["dropoff"] == edge


def test_create_needs_uuid_key(api):
    who = person(api)
    api("POST", "/customer/groups", who.token, 400, "INVALID_REQUEST", json=BODY)
    create(api, who, 400, "INVALID_REQUEST", headers={"Idempotency-Key": "abc"})


def test_same_key_replays_and_refuses_other_body(api):
    who, headers = person(api), key()

    def go(_=None):
        res = api.client.post("/api/v1/customer/groups", headers={"Authorization": f"Bearer {who.token}", **headers}, json=BODY)
        return res.status_code, res.json()
    with ThreadPoolExecutor(3) as pool:
        first, *again = pool.map(go, range(3))
    assert first[0] == 201 and all(x == first for x in [*again, go()])
    create(api, who, 409, "IDEMPOTENCY_KEY_REUSED", {**BODY, "mode": "EXTERNAL_POOL"}, headers)
    assert api.sql("select count(*) from party_members where member_id = %s", who.id) == [(1,)]


def test_only_one_group_at_a_time(api):
    who = person(api)

    def go(_):
        return api.client.post("/api/v1/customer/groups", headers={"Authorization": f"Bearer {who.token}", **key()}, json=BODY).status_code
    with ThreadPoolExecutor(4) as pool:
        assert sorted(pool.map(go, range(4))) == [201, 409, 409, 409]
    assert api.sql("select count(*) from party_members where member_id = %s", who.id) == [(1,)]


@pytest.mark.parametrize("status", ["REQUESTED", "PROVISIONAL", "CONFIRMED", "BOARDED"])
def test_create_waits_for_active_call_to_end(api, status):
    x = make_group(api, "ACCEPTED")
    call, headers = add_call(api, x.id, status), key()
    for who in x.people:
        create(api, who, 409, "ACTIVE_CALL_EXISTS")
    create(api, x.people[0], 409, "ACTIVE_CALL_EXISTS", headers=headers)
    api.sql("update calls set status = 'COMPLETED' where call_id = %s", call)
    create(api, x.people[0], headers=headers)  # 실패한 키는 남지 않는다


def test_create_counts_only_accepted_waiting_groups(api):
    x = make_group(api, "ACCEPTED", "PENDING", "DECLINED", "CANCELED")
    create(api, x.people[0], 409, "ACTIVE_CALL_EXISTS")
    create(api, x.people[1], 409, "ACTIVE_CALL_EXISTS")
    for who in x.people[2:]:
        create(api, who)
    create(api, make_group(api, party_status="CANCELED").people[0])


# 출발 시각


def iso(at):
    """초 아래까지 보낸다. 경계를 볼 때 쓴다."""
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def saved_ready(api, who):
    return api.sql("select p.ready_at from parties p join party_members using (party_id) where member_id = %s", who.id)


def test_create_keeps_ready_time(api):
    """응답은 그대로이고, 시각은 저장되어 내 일행 조회에 나온다."""
    who = person(api)
    data = create(api, who, body={**BODY, "ready_at": "2100-01-01T00:00:30Z"})
    assert set(data) == {"group_id", "mode", "members"}
    assert saved_ready(api, who) == [(datetime(2100, 1, 1, 0, 0, 30, tzinfo=timezone.utc),)]
    assert current(api, who)["ready_at"] == "2100-01-01T00:00:30Z"


@pytest.mark.parametrize("body", [BODY, {**BODY, "ready_at": None}])
def test_ready_time_is_optional(api, body):
    who = person(api)
    create(api, who, body=body)
    assert saved_ready(api, who) == [(None,)] and current(api, who)["ready_at"] is None


@pytest.mark.parametrize("value", [
    "", " ", "내일", 4102444800, True, [], "2100-01-01", "2100-01-01T00:00Z", "2100-01-01T00:00:00",
    "2100-01-01T00:00:00+00:00", "2100-01-01T09:00:00+09:00", "2100-01-01 00:00:00Z",
    "2100-02-30T00:00:00Z", "2100-13-01T00:00:00Z", "2100-01-01T24:00:01Z", "2100-01-01T00:00:00Z\n"])
def test_create_refuses_bad_ready_time(api, value):
    who = person(api)
    create(api, who, 400, "INVALID_REQUEST", {**BODY, "ready_at": value})
    assert saved_ready(api, who) == []


@pytest.mark.parametrize("offset, is_past", [(-1, True), (0, False), (1, False)])
def test_ready_time_boundary(api, monkeypatch, offset, is_past):
    from party import groups
    now = api.sql("select clock_timestamp()")[0][0]

    async def clock(_):
        return now
    monkeypatch.setattr(groups, "clock", clock)
    who, headers = person(api), key()
    body = {**BODY, "ready_at": iso(now + timedelta(microseconds=offset))}
    create(api, who, *((400, "INVALID_REQUEST") if is_past else (201, None)), body, headers)
    assert saved_ready(api, who) == ([] if is_past else [(now + timedelta(microseconds=offset),)])
    assert len(api.sql("select 1 from idempotency_keys where user_id = %s", who.id)) == (0 if is_past else 1)  # 거절한 키는 남지 않는다


def test_ready_time_passes_while_waiting(api):
    who = person(api)
    ready = api.sql("select clock_timestamp() + interval '2 seconds'")[0][0]
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        side.sql("select 1 from members where member_id = %s for update", who.id)
        waiting = pool.submit(create, api, who, 400, "INVALID_REQUEST", {**BODY, "ready_at": iso(ready)})
        wait_blocked(api, side)
        assert api.sql("select clock_timestamp() < %s", ready) == [(True,)]
        api.sql("select pg_sleep_until(%s::timestamptz + interval '50 milliseconds')", ready)
        side.conn.rollback()
        waiting.result(10)
    assert saved_ready(api, who) == []


def test_same_key_replays_after_ready_time(api):
    """처음 저장된 결과는 출발 시각이 지난 뒤에도 같은 본문과 키로 다시 받는다. 시각만 달라도 다른 내용이다."""
    who, headers = person(api), key()
    ready = api.sql("select clock_timestamp() + interval '2 seconds'")[0][0]
    body = {**BODY, "ready_at": iso(ready)}
    first = create(api, who, body=body, headers=headers)
    api.sql("select pg_sleep_until(%s::timestamptz + interval '50 milliseconds')", ready)
    assert create(api, who, body=body, headers=headers) == first
    for other in (BODY, {**BODY, "ready_at": "2100-01-01T00:00:00Z"}):
        create(api, who, 409, "IDEMPOTENCY_KEY_REUSED", other, headers)
    assert saved_ready(api, who) == [(ready,)]


# ---- 내 일행 찾기


def current(api, who, status=200, error=None):
    return api("GET", "/customer/groups/current", who.token, status, error)


def test_current_group_for_each_member(api):
    x = make_group(api, "ACCEPTED", mode="EXTERNAL_POOL")
    res = api.client.get("/api/v1/customer/groups/current", headers={"Authorization": f"Bearer {x.people[0].token}"})
    assert (res.status_code, res.json()["message"]) == (200, "현재 일행을 조회했습니다.")
    for who, role in zip(x.people, ("REPRESENTATIVE", "MEMBER")):
        assert current(api, who) == {"group_id": x.id, "participant_id": who.participant, "role": role, "mode": "EXTERNAL_POOL",
                                     "origin": ORIGIN, "ready_at": "2100-01-01T00:00:30Z"}


def test_no_current_group_is_not_an_error(api):
    who = person(api)
    res = api.client.get("/api/v1/customer/groups/current", headers={"Authorization": f"Bearer {who.token}"})
    assert (res.status_code, res.json()["data"], res.json()["error"], res.json()["message"]) == (200, None, None, "현재 일행을 조회했습니다.")
    x = make_group(api, "PENDING", "DECLINED", "CANCELED", "EXPIRED")
    for other in x.people[1:]:
        assert current(api, other) is None
    assert current(api, who) is None


@pytest.mark.parametrize("change", ["requested", "completed", "canceled"])
def test_current_group_matches_what_blocks_a_new_one(api, change):
    """접수를 기다리는 동안에만 보인다. 호출이 한 번이라도 연결된 일행은 그 호출이 끝났어도 다시 나오지 않는다."""
    x = make_group(api, "ACCEPTED")
    for who in x.people:
        assert current(api, who)["group_id"] == x.id
        create(api, who, 409, "ACTIVE_CALL_EXISTS")
    if change == "canceled":
        api.sql("update parties set party_status = 'CANCELED' where party_id = %s", x.id)
    else:
        add_call(api, x.id, change.upper())
    for who in x.people:
        assert current(api, who) is None


def test_current_group_is_chosen_the_same_way(api):
    """옛 자료에 둘 이상 있으면 늦게 만든 것, 같으면 ID가 뒤인 것 하나만 준다."""
    who, at = person(api), datetime.now(timezone.utc)
    found = [make_group(api).id for _ in range(3)]
    for group in found:
        join(api, group, who)
        api.sql("update parties set created_at = %s where party_id = %s", at, group)
    ordered = [group for (group,) in api.sql("select party_id from parties where party_id = any(%s) order by party_id desc", found)]
    assert [current(api, who)["group_id"] for _ in range(3)] == [ordered[0]] * 3
    api.sql("update parties set created_at = %s where party_id = %s", at + timedelta(seconds=1), ordered[2])
    assert current(api, who)["group_id"] == ordered[2]
    add_call(api, ordered[2])
    assert current(api, who)["group_id"] == ordered[0]


@pytest.mark.parametrize("change", ["origin = null", "origin_name = ' '", "origin_name = null", "origin_address = null", "origin_address = E'\\t'"])
def test_current_group_hides_unusable_origin(api, change):
    x = make_group(api)
    api.sql(f"update parties set {change} where party_id = %s", x.id)
    found = current(api, x.people[0])
    assert found["origin"] is None and found["group_id"] == x.id


@pytest.mark.parametrize("change", [*LOGIN_LOST, SESSION_MOVED])
@pytest.mark.parametrize("has_group", [True, False])
def test_current_group_checks_login_in_the_same_read(api, has_group, change):
    """로그인이 끊긴 것을 일행이 없는 것으로 답하지 않는다."""
    who = make_group(api).people[0] if has_group else person(api)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        side.sql("lock table party_members in access exclusive mode")
        waiting = pool.submit(current, api, who, 401, "UNAUTHORIZED")
        wait_blocked(api, side)
        side.sql(f"update {change} where member_id = %s", who.id)
        side.conn.commit()
        assert waiting.result(10) is None


# ---- 초대 만들기


def invite(api, group, who, phone, status=201, error=None, headers=None):
    return api("POST", f"/customer/groups/{group}/invitations", who.token, status, error, json={"channel": "PHONE", "phone": phone},
               headers=headers or key())


def invited_rows(api, group, phone):
    """그 번호로 만든 초대의 (참여자, 상태, 이력). 만든 순서다."""
    found = api.sql("select participant_id, invite_status from party_members where party_id = %s and invite_phone = %s order by invite_seq", group, phone)
    return [(participant, status, [action for (action,) in api.sql(
        "select action from invitation_events where participant_id = %s order by occurred_at, action", participant)]) for participant, status in found]


def test_invites_by_phone(api):
    x, guest = make_group(api, "ACCEPTED"), person(api)
    before, [(asked_at,)] = state(api, x.id), api.sql("select date_trunc('second', clock_timestamp())")
    res = api.client.post(f"/api/v1/customer/groups/{x.id}/invitations", json={"channel": "PHONE", "phone": guest.phone},
                          headers={"Authorization": f"Bearer {x.people[0].token}", **key()})
    data = res.json()["data"]
    assert (res.status_code, res.json()["status_code"], res.json()["error"]) == (201, 201, None)
    [(participant, wanted, *saved, expires_at)] = api.sql(
        "select participant_id, invitation_id, member_id, role, invite_status, invite_seq, invite_channel, invite_expires_at"
        " from party_members where party_id = %s and invite_phone = %s", x.id, guest.phone)
    assert saved == [None, "MEMBER", "PENDING", 3, "PHONE"]
    assert data == {"invitation_id": wanted, "invite_status": "PENDING", "invite_url": f"moata-passenger://invitations/{wanted}",
                    "expires_at": expires_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    [(finished_at,)] = api.sql("select clock_timestamp()")
    assert expires_at.microsecond == 0 and asked_at <= expires_at - timedelta(hours=1) <= finished_at
    after = state(api, x.id)
    assert (after.party, after.events) == (before.party, [(participant, "INVITED")])  # 답하기 전에는 경로도 동의도 그대로다
    assert {k: v for k, v in after.people.items() if k != participant} == before.people
    sent = told(api, participant)
    assert (sent.events, sent.notices) == ([("invitation.created", "INVITATION", {})], [])
    assert read(api, participant, guest)["invitation_id"] == wanted
    read(api, participant, person(api), 404, "INVITATION_NOT_FOUND")


def test_invitation_does_not_tell_who_uses_the_number(api):
    x, guest = make_group(api), person(api)
    known, unknown = invite(api, x.id, x.people[0], guest.phone), invite(api, x.id, x.people[0], new_phone())
    assert set(known) == set(unknown) == {"invitation_id", "invite_status", "invite_url", "expires_at"}


@pytest.mark.parametrize("body", [
    {}, {"channel": "PHONE"}, {"phone": "01012345678"}, {"channel": "LINK", "phone": None}, {"channel": "LINK", "phone": "01012345678"},
    {"channel": "phone", "phone": "01012345678"}, *[{"channel": "PHONE", "phone": value} for value in (
        None, "", 1012345678, "010-1234-5678", "0101234567", "010123456789", "01112345678", "01012345678\n", " 01012345678", "０1012345678")]])
def test_invite_refuses_bad_body(api, body):
    x = make_group(api)
    before = state(api, x.id)
    api("POST", f"/customer/groups/{x.id}/invitations", x.people[0].token, 400, "INVALID_REQUEST", json=body, headers=key())
    assert state(api, x.id) == before


def test_invite_needs_uuid_key(api):
    x = make_group(api)
    for headers in ({}, {"Idempotency-Key": "abc"}):
        api("POST", f"/customer/groups/{x.id}/invitations", x.people[0].token, 400, "INVALID_REQUEST",
            json={"channel": "PHONE", "phone": new_phone()}, headers=headers)


def test_only_the_representative_invites(api):
    x = make_group(api, "ACCEPTED", "PENDING", "DECLINED", "CANCELED", "EXPIRED")
    rep, member, *others = x.people
    before = state(api, x.id)
    invite(api, "pty_none", rep, new_phone(), 404, "GROUP_NOT_FOUND")
    for who in (*others, person(api), make_group(api).people[0]):
        invite(api, x.id, who, new_phone(), 404, "GROUP_NOT_FOUND")
    invite(api, x.id, member, new_phone(), 403, "NOT_GROUP_REPRESENTATIVE")
    second = join(api, x.id, person(api), role="REPRESENTATIVE")
    invite(api, x.id, rep, new_phone(), 403, "NOT_GROUP_REPRESENTATIVE")  # 대표가 둘이면 아무도 대표가 아니다
    api.sql("delete from party_members where participant_id = %s", second)
    api.sql("update parties set party_status = 'CANCELED' where party_id = %s", x.id)
    invite(api, x.id, rep, new_phone(), 404, "GROUP_NOT_FOUND")
    assert state(api, x.id).people == before.people


def test_stranger_does_not_wait_for_the_group(api):
    x, stranger = make_group(api), person(api)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        side.sql("select 1 from parties where party_id = %s for update", x.id)
        pool.submit(invite, api, x.id, stranger, new_phone(), 404, "GROUP_NOT_FOUND").result(5)


@pytest.mark.parametrize("status", ["REQUESTED", "BOARDED", "COMPLETED", "CANCELED"])
def test_requested_group_takes_no_invitation(api, status):
    x = make_group(api, "ACCEPTED")
    add_call(api, x.id, status)
    before = state(api, x.id)
    invite(api, x.id, x.people[0], new_phone(), 409, "GROUP_ALREADY_REQUESTED")
    invite(api, x.id, x.people[1], new_phone(), 403, "NOT_GROUP_REPRESENTATIVE")
    invite(api, x.id, person(api), new_phone(), 404, "GROUP_NOT_FOUND")  # 남에게는 접수한 사실도 알리지 않는다
    assert state(api, x.id) == before


@pytest.mark.parametrize("change, status, error", [
    ("ready_at = null", 409, "GROUP_READY_AT_REQUIRED"), ("ready_at = null, origin = null", 409, "GROUP_READY_AT_REQUIRED"),
    ("origin = null", 400, "INVALID_REQUEST"), ("origin_name = ' '", 400, "INVALID_REQUEST"), ("origin_name = null", 400, "INVALID_REQUEST"),
    ("origin_address = null", 400, "INVALID_REQUEST"), ("origin_address = E'\\n'", 400, "INVALID_REQUEST")])
def test_no_invitation_that_could_not_open(api, change, status, error):
    x, phone = make_group(api), new_phone()
    api.sql(f"update parties set {change} where party_id = %s", x.id)
    invite(api, x.id, x.people[0], phone, status, error)
    assert invited_rows(api, x.id, phone) == []


def test_group_without_ready_time_starts_again(api):
    """출발 시각이 없는 옛 일행은 끝내고 다시 만들어야 초대할 수 있다."""
    who = person(api)
    old = create(api, who)
    invite(api, old["group_id"], who, new_phone(), 409, "GROUP_READY_AT_REQUIRED")
    leave(api, old["group_id"], old["members"][0]["participant_id"], who)
    invite(api, create(api, who, body={**BODY, "ready_at": "2100-01-01T00:00:00Z"})["group_id"], who, new_phone())


@pytest.mark.parametrize("status", ["ACCEPTED", "DECLINED", "CANCELED", "EXPIRED", "PENDING"])
def test_number_with_history_is_refused(api, status):
    """참여 기록이 있는 회원에게는 번호로 만든 초대가 열리지 않으므로 만들지도 않는다."""
    x = make_group(api, status)
    before = state(api, x.id)
    for who in x.people:
        invite(api, x.id, x.people[0], who.phone, 409, "ALREADY_GROUP_MEMBER")
    assert state(api, x.id) == before


def test_declined_number_can_be_invited_again(api):
    """번호로만 받은 초대를 거절하면 회원으로서의 참여 기록은 남지 않는다. 다시 만든 초대도 열린다."""
    x, guest = make_group(api), person(api)
    invite(api, x.id, x.people[0], guest.phone)
    [(first, _, _)] = invited_rows(api, x.id, guest.phone)
    respond(api, first, guest, DECLINE)
    invite(api, x.id, x.people[0], guest.phone)
    [(_, *kept), (second, *made)] = invited_rows(api, x.id, guest.phone)
    assert (kept, made) == (["DECLINED", ["INVITED", "DECLINED"]], ["PENDING", ["INVITED"]])
    read(api, second, guest)


@pytest.mark.parametrize("mode, others", [("PARTY_ONLY", 2), ("EXTERNAL_POOL", 1)])
def test_full_group_takes_no_invitation(api, mode, others):
    """대표까지 세고, 답하지 않은 초대는 세지 않는다."""
    x = make_group(api, *["ACCEPTED"] * others, "PENDING", "PENDING", mode=mode)
    rep, gone = x.people[:2]
    invite(api, x.id, rep, new_phone(), 409, "GROUP_FULL")
    leave(api, x.id, gone.participant, rep)
    for _ in range(2):
        invite(api, x.id, rep, new_phone())


@pytest.mark.parametrize("change", ["status = 'SUSPENDED'", "status = 'WITHDRAWN', withdrawn_at = now()"])
def test_inactive_member_blocks_invitations(api, change):
    x, guest = make_group(api, "ACCEPTED"), person(api)
    rep, inactive = x.people
    api.sql(f"update members set {change} where member_id = %s", inactive.id)
    invite(api, x.id, rep, guest.phone, 409, "GROUP_FULL")
    assert invited_rows(api, x.id, guest.phone) == []
    leave(api, x.id, inactive.participant, rep)
    invite(api, x.id, rep, guest.phone)
    read(api, invited_rows(api, x.id, guest.phone)[0][0], guest)


@pytest.mark.parametrize("is_expired", [False, True])
def test_inviting_again_ends_the_previous_one(api, is_expired):
    x, guest, other = make_group(api), person(api), new_phone()
    rep = x.people[0]
    invite(api, x.id, rep, other)
    first = invite(api, x.id, rep, guest.phone)
    if is_expired:
        api.sql("update party_members set invite_expires_at = now() where invitation_id = %s", first["invitation_id"])
    second = invite(api, x.id, rep, guest.phone)
    assert second["invitation_id"] != first["invitation_id"]
    ended = "EXPIRED" if is_expired else "CANCELED"
    [(old, *before), (new, *after)] = invited_rows(api, x.id, guest.phone)
    assert (before, after) == ([ended, ["INVITED", ended]], ["PENDING", ["INVITED"]])
    read(api, old, guest, 410, "INVITATION_CLOSED")
    read(api, new, guest)
    assert [x[1:] for x in invited_rows(api, x.id, other)] == [("PENDING", ["INVITED"])]


def test_failed_invitation_keeps_the_previous_one(api):
    """이력을 남기지 못하면 앞 초대를 끝낸 것까지 되돌리고, 같은 키로 다시 보내면 한 번만 저장된다."""
    x, phone, headers, name = make_group(api), new_phone(), key(), f"fail_{uuid.uuid4().hex}"
    rep = x.people[0]
    invite(api, x.id, rep, phone)
    before = invited_rows(api, x.id, phone)
    api.sql(f"create function {name}() returns trigger language plpgsql as $$ begin raise exception 'no history'; end $$")
    try:
        api.sql(f"create trigger {name} before insert on invitation_events for each row when (new.action = 'INVITED') execute function {name}()")
        invite(api, x.id, rep, phone, 500, "INTERNAL_SERVER_ERROR", headers)
        assert invited_rows(api, x.id, phone) == before
    finally:
        api.sql(f"drop function {name}() cascade")
    assert invite(api, x.id, rep, phone, headers=headers) == invite(api, x.id, rep, phone, headers=headers)
    assert [status for _, status, _ in invited_rows(api, x.id, phone)] == ["CANCELED", "PENDING"]


def test_same_invite_key_replays(api):
    x, phone, headers = make_group(api), new_phone(), key()
    rep = x.people[0]

    def send(_=None):
        res = api.client.post(f"/api/v1/customer/groups/{x.id}/invitations", json={"channel": "PHONE", "phone": phone},
                              headers={"Authorization": f"Bearer {rep.token}", **headers})
        return res.status_code, res.json()
    with ThreadPoolExecutor(3) as pool:
        first, *again = pool.map(send, range(3))
    add_call(api, x.id)  # 그사이 접수했어도 저장된 결과는 처음 그대로다
    assert first[0] == 201 and all(answer == first for answer in [*again, send()])
    invite(api, x.id, rep, new_phone(), 409, "IDEMPOTENCY_KEY_REUSED", headers)
    assert len(invited_rows(api, x.id, phone)) == 1


@pytest.mark.parametrize("change", LOGIN_LOST)
def test_invite_replay_checks_login_again(api, change):
    x, phone, headers = make_group(api), new_phone(), key()
    rep = x.people[0]
    invite(api, x.id, rep, phone, headers=headers)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        *saved, response = side.sql("delete from idempotency_keys where user_id = %s returning user_id, key, request_hash, response", rep.id)[0]
        side.sql("insert into idempotency_keys (user_id, key, request_hash, response) values (%s, %s, %s, %s)", *saved, Jsonb(response))
        waiting = pool.submit(invite, api, x.id, rep, phone, 401, "UNAUTHORIZED", headers)
        wait_blocked(api, side)
        side.sql(f"update {change} where member_id = %s", rep.id)
        side.conn.commit()
        waiting.result(10)
    assert len(invited_rows(api, x.id, phone)) == 1


@pytest.mark.parametrize("change", LOGIN_LOST)
def test_invite_checks_login_after_waiting(api, change):
    x, phone = make_group(api), new_phone()
    rep = x.people[0]
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        side.sql("select 1 from parties where party_id = %s for update", x.id)
        waiting = pool.submit(invite, api, x.id, rep, phone, 401, "UNAUTHORIZED")
        wait_blocked(api, side)
        side.sql(f"update {change} where member_id = %s", rep.id)
        side.conn.commit()
        waiting.result(10)
    assert invited_rows(api, x.id, phone) == []


def test_invite_waits_for_request(api):
    x, phone, policy = make_group(api), new_phone(), make_policy(api)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        add_call(side, x.id, policy=policy)
        waiting = pool.submit(invite, api, x.id, x.people[0], phone, 409, "GROUP_ALREADY_REQUESTED")
        wait_blocked(api, side)
        side.conn.commit()
        waiting.result(10)
    assert invited_rows(api, x.id, phone) == []


def test_real_request_beats_invitation(api):
    """실제 접수가 일행을 먼저 잡으면 초대는 기다렸다가 거절되고, 접수 뒤에 새 초대가 남지 않는다."""
    g, _ = requestable_group(api)
    phone = new_phone()
    with ThreadPoolExecutor(2) as pool, other_conn(api) as side:
        side.sql("select 1 from members where member_id = %s for update", g.rep.id)  # 접수를 일행 잠금 뒤에 세워 둔다
        requesting = pool.submit(request_call, api, g.rep, together(api, g, "PARTY_ONLY"))
        wait_blocked(api, side)
        waiting = pool.submit(invite, api, g.id, g.rep, phone, 409, "GROUP_ALREADY_REQUESTED")
        wait_blocked(api, side, 2)
        side.conn.rollback()
        requesting.result(10)
        waiting.result(10)
    assert invited_rows(api, g.id, phone) == [] and current(api, g.rep) is None


def test_last_seat_taken_while_inviting(api):
    x, phone = invited_group(api, "ACCEPTED"), new_phone()
    with ThreadPoolExecutor(2) as pool, other_conn(api) as side:
        side.sql("select 1 from members where member_id = %s for update", x.rep.id)  # 수락을 일행 잠금 뒤에 세워 둔다
        accepting = pool.submit(respond, api, x.invited.participant, x.invited, acceptance(x.invited))
        wait_blocked(api, side)
        waiting = pool.submit(invite, api, x.id, x.rep, phone, 409, "GROUP_FULL")
        wait_blocked(api, side, 2)
        side.conn.rollback()
        accepting.result(10)
        waiting.result(10)
    assert invited_rows(api, x.id, phone) == []


@pytest.mark.parametrize("first", ["invite", "accept"])
def test_inviting_again_races_with_the_answer(api, first):
    """먼저 일행을 잡은 쪽만 남는다. 초대가 먼저면 앞 초대의 수락은 닫히고, 수락이 먼저면 같은 번호를 다시 초대하지 못한다."""
    x, guest = invited_group(api), qualify(api, person(api))
    invite(api, x.id, x.rep, guest.phone)
    [(old, _, _)] = invited_rows(api, x.id, guest.phone)
    is_invite = first == "invite"
    again = (invite, api, x.id, x.rep, guest.phone, *(() if is_invite else (409, "ALREADY_GROUP_MEMBER")))
    answer = (respond, api, old, guest, acceptance(guest), *((410, "INVITATION_CLOSED") if is_invite else ()))
    with ThreadPoolExecutor(2) as pool, other_conn(api) as side:
        side.sql("select 1 from members where member_id = %s for update", x.rep.id)
        one = pool.submit(*(again if is_invite else answer))
        wait_blocked(api, side)
        two = pool.submit(*(answer if is_invite else again))
        wait_blocked(api, side, 2)
        side.conn.rollback()
        one.result(10)
        two.result(10)
    assert [status for _, status, _ in invited_rows(api, x.id, guest.phone)] == (["CANCELED", "PENDING"] if is_invite else ["ACCEPTED"])


def test_inviting_the_same_number_together_leaves_one_open(api):
    x, phone = make_group(api), new_phone()
    with ThreadPoolExecutor(3) as pool:
        made = list(pool.map(lambda _: invite(api, x.id, x.people[0], phone)["invitation_id"], range(3)))
    assert len(set(made)) == 3
    assert [status for _, status, _ in invited_rows(api, x.id, phone)] == ["CANCELED", "CANCELED", "PENDING"]


def test_created_group_reaches_the_invited_phone(api):
    """만들기, 초대, 번호를 확인한 회원의 수락, 내 일행 찾기까지 이어진다."""
    rep, guest = person(api), qualify(api, person(api))
    group = create(api, rep, body={**BODY, "ready_at": "2100-01-01T00:00:00Z"})["group_id"]
    wanted = invite(api, group, rep, guest.phone)["invitation_id"]
    assert current(api, guest) is None  # 번호만으로는 일행에 들어가지 않는다
    [(participant, _, _)] = invited_rows(api, group, guest.phone)
    detail = read(api, participant, guest)
    assert (detail["invitation_id"], detail["ready_at"]) == (wanted, "2100-01-01T00:00:00Z")
    respond(api, participant, guest, acceptance(guest))
    found = current(api, guest)
    assert (found["group_id"], found["participant_id"], found["role"]) == (group, participant, "MEMBER")


# ---- 초대 조회


def test_reads_own_invitation(api):
    x = make_group(api, mode="EXTERNAL_POOL")
    who = person(api)
    participant = join(api, x.id, who, "PENDING", invite_expires_at=READY + timedelta(hours=1))
    res = api.client.get(f"/api/v1/customer/invitations/{invitation(api, participant)}", headers={"Authorization": f"Bearer {who.token}"})
    assert (res.status_code, res.json()["message"]) == (200, "초대 내용 조회를 완료했습니다.")
    assert res.json()["data"] == {
        "invitation_id": invitation(api, participant), "invite_status": "PENDING", "inviter_name": "김*", "mode": "EXTERNAL_POOL",
        "origin": ORIGIN, "ready_at": "2100-01-01T00:00:30Z", "expires_at": "2100-01-01T01:00:30Z"}
    assert state(api, x.id).events == []


@pytest.mark.parametrize("name, shown", [("김", "*"), ("남궁", "남*"), ("Alexander", "A*")])
def test_inviter_name_is_masked(api, name, shown):
    x = make_group(api, "PENDING")
    api.sql("update members set name = %s where member_id = %s", name, x.people[0].id)
    assert read(api, x.people[1].participant, x.people[1])["inviter_name"] == shown


def test_phone_invitation_needs_verified_number(api):
    x, who, stranger = make_group(api), person(api), person(api)
    phone = join(api, x.id, None, "PENDING", invite_channel="PHONE", invite_phone=who.phone)
    assert read(api, phone, who)["invite_status"] == "PENDING"
    read(api, phone, stranger, 404, "INVITATION_NOT_FOUND")
    api.sql("update members set phone_verified = false where member_id = %s", who.id)
    read(api, phone, who, 404, "INVITATION_NOT_FOUND")


def test_invitation_is_hidden_from_others(api):
    x, who = make_group(api, "ACCEPTED", "PENDING"), person(api)
    rep, member, invited = x.people
    for other in (rep, member, who):
        read(api, invited.participant, other, 404, "INVITATION_NOT_FOUND")
    link = join(api, x.id, None, "PENDING", invite_phone=who.phone)  # 대상을 모르는 링크
    read(api, link, who, 404, "INVITATION_NOT_FOUND")
    # 회원을 지정한 초대는 번호가 같아도 그 회원만 본다
    named = join(api, x.id, person(api), "PENDING", invite_channel="PHONE", invite_phone=who.phone)
    read(api, named, who, 404, "INVITATION_NOT_FOUND")
    api("GET", "/customer/invitations/inv_none", who.token, 404, "INVITATION_NOT_FOUND")
    # 닫힌 초대인지도 남에게는 알리지 않는다
    api.sql("update parties set party_status = 'CANCELED' where party_id = %s", x.id)
    read(api, invited.participant, who, 404, "INVITATION_NOT_FOUND")
    read(api, link, who, 404, "INVITATION_NOT_FOUND")


@pytest.mark.parametrize("table, change", [
    ("parties", "party_status = 'CANCELED'"), ("parties", "ready_at = null"), ("parties", "origin = null"),
    ("parties", "origin_name = ' '"), ("parties", "origin_address = null"),
    ("parties", "origin_name = E'\\t'"), ("parties", "origin_name = E' \\r\\n'"),
    ("parties", "origin_address = E'\\n'"), ("parties", "origin_address = E'\\t \\n'"),
    ("invited", "invite_expires_at = now()"), ("invited", "invite_expires_at = now() - interval '1 day'"),
    ("invited", "invite_status = 'CANCELED'"), ("invited", "invite_status = 'DECLINED'"), ("invited", "invite_status = 'EXPIRED'"),
    ("invited", "invite_status = 'ACCEPTED'"), ("rep", "invite_status = 'CANCELED'"),
    ("rep_member", "status = 'WITHDRAWN', withdrawn_at = now()"), ("rep_member", "status = 'SUSPENDED'")])
def test_closed_invitation(api, table, change):
    x = make_group(api, "PENDING")
    rep, invited = x.people
    read(api, invited.participant, invited)
    where, value = {"parties": ("parties {} where party_id", x.id), "invited": ("party_members {} where participant_id", invited.participant),
                    "rep": ("party_members {} where participant_id", rep.participant), "rep_member": ("members {} where member_id", rep.id)}[table]
    api.sql(f"update {where.format('set ' + change)} = %s", value)
    read(api, invited.participant, invited, 410, "INVITATION_CLOSED")
    read(api, invited.participant, person(api), 404, "INVITATION_NOT_FOUND")


def test_invitation_closes_on_request_or_two_representatives(api):
    x, y = make_group(api, "PENDING"), make_group(api, "PENDING")
    add_call(api, x.id, "COMPLETED")
    join(api, y.id, person(api), role="REPRESENTATIVE")
    for g in (x, y):
        read(api, g.people[1].participant, g.people[1], 410, "INVITATION_CLOSED")


# ---- 제외·나가기


def check_removed(api, group, before, target, action):
    """수락자가 빠졌다: 버전이 한 번 오르고, 남은 사람과 빠진 사람의 확인·동의가 지워지고, 이력이 한 건이다.
    스스로 나갔으면 이력이 LEFT, 대표가 뺐으면 CANCELED다."""
    after = state(api, group)
    assert after.party == (before.party[0], before.party[1] + 1)
    assert after.events == [*before.events, (target, action)]
    for participant, (status, *consents) in before.people.items():
        if participant == target:
            assert after.people[participant] == ("CANCELED", None, None, None)
        elif status == "ACCEPTED":
            assert after.people[participant] == ("ACCEPTED", None, None, None)
        else:
            assert after.people[participant] == (status, *consents)


@pytest.mark.parametrize("by", ["rep", "self"])
def test_accepted_member_goes_out(api, by):
    x = make_group(api, "ACCEPTED", "ACCEPTED", "PENDING")
    rep, gone, stays, _ = x.people
    api.sql("update parties set route_version = 4 where party_id = %s", x.id)
    api.sql("update party_members set confirmed_route_version = 4 where party_id = %s and invite_status = 'ACCEPTED'", x.id)
    plan = add(api, "route_plans", party_id=x.id, status="CONFIRMED", route_version=4, taxi_type="MEDIUM", detour_limit=10, duration_seconds=600,
               total_fare_est=9000, stops="[]")
    plans = api.sql("select * from route_plans where party_id = %s", x.id)
    before = state(api, x.id)
    # 빼기 전에는 경로도, 수락자의 확인과 동의도 모두 현행 버전으로 유효했다
    assert before.party == ("ACTIVE", 4) and api.sql("select status, route_version from route_plans where party_id = %s", x.id) == [("CONFIRMED", 4)]
    accepted = [consents for status, *consents in before.people.values() if status == "ACCEPTED"]
    assert len(accepted) == 3 and all(version == 4 and pool and mixed for version, pool, mixed in accepted)
    actor = rep if by == "rep" else gone
    res = api.client.delete(f"/api/v1/customer/groups/{x.id}/members/{gone.participant}", headers={"Authorization": f"Bearer {actor.token}"})
    assert (res.status_code, res.json()["message"]) == (200, "일행 제외·나가기를 완료했습니다.")
    done = {"participant_id": gone.participant, "invite_status": "CANCELED", "confirmed_count": 2}
    assert res.json()["data"] == done
    check_removed(api, x.id, before, gone.participant, "CANCELED" if by == "rep" else "LEFT")
    assert plans[0][0] == plan and api.sql("select * from route_plans where party_id = %s", x.id) == plans

    after = state(api, x.id)
    assert leave(api, x.id, gone.participant, rep) == done
    if by == "self":
        assert leave(api, x.id, gone.participant, gone) == done
    else:
        leave(api, x.id, gone.participant, gone, 404, "MEMBER_NOT_FOUND")
    leave(api, x.id, gone.participant, stays, 403, "NOT_GROUP_REPRESENTATIVE")
    leave(api, x.id, gone.participant, person(api), 404, "GROUP_NOT_FOUND")
    leave(api, x.id, stays.participant, gone, 404, "GROUP_NOT_FOUND")
    assert state(api, x.id) == after
    create(api, gone)


@pytest.mark.parametrize("by", ["rep", "self"])
def test_retry_is_refused_after_request(api, by):
    """접수한 뒤에는 이미 끝난 제외·나가기를 다시 보내도 접수가 먼저다. 권한이 없는 사람에게는 접수한 사실도 알리지 않는다."""
    x = make_group(api, "ACCEPTED", "ACCEPTED")
    rep, gone, _ = x.people
    leave(api, x.id, gone.participant, rep if by == "rep" else gone)
    add_call(api, x.id)
    after = state(api, x.id)
    leave(api, x.id, gone.participant, rep, 409, "GROUP_ALREADY_REQUESTED")
    leave(api, x.id, gone.participant, gone, *((404, "MEMBER_NOT_FOUND") if by == "rep" else (409, "GROUP_ALREADY_REQUESTED")))
    assert state(api, x.id) == after


@pytest.mark.parametrize("history, is_left", [
    ([], False), (["CANCELED"], False), (["LEFT", "CANCELED"], False), (["LEFT"], True), (["CANCELED", "LEFT"], True)])
def test_own_retry_needs_proof_of_leaving(api, history, is_left):
    """취소된 까닭은 마지막 이력으로 본다. 스스로 나간 근거가 없으면 본인에게도 성공으로 답하지 않는다."""
    x = make_group(api, "CANCELED")
    rep, gone = x.people
    for action in history:
        add(api, "invitation_events", participant_id=gone.participant, action=action)
    before = state(api, x.id)
    done = {"participant_id": gone.participant, "invite_status": "CANCELED", "confirmed_count": 1}
    if is_left:
        assert leave(api, x.id, gone.participant, gone) == done
    else:
        leave(api, x.id, gone.participant, gone, 404, "MEMBER_NOT_FOUND")
    assert leave(api, x.id, gone.participant, rep) == done
    assert state(api, x.id) == before


@pytest.mark.parametrize("latest, is_left", [
    (["LEFT", "CANCELED"], False), (["CANCELED", "LEFT"], False), (["LEFT", "UNKNOWN"], False), (["UNKNOWN", "LEFT"], False),
    (["UNKNOWN"], False), (["LEFT", "LEFT"], True)])
def test_latest_history_must_all_be_leaving(api, latest, is_left):
    """가장 늦은 시각의 이력이 여럿이면 넣은 순서로 고르지 않는다. 모두 LEFT일 때만 스스로 나간 것이고, 아니면 접수 뒤에도 본인에게는 404다."""
    x = make_group(api, "CANCELED")
    rep, gone = x.people
    at = datetime.now(timezone.utc)
    # 앞선 이력은 결과와 반대로 둔다. 가장 늦은 시각만 봐야 통과한다
    add(api, "invitation_events", participant_id=gone.participant, action="CANCELED" if is_left else "LEFT", occurred_at=at - timedelta(minutes=1))
    for action in latest:
        add(api, "invitation_events", participant_id=gone.participant, action=action, occurred_at=at)
    before = state(api, x.id)
    done = {"participant_id": gone.participant, "invite_status": "CANCELED", "confirmed_count": 1}
    refused = (404, "MEMBER_NOT_FOUND")
    assert leave(api, x.id, gone.participant, gone, *(() if is_left else refused)) == (done if is_left else None)
    assert leave(api, x.id, gone.participant, rep) == done
    add_call(api, x.id)
    leave(api, x.id, gone.participant, gone, *((409, "GROUP_ALREADY_REQUESTED") if is_left else refused))
    leave(api, x.id, gone.participant, rep, 409, "GROUP_ALREADY_REQUESTED")
    assert state(api, x.id) == before


@pytest.mark.parametrize("by", ["rep", "self"])
def test_history_is_timed_after_waiting(api, by):
    """이력의 시각은 거래를 시작한 때가 아니라 마지막 잠금(세션)까지 잡은 뒤의 DB 시각이다."""
    x = make_group(api, "ACCEPTED", "ACCEPTED")
    rep, gone, _ = x.people
    actor = rep if by == "rep" else gone
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        side.sql("select 1 from sessions where session_id = %s for update", actor.session)
        waiting = pool.submit(leave, api, x.id, gone.participant, actor)
        wait_blocked(api, side)
        still_locked = api.sql("select clock_timestamp()")[0][0]
        side.conn.rollback()
        waiting.result(10)
    assert api.sql("select action, occurred_at > %s and occurred_at <= clock_timestamp() from invitation_events where participant_id = %s",
                   still_locked, gone.participant) == [("CANCELED" if by == "rep" else "LEFT", True)]


@pytest.mark.parametrize("expired", [False, True])
def test_canceling_waiting_invitation_keeps_consents(api, expired):
    x = make_group(api, "ACCEPTED", "PENDING")
    rep, _, invited = x.people
    if expired:
        api.sql("update party_members set invite_expires_at = now() - interval '1 hour' where participant_id = %s", invited.participant)
    unknown = join(api, x.id, None, "PENDING")
    before = state(api, x.id)
    for participant in (invited.participant, unknown):
        for _ in range(2):
            assert leave(api, x.id, participant, rep) == {"participant_id": participant, "invite_status": "CANCELED", "confirmed_count": 2}
    after = state(api, x.id)
    assert after.party == before.party and after.events == [(invited.participant, "CANCELED"), (unknown, "CANCELED")]
    assert {k: v for k, v in after.people.items() if v[0] == "ACCEPTED"} == {k: v for k, v in before.people.items() if v[0] == "ACCEPTED"}
    read(api, invited.participant, invited, 410, "INVITATION_CLOSED")
    leave(api, x.id, invited.participant, invited, 404, "MEMBER_NOT_FOUND")
    assert state(api, x.id) == after


@pytest.mark.parametrize("action, count", [("cancel", 3), ("remove", 2), ("leave", 2), ("remove_inactive", 3)])
def test_removal_counts_like_the_list(api, action, count):
    """이용할 수 없게 된 수락자는 구성원 조회처럼 세지 않는다. 다시 보낸 제외도 같은 수를 준다."""
    x = make_group(api, "ACCEPTED", "ACCEPTED", "ACCEPTED", "PENDING")
    rep, gone, inactive, _, invited = x.people
    api.sql("update members set status = 'SUSPENDED' where member_id = %s", inactive.id)
    target, actor = {"cancel": (invited, rep), "remove": (gone, rep), "leave": (gone, gone), "remove_inactive": (inactive, rep)}[action]
    for _ in range(2):
        assert leave(api, x.id, target.participant, actor)["confirmed_count"] == count
        assert members(api, x.id, rep)["confirmed_count"] == count


def test_removal_is_refused(api):
    x, other = make_group(api, "ACCEPTED", "PENDING", "DECLINED", "EXPIRED"), make_group(api, "ACCEPTED")
    rep, member, invited, declined, expired = x.people
    before, untouched = state(api, x.id), state(api, other.id)
    leave(api, "pty_none", rep.participant, rep, 404, "GROUP_NOT_FOUND")
    for outsider in (other.people[0], person(api), invited, declined, expired):
        leave(api, x.id, member.participant, outsider, 404, "GROUP_NOT_FOUND")
    leave(api, x.id, invited.participant, invited, 404, "MEMBER_NOT_FOUND")
    for target in (rep.participant, invited.participant, other.people[1].participant, "ptc_none"):
        leave(api, x.id, target, member, 403, "NOT_GROUP_REPRESENTATIVE")
    for target in (declined.participant, expired.participant, other.people[1].participant, "ptc_none"):
        leave(api, x.id, target, rep, 404, "MEMBER_NOT_FOUND")
    assert state(api, x.id) == before and state(api, other.id) == untouched


@pytest.mark.parametrize("status", ["DECLINED", "EXPIRED"])
def test_closed_invitee_cannot_leave(api, status):
    """거절했거나 만료된 초대의 본인은 나갈 자리가 없다. 접수 전에도 뒤에도 같은 404이고 아무것도 바뀌지 않는다."""
    x = make_group(api, "ACCEPTED", status)
    who = x.people[2]
    before = state(api, x.id)
    assert leave(api, x.id, who.participant, who, 404, "MEMBER_NOT_FOUND") is None
    assert state(api, x.id) == before
    add_call(api, x.id)
    assert leave(api, x.id, who.participant, who, 404, "MEMBER_NOT_FOUND") is None
    assert state(api, x.id) == before


def test_two_representatives_have_no_power(api):
    """누가 대표인지 정할 수 없으면 대표 권한은 아무도 쓰지 못한다. 일반 수락자는 그대로 나갈 수 있다."""
    x = make_group(api, "ACCEPTED", "PENDING", "CANCELED")
    rep, member, invited, canceled = x.people
    second = person(api)
    second.participant = join(api, x.id, second, role="REPRESENTATIVE")
    before = state(api, x.id)

    def refuse_all():
        for who in (rep, second):
            for target in (rep, second, member, invited, canceled):
                leave(api, x.id, target.participant, who, 403, "NOT_GROUP_REPRESENTATIVE")
            leave(api, x.id, "ptc_none", who, 403, "NOT_GROUP_REPRESENTATIVE")
    refuse_all()
    assert state(api, x.id) == before
    leave(api, x.id, member.participant, member)
    check_removed(api, x.id, before, member.participant, "LEFT")
    after = state(api, x.id)
    add_call(api, x.id)
    refuse_all()
    assert state(api, x.id) == after


def test_representative_cannot_remove_another(api):
    x = make_group(api)
    other = join(api, x.id, person(api), "PENDING", role="REPRESENTATIVE")
    before = state(api, x.id)
    leave(api, x.id, other, x.people[0], 403, "NOT_GROUP_REPRESENTATIVE")
    assert state(api, x.id) == before


@pytest.mark.parametrize("status", ["REQUESTED", "BOARDED", "COMPLETED", "CANCELED"])
def test_requested_group_is_fixed(api, status):
    x = make_group(api, "ACCEPTED", "PENDING")
    rep, member, invited = x.people
    add_call(api, x.id, status)
    before = state(api, x.id)
    for target in (member, invited, rep):
        leave(api, x.id, target.participant, rep, 409, "GROUP_ALREADY_REQUESTED")
    leave(api, x.id, member.participant, member, 409, "GROUP_ALREADY_REQUESTED")
    leave(api, x.id, rep.participant, member, 403, "NOT_GROUP_REPRESENTATIVE")
    leave(api, x.id, member.participant, person(api), 404, "GROUP_NOT_FOUND")
    assert state(api, x.id) == before


def test_lone_representative_leaves_and_starts_again(api):
    who = person(api)
    first = create(api, who)
    group, participant = first["group_id"], first["members"][0]["participant_id"]
    create(api, who, 409, "ACTIVE_CALL_EXISTS")
    done = {"participant_id": participant, "invite_status": "CANCELED", "confirmed_count": 0}
    assert leave(api, group, participant, who) == done
    after = state(api, group)
    assert (after.party, after.people, after.events) == (("CANCELED", 2), {participant: ("CANCELED", None, None, None)}, [(participant, "LEFT")])
    assert leave(api, group, participant, who) == done
    leave(api, group, participant, person(api), 404, "GROUP_NOT_FOUND")
    assert state(api, group) == after
    assert create(api, who)["group_id"] != group


@pytest.mark.parametrize("status", ["ACCEPTED", "PENDING"])
def test_representative_stays_while_anyone_is_left(api, status):
    x = make_group(api, status, "DECLINED")
    rep, other, _ = x.people
    api.sql("update party_members set invite_expires_at = now() - interval '1 hour' where participant_id = %s", other.participant)
    before = state(api, x.id)
    leave(api, x.id, rep.participant, rep, 404, "MEMBER_NOT_FOUND")
    assert state(api, x.id) == before
    leave(api, x.id, other.participant, rep)
    assert leave(api, x.id, rep.participant, rep)["confirmed_count"] == 0
    assert state(api, x.id).party[0] == "CANCELED"


def test_member_leaves_after_representative_withdrew(api):
    x = make_group(api, "ACCEPTED", "ACCEPTED")
    rep, gone, stays = x.people
    api.sql("update members set status = 'WITHDRAWN', withdrawn_at = now() where member_id = %s", rep.id)
    before = state(api, x.id)
    leave(api, x.id, stays.participant, gone, 403, "NOT_GROUP_REPRESENTATIVE")
    leave(api, x.id, gone.participant, gone)
    check_removed(api, x.id, before, gone.participant, "LEFT")
    assert api.sql("select participant_id from party_members where party_id = %s and role = 'REPRESENTATIVE'", x.id) == [(rep.participant,)]


def test_inactive_group_is_not_found(api):
    x = make_group(api, "ACCEPTED", party_status="CANCELED")
    before = state(api, x.id)
    leave(api, x.id, x.people[1].participant, x.people[0], 404, "GROUP_NOT_FOUND")
    leave(api, x.id, x.people[1].participant, x.people[1], 404, "GROUP_NOT_FOUND")
    assert state(api, x.id) == before


@pytest.mark.parametrize("by", ["rep", "self"])
def test_removing_twice_at_the_same_time_counts_once(api, by):
    x = make_group(api, "ACCEPTED", "ACCEPTED")
    rep, gone, _ = x.people
    before = state(api, x.id)
    with ThreadPoolExecutor(4) as pool:
        done = list(pool.map(lambda who: leave(api, x.id, gone.participant, who), [rep if by == "rep" else gone] * 4))
    assert [d["confirmed_count"] for d in done] == [2] * 4
    check_removed(api, x.id, before, gone.participant, "CANCELED" if by == "rep" else "LEFT")


@pytest.mark.parametrize("first", ["rep", "self"])
def test_first_actor_decides_when_both_remove(api, first):
    """대표와 본인이 함께 보내면 먼저 일행을 잡은 쪽만 바꾸고, 뒤에 온 쪽은 앞의 결과에 맞는 재시도로 본다."""
    x = make_group(api, "ACCEPTED", "ACCEPTED")
    rep, gone, _ = x.people
    before = state(api, x.id)
    one, two = (rep, gone) if first == "rep" else (gone, rep)
    with ThreadPoolExecutor(2) as pool, other_conn(api) as side:
        side.sql("select 1 from members where member_id = %s for update", one.id)  # 먼저 온 쪽을 일행 잠금 뒤에 세워 둔다
        done = pool.submit(leave, api, x.id, gone.participant, one)
        wait_blocked(api, side)
        late = pool.submit(leave, api, x.id, gone.participant, two, *((404, "MEMBER_NOT_FOUND") if first == "rep" else ()))
        wait_blocked(api, side, 2)
        side.conn.rollback()
        assert done.result(10)["confirmed_count"] == 2
        assert late.result(10) == (None if first == "rep" else done.result())
    check_removed(api, x.id, before, gone.participant, "CANCELED" if first == "rep" else "LEFT")


def test_request_comes_first(api):
    """접수가 먼저 저장되면 제외는 끝나기를 기다렸다가 거절된다."""
    x = make_group(api, "ACCEPTED")
    rep, member = x.people
    before, policy = state(api, x.id), make_policy(api)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        add_call(side, x.id, policy=policy)
        waiting = pool.submit(leave, api, x.id, member.participant, rep, 409, "GROUP_ALREADY_REQUESTED")
        wait_blocked(api, side)
        side.conn.commit()
        waiting.result(10)
    assert state(api, x.id) == before


def test_removal_comes_first(api):
    """제외가 일행을 잡고 있으면 접수는 끼어들지 못하고, 끝난 뒤에는 줄어든 일행으로 접수된다."""
    x = make_group(api, "ACCEPTED", "ACCEPTED")
    rep, gone, stays = x.people
    before, policy = state(api, x.id), make_policy(api)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side, other_conn(api) as request:
        side.sql("select 1 from members where member_id = %s for update", rep.id)  # 제외를 일행 잠금 뒤에 세워 둔다
        waiting = pool.submit(leave, api, x.id, gone.participant, rep)
        wait_blocked(api, side)
        request.sql("set local lock_timeout = '300ms'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            add_call(request, x.id, policy=policy)
        request.conn.rollback()
        side.conn.rollback()
        assert waiting.result(10)["confirmed_count"] == 2
        add_call(request, x.id, policy=policy)
        request.conn.commit()
    check_removed(api, x.id, before, gone.participant, "CANCELED")
    # 접수된 뒤에는 이미 끝난 제외를 다시 보내도 거절한다
    for target in (stays, gone):
        leave(api, x.id, target.participant, rep, 409, "GROUP_ALREADY_REQUESTED")
    check_removed(api, x.id, before, gone.participant, "CANCELED")


@pytest.mark.parametrize("lone", [False, True])
def test_failed_history_rolls_everything_back(api, lone):
    x = make_group(api) if lone else make_group(api, "ACCEPTED", "ACCEPTED")
    target, name = x.people[0 if lone else 1].participant, f"fail_{uuid.uuid4().hex}"
    before = state(api, x.id)
    api.sql(f"create function {name}() returns trigger language plpgsql as $$ begin raise exception 'no history'; end $$")
    try:
        api.sql(f"create trigger {name} before insert on invitation_events for each row when (new.participant_id = '{target}') execute function {name}()")
        leave(api, x.id, target, x.people[0], 500, "INTERNAL_SERVER_ERROR")
        assert state(api, x.id) == before
    finally:
        api.sql(f"drop function {name}() cascade")
    leave(api, x.id, target, x.people[0])
    assert state(api, x.id).events == [(target, "LEFT" if lone else "CANCELED")]


# ---- 구성원 조회


def members(api, group, who, status=200, error=None):
    return api("GET", f"/customer/groups/{group}/members", who.token, status, error)


def place(**columns):
    return {"dropoff": "SRID=4326;POINT(127.0276 37.4979)", "dropoff_name": DROPOFF["name"], "dropoff_address": DROPOFF["address"], **columns}


def test_members_show_only_own_dropoff(api):
    x = make_group(api, "ACCEPTED")
    rep, member = x.people
    for who, name in ((rep, "김윤서"), (member, "박도윤")):
        api.sql("update members set name = %s where member_id = %s", name, who.id)
        for column, value in place().items():
            api.sql(f"update party_members set {column} = %s where participant_id = %s", value, who.participant)

    def shown(who, name, role, is_me):
        return {"participant_id": who.participant, "role": role, "display_name": name, "invite_status": "ACCEPTED", "is_phone_verified": True,
                "is_pool_agreed": True, "dropoff": DROPOFF if is_me else None}
    for me in (rep, member):
        assert members(api, x.id, me) == {"group_id": x.id, "route_version": 1, "confirmed_count": 2, "members": [
            shown(rep, "김윤서", "REPRESENTATIVE", me is rep), shown(member, "박도윤", "MEMBER", me is member)]}


def test_members_are_hidden_from_everyone_else(api):
    x = make_group(api, "PENDING", "DECLINED", "CANCELED", "EXPIRED")
    for who in (*x.people[1:], person(api), make_group(api).people[0]):
        members(api, x.id, who, 403, "NOT_GROUP_MEMBER")
    members(api, "pty_none", x.people[0], 404, "GROUP_NOT_FOUND")
    api.sql("update parties set party_status = 'CANCELED' where party_id = %s", x.id)
    for who in x.people[:2]:
        members(api, x.id, who, 404, "GROUP_NOT_FOUND")


@pytest.mark.parametrize("by", ["rep", "self"])
def test_removed_member_is_told_apart_from_a_missing_group(api, by):
    x = make_group(api, "ACCEPTED")
    rep, gone = x.people
    leave(api, x.id, gone.participant, rep if by == "rep" else gone)
    members(api, x.id, gone, 403, "NOT_GROUP_MEMBER")
    leave(api, x.id, rep.participant, rep)
    members(api, x.id, gone, 404, "GROUP_NOT_FOUND")


def test_representative_sees_what_can_be_removed(api):
    """대표에게만 답을 기다리는 초대와 이용할 수 없게 된 수락자를 상태와 ID로 알린다. 이름, 번호, 인증 여부는 주지 않는다."""
    x = make_group(api, "ACCEPTED", "ACCEPTED", "PENDING", "PENDING", "DECLINED", "CANCELED")
    rep, member, inactive, waiting, late, *_ = x.people
    api.sql("update members set status = 'SUSPENDED' where member_id = %s", inactive.id)
    api.sql("update party_members set invite_expires_at = now() where participant_id = %s", late.participant)
    phone = join(api, x.id, None, "PENDING", invite_channel="PHONE", invite_phone="01099998888", invite_seq=9)
    seen = members(api, x.id, rep)
    assert seen["confirmed_count"] == 2
    assert {m["participant_id"]: (m["invite_status"], m["display_name"], m["is_phone_verified"], m["dropoff"]) for m in seen["members"]} == {
        rep.participant: ("ACCEPTED", "김윤서", True, None), member.participant: ("ACCEPTED", "김윤서", True, None),
        inactive.participant: ("ACCEPTED", None, None, None), waiting.participant: ("PENDING", None, None, None),
        late.participant: ("EXPIRED", None, None, None), phone: ("PENDING", None, None, None)}
    assert not any(secret in json.dumps(seen) for secret in ("01099998888", *(p.phone for p in x.people)))
    assert [m["participant_id"] for m in members(api, x.id, member)["members"]] == [rep.participant, member.participant]
    # 목록에 준 줄은 모두 실제로 뺄 수 있다
    for target in (inactive.participant, waiting.participant, late.participant, phone):
        leave(api, x.id, target, rep)
    assert [m["participant_id"] for m in members(api, x.id, rep)["members"]] == [rep.participant, member.participant]


def test_two_representatives_see_only_accepted(api):
    x = make_group(api, "PENDING")
    second = person(api)
    second.participant = join(api, x.id, second, role="REPRESENTATIVE")
    for who in (x.people[0], second):
        assert {m["participant_id"] for m in members(api, x.id, who)["members"]} == {x.people[0].participant, second.participant}


@pytest.mark.parametrize("change", [*LOGIN_LOST, SESSION_MOVED])
@pytest.mark.parametrize("is_mine", [True, False])
def test_members_check_login_in_the_same_read(api, is_mine, change):
    x = make_group(api)
    who, group = x.people[0], x.id if is_mine else "pty_none"
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        side.sql("lock table party_members in access exclusive mode")
        waiting = pool.submit(members, api, group, who, 401, "UNAUTHORIZED")
        wait_blocked(api, side)
        side.sql(f"update {change} where member_id = %s", who.id)
        side.conn.commit()
        assert waiting.result(10) is None


# ---- 초대 응답


DECLINE = {"decision": "DECLINED"}
TERMS = ("SERVICE", "PRIVACY", "LOCATION")


def qualify(api, who):
    """수락할 수 있게 약관 동의, 본인 확인, 카드를 갖춘다."""
    for code in TERMS:
        add(api, "consent_events", member_id=who.id, terms_code=code, terms_version="1.0", action="AGREED")
    api.sql("update members set identity_verified = true where member_id = %s", who.id)
    who.card = add(api, "payment_methods", member_id=who.id, token_ref=uuid.uuid4().hex, card_company="국민", last_four="1234")
    return who


def acceptance(who, **changes):
    return {"decision": "ACCEPTED", "dropoff": DROPOFF, "method_id": who.card, "is_pool_agreed": False, "is_mixed_agreed": False, **changes}


def invited_group(api, *others, **columns):
    """마지막 사람이 답을 기다리는 일행. 모두 수락할 자격이 있다."""
    x = make_group(api, *others, "PENDING", **columns)
    for who in x.people:
        qualify(api, who)
    return SimpleNamespace(id=x.id, people=x.people, rep=x.people[0], invited=x.people[-1])


def respond(api, participant, who, body, status=200, error=None, headers=None):
    return api("POST", f"/customer/invitations/{invitation(api, participant)}/responses", who.token, status, error, json=body,
               headers=key() if headers is None else headers)


def told(api, participant):
    """초대 하나로 남은 이벤트와 알림."""
    wanted = invitation(api, participant)
    return SimpleNamespace(
        events=api.sql("select event_type, entity_kind, payload from outbox where entity_key = %s", wanted),
        notices=api.sql("select n.member_id, n.category, n.channel, n.result, n.target_type, n.target_id from notices n join outbox o using (outbox_id)"
                        " where o.entity_key = %s", wanted))


def check_untouched(api, x, before, participant=None):
    assert state(api, x.id) == before
    kept = told(api, participant or x.invited.participant)
    assert (kept.events, kept.notices) == ([], [])


def check_told(api, x, participant, status):
    kept = told(api, participant)
    assert kept.events == [("invitation.updated", "INVITATION", {
        "invitation_id": invitation(api, participant), "group_id": x.id, "participant_id": participant, "invite_status": status})]
    assert kept.notices == [(x.rep.id, "INVITATION", "APP", "SENT", None, None)]


@pytest.mark.parametrize("mixed", [True, False])
def test_accepting_joins_the_group(api, mixed):
    x = invited_group(api, "ACCEPTED")
    rep, member, who = x.people
    before = state(api, x.id)
    data = respond(api, who.participant, who, acceptance(who, is_mixed_agreed=mixed))
    [(replied_at,)] = api.sql("select replied_at from party_members where participant_id = %s", who.participant)
    assert data == {"participant_id": who.participant, "group_id": x.id, "invite_status": "ACCEPTED",
                    "replied_at": replied_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    after = state(api, x.id)
    assert after.party == ("ACTIVE", before.party[1] + 1) and after.events == [(who.participant, "ACCEPTED")]
    # 앞의 확인과 동의는 모두 지우고, 이번에 답한 본인의 동의만 남긴다
    for p in (rep, member):
        assert after.people[p.participant] == ("ACCEPTED", None, None, None)
    assert after.people[who.participant] == ("ACCEPTED", None, None, replied_at if mixed else None)
    assert api.sql("select member_id, method_id, dropoff_name, dropoff_address, st_y(dropoff::geometry), st_x(dropoff::geometry)"
                   " from party_members where participant_id = %s", who.participant) == [
        (who.id, who.card, DROPOFF["name"], DROPOFF["address"], DROPOFF["lat"], DROPOFF["lng"])]
    assert api.sql("select occurred_at from invitation_events where participant_id = %s", who.participant) == [(replied_at,)]
    check_told(api, x, who.participant, "ACCEPTED")
    assert members(api, x.id, who)["confirmed_count"] == 3
    seen = api("GET", "/customer/me/notifications", rep.token)["items"]
    assert [(n["category"], n["title"]) for n in seen] == [("INVITATION", "초대한 분이 일행에 들어왔어요")]
    for p in (member, who):
        assert api("GET", "/customer/me/notifications", p.token)["items"] == []


def test_declining_needs_nothing_and_keeps_the_group(api):
    x = make_group(api, "ACCEPTED")
    who = person(api, verified=False)
    who.participant = join(api, x.id, who, "PENDING")
    x.rep = x.people[0]
    before = state(api, x.id)
    data = respond(api, who.participant, who, DECLINE)
    assert (data["invite_status"], data["group_id"], data["participant_id"]) == ("DECLINED", x.id, who.participant)
    after = state(api, x.id)
    assert after.party == before.party and after.events == [(who.participant, "DECLINED")]
    assert after.people == {**before.people, who.participant: ("DECLINED", None, None, None)}
    check_told(api, x, who.participant, "DECLINED")


@pytest.mark.parametrize("body", [
    {}, {"decision": None}, {"decision": "accepted"}, {"decision": "ACCEPTED"},
    *[{"dropoff": value} for value in (MISSING, None, "강남역", {**DROPOFF, "lat": "37.5"}, {**DROPOFF, "name": " "}, {**DROPOFF, "lng": 181})],
    *[{"method_id": value} for value in (MISSING, None, "", " ", 1)],
    *[{name: value} for name in ("is_pool_agreed", "is_mixed_agreed") for value in (None, "true", 1)]])
def test_response_refuses_bad_body(api, body):
    x = invited_group(api)
    before = state(api, x.id)
    if body and "decision" not in body:
        body = {name: value for name, value in acceptance(x.invited, **body).items() if value is not MISSING}
    respond(api, x.invited.participant, x.invited, body, 400, "INVALID_REQUEST")
    check_untouched(api, x, before)


@pytest.mark.parametrize("mode", ["PARTY_ONLY", "EXTERNAL_POOL"])
def test_missing_consents_mean_no(api, mode):
    """보내지 않은 동의는 동의하지 않은 것이다. 외부 동승이면 그대로 거절한다."""
    x = invited_group(api, mode=mode)
    who, before = x.invited, state(api, x.id)
    body = {name: value for name, value in acceptance(who).items() if name not in ("is_pool_agreed", "is_mixed_agreed")}
    if mode == "EXTERNAL_POOL":
        respond(api, who.participant, who, body, 409, "POOL_CONSENT_REQUIRED")
        return check_untouched(api, x, before)
    respond(api, who.participant, who, body)
    assert state(api, x.id).people[who.participant] == ("ACCEPTED", None, None, None)


# 조회와 응답이 같은 사람에게 답하는지


@pytest.mark.parametrize("answer", ["read", "accept", "decline"])
def test_only_the_invited_person_can_answer(api, answer):
    x = invited_group(api, "ACCEPTED")
    rep, member, invited = x.people
    who = qualify(api, person(api))

    def refuse(participant, other):
        if answer == "read":
            return read(api, participant, other, 404, "INVITATION_NOT_FOUND")
        respond(api, participant, other, acceptance(other) if answer == "accept" else DECLINE, 404, "INVITATION_NOT_FOUND")
    link = join(api, x.id, None, "PENDING", invite_phone=who.phone)  # 대상을 모르는 링크
    named = join(api, x.id, person(api), "PENDING", invite_channel="PHONE", invite_phone=who.phone)
    mine = join(api, x.id, None, "PENDING", invite_channel="PHONE", invite_phone=rep.phone)  # 대표의 번호로 보낸 초대
    before = state(api, x.id)
    for other in (rep, member, who):
        refuse(invited.participant, other)
    refuse(link, who)
    refuse(named, who)
    refuse(mine, rep)
    assert state(api, x.id) == before


@pytest.mark.parametrize("status", ["ACCEPTED", "DECLINED", "CANCELED", "EXPIRED", "PENDING"])
def test_phone_invitation_excludes_people_with_history(api, status):
    """같은 일행에 다른 참여 기록이 있으면 번호가 같아도 조회와 응답이 모두 404다."""
    x = make_group(api, status)
    who = qualify(api, x.people[1])
    phone = join(api, x.id, None, "PENDING", invite_channel="PHONE", invite_phone=who.phone)
    before = state(api, x.id)
    read(api, phone, who, 404, "INVITATION_NOT_FOUND")
    for body in (acceptance(who), DECLINE):
        respond(api, phone, who, body, 404, "INVITATION_NOT_FOUND")
    assert state(api, x.id) == before


def test_verified_number_accepts_phone_invitation(api):
    x, who = make_group(api), qualify(api, person(api))
    x.rep = x.people[0]
    phone = join(api, x.id, None, "PENDING", invite_channel="PHONE", invite_phone=who.phone)
    api.sql("update members set phone_verified = false where member_id = %s", who.id)
    respond(api, phone, who, acceptance(who), 404, "INVITATION_NOT_FOUND")
    api.sql("update members set phone_verified = true where member_id = %s", who.id)
    assert respond(api, phone, who, acceptance(who))["participant_id"] == phone
    assert api.sql("select member_id, method_id from party_members where participant_id = %s", phone) == [(who.id, who.card)]
    check_told(api, x, phone, "ACCEPTED")


@pytest.mark.parametrize("change", [
    "parties set ready_at = null where party_id = %(group)s", "parties set party_status = 'CANCELED' where party_id = %(group)s",
    "party_members set invite_expires_at = now() where participant_id = %(invited)s",
    "party_members set invite_status = 'CANCELED' where participant_id = %(invited)s",
    "party_members set invite_status = 'EXPIRED' where participant_id = %(invited)s",
    "members set status = 'SUSPENDED' where member_id = %(rep)s", "members set status = 'WITHDRAWN', withdrawn_at = now() where member_id = %(member)s"])
def test_closed_invitation_cannot_be_answered(api, change):
    x = invited_group(api, "ACCEPTED")
    rep, member, who = x.people
    api.conn.execute(f"update {change}", {"group": x.id, "invited": who.participant, "rep": rep.id, "member": member.id})
    before = state(api, x.id)
    read(api, who.participant, who, 410, "INVITATION_CLOSED")
    for body in (acceptance(who), DECLINE):
        respond(api, who.participant, who, body, 410, "INVITATION_CLOSED")
    check_untouched(api, x, before)


def test_requested_group_takes_no_answer(api):
    x = invited_group(api)
    add_call(api, x.id)
    before = state(api, x.id)
    for body in (acceptance(x.invited), DECLINE):
        respond(api, x.invited.participant, x.invited, body, 410, "INVITATION_CLOSED")
    check_untouched(api, x, before)


@pytest.mark.parametrize("first", ["ACCEPTED", "DECLINED"])
def test_invitation_is_answered_once(api, first):
    x = invited_group(api)
    who = x.invited
    respond(api, who.participant, who, acceptance(who) if first == "ACCEPTED" else DECLINE)
    after = state(api, x.id)
    for body in (acceptance(who), DECLINE):
        respond(api, who.participant, who, body, 409, "INVITATION_ALREADY_ANSWERED")
    assert state(api, x.id) == after
    check_told(api, x, who.participant, first)


# 수락할 자격


@pytest.mark.parametrize("code", TERMS)
@pytest.mark.parametrize("change", ["missing", "revoked", "tied"])
def test_accepting_needs_latest_required_terms(api, code, change):
    x = invited_group(api)
    who = x.invited
    if change == "missing":
        api.sql("delete from consent_events where member_id = %s and terms_code = %s", who.id, code)
    else:
        api.sql("insert into consent_events (member_id, terms_code, terms_version, action, occurred_at) select member_id, terms_code, terms_version, 'REVOKED',"
                " occurred_at + %s::interval from consent_events where member_id = %s and terms_code = %s", "0" if change == "tied" else "1 second", who.id, code)
    before = state(api, x.id)
    respond(api, who.participant, who, acceptance(who), 403, "REQUIRED_CONSENT_MISSING")
    check_untouched(api, x, before)
    api.sql("insert into consent_events (member_id, terms_code, terms_version, action, occurred_at) values (%s, %s, '1.0', 'AGREED', now() + interval '1 minute')",
            who.id, code)
    respond(api, who.participant, who, acceptance(who))


@pytest.mark.parametrize("target", [0, 1, 2])
def test_accepting_needs_everyones_verified_phone(api, target):
    """일행 전용도 대표, 먼저 수락한 사람, 본인이 모두 인증해야 한다. 거절에는 필요 없다."""
    x = invited_group(api, "ACCEPTED")
    who = x.invited
    api.sql("update members set phone_verified = false where member_id = %s", x.people[target].id)
    before = state(api, x.id)
    respond(api, who.participant, who, acceptance(who), 403, "PHONE_VERIFICATION_REQUIRED")
    check_untouched(api, x, before)
    respond(api, who.participant, who, DECLINE)


def test_unverified_representative_creates_but_nobody_joins_until_verified(api):
    """만들 때는 인증을 따지지 않는 계약을 그대로 둔다."""
    rep, who = person(api, verified=False), qualify(api, person(api))
    group = create(api, rep)["group_id"]
    api.sql("update parties set ready_at = %s where party_id = %s", READY, group)
    participant = join(api, group, who, "PENDING")
    respond(api, participant, who, acceptance(who), 403, "PHONE_VERIFICATION_REQUIRED")
    api.sql("update members set phone_verified = true where member_id = %s", rep.id)
    respond(api, participant, who, acceptance(who))


@pytest.mark.parametrize("card", ["none", "others", "disabled"])
def test_accepting_needs_own_card(api, card):
    x = invited_group(api)
    who = x.invited
    if card == "disabled":
        api.sql("update payment_methods set disabled_at = now() where method_id = %s", who.card)
    method = {"none": "pm_none", "others": x.rep.card, "disabled": who.card}[card]
    before, headers = state(api, x.id), key()
    respond(api, who.participant, who, acceptance(who, method_id=method), 404, "PAYMENT_METHOD_NOT_FOUND", headers)
    check_untouched(api, x, before)
    assert api.sql("select 1 from idempotency_keys where user_id = %s", who.id) == []


@pytest.mark.parametrize("busy", ["group", "call"])
def test_accepting_needs_no_other_ride(api, busy):
    x, other = invited_group(api), make_group(api)
    who = x.invited
    join(api, other.id, who)
    if busy == "call":
        call = add_call(api, other.id)
    before = state(api, x.id)
    respond(api, who.participant, who, acceptance(who), 409, "ACTIVE_CALL_EXISTS")
    check_untouched(api, x, before)
    if busy == "call":
        api.sql("update calls set status = 'COMPLETED' where call_id = %s", call)
        respond(api, who.participant, who, acceptance(who))
    else:
        respond(api, who.participant, who, DECLINE)


@pytest.mark.parametrize("mode, others", [("PARTY_ONLY", 2), ("EXTERNAL_POOL", 1)])
def test_group_has_limited_seats(api, mode, others):
    x = invited_group(api, *["ACCEPTED"] * others, mode=mode)
    who, body = x.invited, acceptance(x.invited, is_pool_agreed=True)
    before = state(api, x.id)
    respond(api, who.participant, who, body, 409, "GROUP_FULL")
    check_untouched(api, x, before)
    leave(api, x.id, x.people[1].participant, x.rep)
    respond(api, who.participant, who, body)
    assert members(api, x.id, who)["confirmed_count"] == others + 1


@pytest.mark.parametrize("target", ["rep", "invited"])
@pytest.mark.parametrize("change", ["identity_verified = false", "gender = 'MALE'", "phone_verified = false"])
def test_external_pool_checks_everyone(api, target, change):
    x = invited_group(api, mode="EXTERNAL_POOL")
    who = x.invited
    api.sql(f"update members set {change} where member_id = %s", getattr(x, target).id)
    before = state(api, x.id)
    expected = "PHONE_VERIFICATION_REQUIRED" if (target, change) == ("invited", "phone_verified = false") else "POOL_NOT_ELIGIBLE"
    respond(api, who.participant, who, acceptance(who, is_pool_agreed=True), 403, expected)
    check_untouched(api, x, before)


def test_external_pool_needs_own_consent_and_never_fills_the_representative(api):
    x = invited_group(api, mode="EXTERNAL_POOL")
    who = x.invited
    before = state(api, x.id)
    respond(api, who.participant, who, acceptance(who), 409, "POOL_CONSENT_REQUIRED")
    check_untouched(api, x, before)
    respond(api, who.participant, who, acceptance(who, is_pool_agreed=True))
    after = state(api, x.id)
    assert after.people[x.rep.participant] == ("ACCEPTED", None, None, None)
    assert after.people[who.participant][2] is not None and after.people[who.participant][3] is None


# 재시도


def test_same_answer_key_replays(api):
    x, headers = invited_group(api), key()
    who = x.invited
    wanted, body = invitation(api, who.participant), acceptance(who)

    def send(_=None):
        res = api.client.post(f"/api/v1/customer/invitations/{wanted}/responses", headers={"Authorization": f"Bearer {who.token}", **headers}, json=body)
        return res.status_code, res.json()
    with ThreadPoolExecutor(3) as pool:
        first, *again = pool.map(send, range(3))
    assert first[0] == 200 and all(answer == first for answer in [*again, send()])
    respond(api, who.participant, who, DECLINE, 409, "IDEMPOTENCY_KEY_REUSED", headers)
    assert state(api, x.id).party[1] == 2
    check_told(api, x, who.participant, "ACCEPTED")


def test_answer_key_is_optional(api):
    x = invited_group(api)
    who = x.invited
    respond(api, who.participant, who, DECLINE, 400, "INVALID_REQUEST", {"Idempotency-Key": "abc"})
    respond(api, who.participant, who, DECLINE, headers={})
    respond(api, who.participant, who, DECLINE, 409, "INVITATION_ALREADY_ANSWERED", {})
    check_told(api, x, who.participant, "DECLINED")


@pytest.mark.parametrize("change", LOGIN_LOST)
def test_answer_replay_checks_login_again(api, change):
    x, headers = invited_group(api), key()
    who = x.invited
    respond(api, who.participant, who, DECLINE, headers=headers)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        *saved, response = side.sql("delete from idempotency_keys where user_id = %s returning user_id, key, request_hash, response", who.id)[0]
        side.sql("insert into idempotency_keys (user_id, key, request_hash, response) values (%s, %s, %s, %s)", *saved, Jsonb(response))
        waiting = pool.submit(respond, api, who.participant, who, DECLINE, 401, "UNAUTHORIZED", headers)
        wait_blocked(api, side)
        side.sql(f"update {change} where member_id = %s", who.id)
        side.conn.commit()
        waiting.result(10)
    check_told(api, x, who.participant, "DECLINED")


# 경합과 복구


@pytest.mark.parametrize("headers", [None, {}])
@pytest.mark.parametrize("change", LOGIN_LOST)
def test_answer_checks_login_after_waiting(api, change, headers):
    x = invited_group(api)
    who, before = x.invited, state(api, x.id)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        side.sql("select 1 from parties where party_id = %s for update", x.id)
        waiting = pool.submit(respond, api, who.participant, who, acceptance(who), 401, "UNAUTHORIZED", headers)
        wait_blocked(api, side)
        side.sql(f"update {change} where member_id = %s", who.id)
        side.conn.commit()
        waiting.result(10)
    check_untouched(api, x, before)


@pytest.mark.parametrize("answer", ["accept", "decline"])
@pytest.mark.parametrize("table, column, status, error", [
    ("sessions", "expires_at", 401, "UNAUTHORIZED"), ("party_members", "invite_expires_at", 410, "INVITATION_CLOSED")])
def test_deadline_passes_while_answer_waits(api, table, column, status, error, answer):
    """잠금을 기다리는 사이에 기한이 저절로 지나도, 잠금을 모두 얻은 뒤의 시각으로 막는다."""
    x = invited_group(api)
    who = x.invited
    deadline = api.sql("select clock_timestamp() + interval '2 seconds'")[0][0]
    api.sql(f"update {table} set {column} = %s where member_id = %s", deadline, who.id)
    before = state(api, x.id)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        side.sql("select 1 from parties where party_id = %s for update", x.id)
        waiting = pool.submit(respond, api, who.participant, who, acceptance(who) if answer == "accept" else DECLINE, status, error)
        wait_blocked(api, side)
        assert api.sql("select clock_timestamp() < %s", deadline) == [(True,)]
        api.sql("select pg_sleep_until(%s::timestamptz + interval '50 milliseconds')", deadline)
        side.conn.rollback()
        waiting.result(10)
    check_untouched(api, x, before)


@pytest.mark.parametrize("action", ["read", "accept", "decline", "list"])
def test_invitation_ends_at_the_second_it_shows(api, action):
    """화면에는 초까지만 보인다. 저장된 기한의 초 아래가 남았어도 보이는 시각이 되면 조회, 응답, 목록 모두 끝난 초대다."""
    x = invited_group(api)
    who, before = x.invited, state(api, x.id)
    api.sql("select pg_sleep_until(date_trunc('second', clock_timestamp()) + interval '1 second')")  # 초가 막 바뀐 때부터 1초 가까이 남긴다
    api.sql("update party_members set invite_expires_at = date_trunc('second', clock_timestamp()) + interval '999 milliseconds' where participant_id = %s",
            who.participant)
    if action == "read":
        read(api, who.participant, who, 410, "INVITATION_CLOSED")
    elif action == "list":
        assert {m["participant_id"]: m["invite_status"] for m in members(api, x.id, x.rep)["members"]}[who.participant] == "EXPIRED"
    else:
        respond(api, who.participant, who, acceptance(who) if action == "accept" else DECLINE, 410, "INVITATION_CLOSED")
    check_untouched(api, x, before)


@pytest.mark.parametrize("last, is_keyed", [("notices", True), ("notices", False), ("idempotency_keys", True)])
@pytest.mark.parametrize("table, column, status, error", [
    ("sessions", "expires_at", 401, "UNAUTHORIZED"), ("party_members", "invite_expires_at", 410, "INVITATION_CLOSED")])
def test_deadline_passes_after_everything_is_saved(api, table, column, status, error, last, is_keyed):
    """검사를 모두 지나 알림이나 키까지 저장하는 사이에 기한이 지나도, 커밋하기 직전에 다시 보고 전부 되돌린다."""
    x, headers, name = invited_group(api), key() if is_keyed else {}, f"slow_{uuid.uuid4().hex}"
    who, before = x.invited, state(api, x.id)
    deadline = api.sql("select clock_timestamp() + interval '3 seconds'")[0][0]
    api.sql(f"update {table} set {column} = %s where member_id = %s", deadline, who.id)
    event, target = {"notices": ("insert", f"new.member_id = '{x.rep.id}'"), "idempotency_keys": ("update", f"new.user_id = '{who.id}'")}[last]
    api.sql(f"create function {name}() returns trigger language plpgsql as $$ begin"
            f" perform pg_sleep_until('{deadline.isoformat()}'::timestamptz + interval '50 milliseconds'); return new; end $$")
    try:
        api.sql(f"create trigger {name} before {event} on {last} for each row when ({target}) execute function {name}()")
        respond(api, who.participant, who, acceptance(who), status, error, headers)
        assert api.sql("select clock_timestamp() > %s", deadline) == [(True,)]  # 앞에서 걸린 것이 아니라 저장을 마치고 걸렸다
    finally:
        api.sql(f"drop function {name}() cascade")
    check_untouched(api, x, before)
    assert api.sql("select method_id, replied_at, dropoff_name from party_members where participant_id = %s", who.participant) == [(None, None, None)]
    assert api.sql("select 1 from idempotency_keys where user_id = %s", who.id) == []


def test_saved_answer_is_replayed_after_the_deadline(api):
    """이미 저장된 응답은 기한이 지난 뒤 같은 키로 다시 보내도 처음 결과를 준다. 조회는 그때 410이다."""
    x, headers = invited_group(api), key()
    who = x.invited
    first = respond(api, who.participant, who, acceptance(who), headers=headers)
    api.sql("update party_members set invite_expires_at = now() - interval '1 day' where participant_id = %s", who.participant)
    read(api, who.participant, who, 410, "INVITATION_CLOSED")
    assert respond(api, who.participant, who, acceptance(who), headers=headers) == first
    check_told(api, x, who.participant, "ACCEPTED")


def test_card_deleted_first_blocks_acceptance(api):
    x = invited_group(api)
    who, before = x.invited, state(api, x.id)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        side.sql("select 1 from members where member_id = %s for update", who.id)
        waiting = pool.submit(respond, api, who.participant, who, acceptance(who), 404, "PAYMENT_METHOD_NOT_FOUND")
        wait_blocked(api, side)
        side.sql("update payment_methods set disabled_at = now() where method_id = %s", who.card)
        side.conn.commit()
        waiting.result(10)
    check_untouched(api, x, before)


def answers(api, *sent):
    """여럿이 한꺼번에 답한다. (참여자, 사람, 본문)마다 (상태, 오류)를 준다."""
    paths = [f"/api/v1/customer/invitations/{invitation(api, participant)}/responses" for participant, _, _ in sent]

    def go(path, one):
        res = api.client.post(path, headers={"Authorization": f"Bearer {one[1].token}", **key()}, json=one[2])
        return res.status_code, res.json()["error"]
    with ThreadPoolExecutor(len(sent)) as pool:
        return list(pool.map(go, paths, sent))


def test_last_seat_goes_to_one(api):
    x = invited_group(api, "ACCEPTED", "PENDING")
    rivals = x.people[2:]
    done = answers(api, *[(who.participant, who, acceptance(who)) for who in rivals])
    assert sorted(done, key=str) == [(200, None), (409, "GROUP_FULL")]
    winner, loser = rivals if done[0][0] == 200 else rivals[::-1]
    after = state(api, x.id)
    assert after.party[1] == 2 and after.events == [(winner.participant, "ACCEPTED")]
    assert after.people[loser.participant][0] == "PENDING"
    check_told(api, x, winner.participant, "ACCEPTED")
    assert told(api, loser.participant).events == []


def test_one_person_joins_only_one_group(api):
    x, y = invited_group(api), make_group(api)
    who = x.invited
    other = join(api, y.id, who, "PENDING")
    done = answers(api, (who.participant, who, acceptance(who)), (other, who, acceptance(who)))
    assert sorted(done, key=str) == [(200, None), (409, "ACTIVE_CALL_EXISTS")]
    assert api.sql("select count(*) from party_members where member_id = %s and invite_status = 'ACCEPTED'", who.id) == [(1,)]


def test_accept_and_decline_together_keep_one(api):
    x = invited_group(api)
    who = x.invited
    done = answers(api, (who.participant, who, acceptance(who)), (who.participant, who, DECLINE))
    assert sorted(done, key=str) == [(200, None), (409, "INVITATION_ALREADY_ANSWERED")]
    check_told(api, x, who.participant, "ACCEPTED" if done[0][0] == 200 else "DECLINED")


def test_cancellation_comes_first(api):
    x = invited_group(api)
    who = x.invited
    with ThreadPoolExecutor(2) as pool, other_conn(api) as side:
        side.sql("select 1 from members where member_id = %s for update", x.rep.id)  # 취소를 일행 잠금 뒤에 세워 둔다
        canceling = pool.submit(leave, api, x.id, who.participant, x.rep)
        wait_blocked(api, side)
        waiting = pool.submit(respond, api, who.participant, who, acceptance(who), 410, "INVITATION_CLOSED")
        wait_blocked(api, side, 2)
        side.conn.rollback()
        canceling.result(10)
        waiting.result(10)
    after = state(api, x.id)
    assert after.people[who.participant][0] == "CANCELED" and after.events == [(who.participant, "CANCELED")]
    assert told(api, who.participant).events == []


def test_answer_waits_for_request(api):
    """접수가 먼저 저장되면 응답은 끝나기를 기다렸다가 닫힌 초대로 거절된다."""
    x, policy = invited_group(api), make_policy(api)
    who, before = x.invited, state(api, x.id)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        add_call(side, x.id, policy=policy)
        waiting = pool.submit(respond, api, who.participant, who, acceptance(who), 410, "INVITATION_CLOSED")
        wait_blocked(api, side)
        side.conn.commit()
        waiting.result(10)
    check_untouched(api, x, before)


def requestable_group(api):
    """두 사람이 경로까지 확인해 실제 접수 API로 바로 부를 수 있고, 답을 기다리는 초대가 하나 있는 일행."""
    g, who = confirmed_group(api, 2, consent=False), qualify(api, person(api))
    api.sql("update parties set ready_at = %s, origin_address = %s where party_id = %s", READY, ORIGIN["address"], g.id)
    who.participant = join(api, g.id, who, "PENDING", invite_seq=3)
    return g, who


@pytest.mark.parametrize("answer", ["accept", "decline"])
def test_real_request_comes_first(api, answer):
    """실제 접수가 일행을 먼저 잡으면 응답은 기다렸다가 닫힌 초대로 거절되고, 초대는 접수가 만료로 끝낸다."""
    g, who = requestable_group(api)
    with ThreadPoolExecutor(2) as pool, other_conn(api) as side:
        side.sql("select 1 from members where member_id = %s for update", g.rep.id)  # 접수를 일행 잠금 뒤에 세워 둔다
        requesting = pool.submit(request_call, api, g.rep, together(api, g, "PARTY_ONLY"))
        wait_blocked(api, side)
        waiting = pool.submit(respond, api, who.participant, who, acceptance(who) if answer == "accept" else DECLINE, 410, "INVITATION_CLOSED")
        wait_blocked(api, side, 2)
        side.conn.rollback()
        call = requesting.result(10)["call_id"]
        waiting.result(10)
    assert api.sql("select call_id from calls where party_id = %s", g.id) == [(call,)]
    after = state(api, g.id)
    assert after.people[who.participant][0] == "EXPIRED" and after.events == [(who.participant, "EXPIRED")]
    assert told(api, who.participant).events == []


@pytest.mark.parametrize("answer", ["accept", "decline"])
def test_answer_comes_before_real_request(api, answer):
    """응답이 먼저 일행을 잡으면 실제 접수는 바뀐 일행으로 판단한다. 수락이면 인원과 경로가 달라져 거절되고, 거절이면 그대로 접수된다."""
    g, who = requestable_group(api)
    is_accepted = answer == "accept"
    with ThreadPoolExecutor(2) as pool, other_conn(api) as side:
        side.sql("select 1 from members where member_id = %s for update", g.rep.id)  # 응답을 일행 잠금 뒤에 세워 둔다
        answering = pool.submit(respond, api, who.participant, who, acceptance(who) if is_accepted else DECLINE)
        wait_blocked(api, side)
        requesting = pool.submit(request_call, api, g.rep, together(api, g, "PARTY_ONLY"), *((422, "INVALID_CALL_CONDITION") if is_accepted else ()))
        wait_blocked(api, side, 2)
        side.conn.rollback()
        answering.result(10)
        requesting.result(10)
    status = "ACCEPTED" if is_accepted else "DECLINED"
    assert api.sql("select count(*) from calls where party_id = %s", g.id) == [(0 if is_accepted else 1,)]
    after = state(api, g.id)
    assert after.people[who.participant][0] == status and after.events == [(who.participant, status)]
    check_told(api, g, who.participant, status)


@pytest.mark.parametrize("answer", ["accept", "decline"])
@pytest.mark.parametrize("table", ["invitation_events", "outbox", "notices"])
def test_failed_answer_rolls_back_and_recovers(api, table, answer):
    """이력, 이벤트, 알림 가운데 하나라도 남기지 못하면 응답도 없던 일이 되고, 같은 키로 다시 보내면 한 번만 저장된다."""
    x, headers, name = invited_group(api), key(), f"fail_{uuid.uuid4().hex}"
    who = x.invited
    body = acceptance(who) if answer == "accept" else DECLINE
    before = state(api, x.id)
    saved = "select member_id, method_id, replied_at, dropoff_name from party_members where participant_id = %s"
    row = api.sql(saved, who.participant)
    target = {"invitation_events": f"new.participant_id = '{who.participant}'", "outbox": f"new.entity_key = '{invitation(api, who.participant)}'",
              "notices": f"new.member_id = '{x.rep.id}'"}[table]
    api.sql(f"create function {name}() returns trigger language plpgsql as $$ begin raise exception 'no {table}'; end $$")
    try:
        api.sql(f"create trigger {name} before insert on {table} for each row when ({target}) execute function {name}()")
        respond(api, who.participant, who, body, 500, "INTERNAL_SERVER_ERROR", headers)
        check_untouched(api, x, before)
        assert api.sql(saved, who.participant) == row
        assert api.sql("select 1 from idempotency_keys where user_id = %s", who.id) == []
    finally:
        api.sql(f"drop function {name}() cascade")
    first = respond(api, who.participant, who, body, headers=headers)
    assert respond(api, who.participant, who, body, headers=headers) == first
    status = "ACCEPTED" if answer == "accept" else "DECLINED"
    assert state(api, x.id).events == [(who.participant, status)]
    check_told(api, x, who.participant, status)
