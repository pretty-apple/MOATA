"""일행 만들기·초대 조회·제외와 나가기. 실제 HTTP와 이 실행만의 임시 DB로 본다. 줄은 시험마다 새로 만든다."""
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
    phone = f"010{uuid.uuid4().int % 10**8:08}"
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
                                          ("DELETE", "/customer/groups/pty_none/members/ptc_none")])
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
