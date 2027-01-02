"""승객 호출 접수. 실제 Postgres와 HTTP로 확인하고, 아직 없는 E(결제)의 prepare_payment만 규격대로 대신한다."""
import asyncio
import json
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import count
from types import ModuleType, SimpleNamespace

import psycopg
import pytest
from test_boarding import add, key

from core.http import ApiError

numbers = count(5_000_001)
HERE = {"name": "잠실종합운동장", "address": "서울 송파구 올림픽로 25", "lat": 37.5154, "lng": 127.0731}
THERE = {"name": "문정역", "address": "서울 송파구 문정동 100-1", "lat": 37.4952, "lng": 127.1144}
VIA = {"name": "잠실역", "address": "서울 송파구 올림픽로 265", "lat": 37.5133, "lng": 127.1001}
TABLES = ("parties", "party_members", "calls", "call_conditions", "invitation_events", "idempotency_keys", "benefit_entries")
SEARCH_LIMITS = ("gender_rule", "max_size", "walk_limit", "wait_limit", "detour_limit")
PARTY_OF = "(select party_id from calls where call_id = %s)"


@pytest.fixture(autouse=True)
def payments(monkeypatch):
    """시험에서만 E를 대신한다. 넘겨받은 연결로 실제 표를 읽고 쓴다. 혜택의 부호와 오류는 여기서만 쓰는 것이며 E의 규칙을 정하지 않는다."""
    fake = SimpleNamespace(asked=[], reserved=[], error=None)

    async def reserve(conn, member_id, participant_id, kind, amount, coupon_id=None):
        await conn.execute("insert into benefit_entries (member_id, participant_id, coupon_id, kind, action, amount, request_key)"
                           " values (%s, %s, %s, %s, 'RESERVE', %s, %s)", (member_id, participant_id, coupon_id, kind, -amount, f"reserve:{kind}:{participant_id}"))

    async def prepare_payment(conn, *, member_id, participant_id, payment_type, method_id, coupon_id, point_amount):
        fake.asked.append({"member_id": member_id, "participant_id": participant_id, "payment_type": payment_type, "method_id": method_id,
                           "coupon_id": coupon_id, "point_amount": point_amount})
        mode, = await (await conn.execute("select mode from party_members join parties using (party_id) where participant_id = %s and member_id = %s",
                                          (participant_id, member_id))).fetchone()
        if payment_type == "CARD" and not await (await conn.execute(
                "select 1 from payment_methods where method_id = %s and member_id = %s and disabled_at is null for share", (method_id, member_id))).fetchone():
            raise ApiError(404, "PAYMENT_METHOD_NOT_FOUND", "결제 카드를 찾을 수 없습니다.")
        if (coupon_id or point_amount) and (mode, payment_type) != ("EXTERNAL_POOL", "CARD"):
            raise ApiError(422, "BENEFIT_NOT_APPLICABLE", "이 호출에는 혜택을 쓸 수 없습니다.")
        await conn.execute("update party_members set method_id = %s where participant_id = %s", (method_id, participant_id))
        if coupon_id:
            coupon = await (await conn.execute("select amount from coupons where coupon_id = %s and member_id = %s and expires_at > now() for update",
                                               (coupon_id, member_id))).fetchone()
            if not coupon:
                raise ApiError(422, "BENEFIT_NOT_APPLICABLE", "쿠폰을 쓸 수 없습니다.")
            await reserve(conn, member_id, participant_id, "COUPON", coupon[0], coupon_id)
        if point_amount:
            balance, = await (await conn.execute("select coalesce(sum(amount), 0) from benefit_entries where member_id = %s and kind = 'POINT'", (member_id,))).fetchone()
            if balance < point_amount:
                raise ApiError(422, "BENEFIT_NOT_APPLICABLE", "포인트가 부족합니다.")
            await reserve(conn, member_id, participant_id, "POINT", point_amount)
        fake.reserved += await (await conn.execute("select count(*) from benefit_entries where participant_id = %s and action = 'RESERVE'", (participant_id,))).fetchone()
        if fake.error:
            raise fake.error
    package, module = ModuleType("payments"), ModuleType("payments.calls")
    module.prepare_payment, package.calls = prepare_payment, module
    monkeypatch.setitem(sys.modules, "payments", package)
    monkeypatch.setitem(sys.modules, "payments.calls", module)
    return fake


@pytest.fixture
def saved(api, monkeypatch):
    """접수의 (call_id, version)을 두 때로 나눠 본다.

    written은 저장한 직후 아직 커밋하지 않은 때의 관찰이고, outside는 그때 다른 연결에서 보이는 호출 수다.
    sent는 201 응답을 실제로 받은 뒤의 시험 전달이다. 새로 접수한 호출마다 한 번이며, 같은 키의 다시 보내기는 새 접수가 아니다.
    """
    from calls import create
    real, ask, waiting = create._save_call, api.client.request, {}
    seen = SimpleNamespace(written=[], outside=[], sent=[], error=None)

    async def save(conn, *args):
        call = await real(conn, *args)
        seen.written.append((call["call_id"], call["version"]))
        seen.outside.append(api.sql("select count(*) from calls where call_id = %s", call["call_id"])[0][0])
        if seen.error:
            raise seen.error
        waiting[call["call_id"]] = call["version"]
        return call

    def request(*args, **kw):
        res = ask(*args, **kw)
        if res.status_code == 201:
            call_id = res.json()["data"]["call_id"]
            version = waiting.pop(call_id, None)
            if version is not None:
                seen.sent.append((call_id, version))
        return res
    monkeypatch.setattr(create, "_save_call", save)
    monkeypatch.setattr(api.client, "request", request)
    return seen


def point(place):
    return f"SRID=4326;POINT({place['lng']} {place['lat']})"


def z(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def exact(at):
    """z()는 초 아래를 버린다. 준비 시각의 경계를 볼 때는 마이크로초까지 보낸다."""
    return at.astimezone(timezone.utc).isoformat(timespec="microseconds")


def ready(api, **later):
    return z(api.sql("select clock_timestamp()")[0][0] + timedelta(**later))


def card(api, who, **columns):
    return add(api, "payment_methods", member_id=who.id, token_ref=uuid.uuid4().hex, card_company="신한", last_four="1234", **columns)


def person(api, app):
    """test_boarding의 번호를 함께 쓰면 거기서 만드는 차량 번호가 밀려 test_drivers의 1000번대와 겹친다. 0100은 test_boarding과 test_accounts가 쓰지 않는 번호다."""
    from core.auth import create_access_token
    phone = f"0100{next(numbers):07}"
    if app == "customer":
        user = add(api, "members", phone=phone, name="김윤서", gender="FEMALE", birth_date="2001-03-15")
    else:
        user = add(api, "drivers", phone=phone, name="김도현", password_hash="x", status="ACTIVE")
    owner = "member_id" if app == "customer" else "driver_id"
    session = add(api, "sessions", **{owner: user}, refresh_token_hash=uuid.uuid4().hex, expires_at=datetime.now(timezone.utc) + timedelta(days=1))
    return SimpleNamespace(id=user, token=create_access_token(app, user, session)[0])


def customer(api):
    who = person(api, "customer")
    api.sql("update members set phone_verified = true, identity_verified = true where member_id = %s", who.id)
    who.card = card(api, who)
    return who


def benefits(api, who):
    """1000P와 쿠폰 한 장을 주고, 신청에 그대로 넣을 칸을 돌려준다."""
    add(api, "benefit_entries", member_id=who.id, kind="POINT", action="ISSUE", amount=1000, request_key=uuid.uuid4().hex)
    coupon = add(api, "coupons", member_id=who.id, coupon_code=uuid.uuid4().hex, name="첫 동승", amount=2000, condition="외부 동승",
                 expires_at=datetime.now(timezone.utc) + timedelta(days=1))
    return {"coupon_id": coupon, "point_amount": 1000}


def group(api, size=1, consent=True, people=None):
    """경로를 모두 확인했고 아직 접수하지 않은 초대 일행."""
    now, version = datetime.now(timezone.utc), 2
    party = add(api, "parties", party_status="ACTIVE", mode="PARTY_ONLY", route_version=version, origin=point(HERE), origin_name=HERE["name"])
    people = people or [customer(api) for _ in range(size)]
    for i, p in enumerate(people):
        invited = {"invite_channel": "LINK", "invite_expires_at": now + timedelta(days=1), "method_id": p.card} if i else {}
        p.participant = add(api, "party_members", party_id=party, member_id=p.id, role="MEMBER" if i else "REPRESENTATIVE", invite_status="ACCEPTED",
                            invite_seq=i + 1, confirmed_route_version=version, dropoff=point(VIA if i else THERE), dropoff_name=(VIA if i else THERE)["name"],
                            dropoff_address=(VIA if i else THERE)["address"], pool_consent_at=now if consent else None, **invited)
    # 동행자는 모두 VIA에서 먼저 내리고 대표가 THERE에서 내린다
    stops = [{"participant_ids": ids} for ids in ([p.participant for p in people[1:]], [people[0].participant]) if ids]
    return SimpleNamespace(id=party, people=people, rep=people[0], route=plan(api, party, version, stops))


def plan(api, party, version, stops, status="CONFIRMED"):
    return add(api, "route_plans", party_id=party, status=status, route_version=version, taxi_type="MEDIUM", detour_limit=10, duration_seconds=1200,
               total_fare_est=12000, stops=json.dumps(stops))


def solo(api, who, **changes):
    """값이 None인 칸은 보내지 않는다."""
    body = {"mode": "SOLO", "origin": HERE, "destination": THERE, "taxi_type": "MEDIUM", "headcount": 2, "ready_at": ready(api), "wait_limit_minutes": 15,
            "payment_type": "CARD", "method_id": who.card, **changes}
    return {k: v for k, v in body.items() if v is not None}


def together(api, g, mode="EXTERNAL_POOL", **changes):
    return solo(api, g.rep, **{"mode": mode, "group_id": g.id, "route_plan_id": g.route, "headcount": len(g.people),
                               "gender_rule": "SAME_GENDER" if mode == "EXTERNAL_POOL" else None, **changes})


def post(api, who, body, status=201, error=None, headers=None):
    return api("POST", "/customer/calls", who.token, status, error, content=json.dumps(body), headers={"Content-Type": "application/json", **(headers or key())})


def traces(api, g=None):
    """접수에 실패하면 하나도 달라지지 않아야 하는 것."""
    found = [api.sql(f"select count(*) from {table}") for table in TABLES]
    if g:
        found += [api.sql("select p::text from parties p where party_id = %s", g.id),
                  api.sql("select m::text from party_members m where party_id = %s order by participant_id", g.id)]
    return found


def refuse(api, who, body, status, error, g=None):
    before = traces(api, g)
    post(api, who, body, status, error)
    assert traces(api, g) == before


def kept(api, g):
    """이 일행으로 남은 호출, 조건, 혜택 예약의 수."""
    return api.sql("select (select count(*) from calls where party_id = %s),"
                   " (select count(*) from call_conditions join calls using (call_id) where party_id = %s),"
                   " (select count(*) from benefit_entries join party_members using (participant_id) where party_id = %s and action = 'RESERVE')", g.id, g.id, g.id)[0]


def owe(api, who):
    party = add(api, "parties", party_status="ENDED", mode="SOLO")
    rider = add(api, "party_members", party_id=party, member_id=who.id, role="REPRESENTATIVE", invite_status="ACCEPTED", invite_seq=1)
    ride = f"ride_{uuid.uuid4().hex}"
    api.sql("set session_replication_role = replica")
    api.sql("insert into trip_passengers (ride_id, trip_party_id, participant_id) values (%s, 'x', %s)", ride, rider)
    api.sql("insert into order_shares (order_id, ride_id, amount, effective_amount, basis, settlement_status) values ('x', %s, 9000, 8000, '{}', 'BILLED')", ride)
    api.sql("set session_replication_role = default")


def connect(api):
    return psycopg.connect(api.conn.info.dsn, password=api.conn.info.password)


def after_waiting(api, who, body, lock, change, status=201, error=None, headers=None):
    """lock을 쥔 채 신청을 보내고, 신청이 바로 그 연결을 기다리는 동안 change를 커밋한다."""
    with ThreadPoolExecutor(1) as pool, connect(api) as other:
        other.execute(*lock)
        asking, until = pool.submit(post, api, who, body, status, error, headers), time.monotonic() + 5
        while not api.sql("select count(*) from pg_stat_activity where datname = current_database() and %s = any(pg_blocking_pids(pid))",
                          other.info.backend_pid)[0][0]:
            assert time.monotonic() < until, "잠금을 기다리지 않음"
            time.sleep(0.01)
        change(other)
        other.commit()
        return asking.result(timeout=10)


def current_policy(api):
    return api.sql("select policy_id from fare_policies where region = '서울' and fare_rule <> '{}' and valid_from <= clock_timestamp()"
                   " and (valid_to is null or valid_to > clock_timestamp()) order by valid_from desc, version desc limit 1")[0][0]


def policy_lock(policy_id):
    return "select 1 from fare_policies where policy_id = %s for update", (policy_id,)


def policy_of(api, call_id):
    return api.sql("select policy_id from calls where call_id = %s", call_id)[0][0]


def as_dispatch(api, work):
    """배차처럼 따로 연 연결에서 읽는다."""
    async def go():
        async with await psycopg.AsyncConnection.connect(api.conn.info.dsn, password=api.conn.info.password) as conn:
            return await work(conn)
    return asyncio.run(go())


def consume(api, call_id, version, between=lambda: None):
    """접수 알림을 받은 쪽. 한 연결의 한 트랜잭션에서 읽고, 그 버전 그대로 지금 찾을 수 있는 호출이면 배차가 읽은 내용을, 아니면 None을 준다.

    between은 버전을 읽고 호출을 잠그기 전에 다른 연결이 한 일이다.
    """
    from dispatch import repository, search
    if not isinstance(call_id, str) or type(version) is not int:
        return None

    async def read(conn):
        async with conn.transaction():
            versions = await search.expected_versions(conn, [call_id])
            between()
            calls = await repository.load_calls(conn, [call_id])
            return versions.get(call_id), calls.get(call_id), await repository.clock(conn)
    expected, call, now = as_dispatch(api, read)
    return call if call and is_searchable(call, version, expected, now) else None


def is_searchable(call, version, expected, now):
    limits, people = call["limits"], call["people"]
    return (call["version"] == version and expected == (call["version"], call["route_version"], call["dispatch_generation"])
            and (call["mode"], call["status"]) == ("EXTERNAL_POOL", "REQUESTED")
            and limits is not None and all(limits[name] is not None for name in SEARCH_LIMITS)
            and call["wait_limit_at"] is not None and limits["ready_at"] <= now < call["wait_limit_at"]
            and len(people) == limits["headcount"] and [p["participant_id"] for p in people if p["role"] == "REPRESENTATIVE"] == [call["rep_id"]]
            and all(p["status"] == "ACTIVE" and p["phone_verified"] and p["pool_consent_at"] and p["dropoff"] for p in people))


# --- 시험 자료

def test_accounts_do_not_use_the_shared_numbers(api):
    import test_boarding
    before = repr(test_boarding.numbers)
    group(api, 2)
    person(api, "driver")
    assert repr(test_boarding.numbers) == before


# --- 성공

def test_solo_call(api, payments):
    me = customer(api)
    data = post(api, me, solo(api, me, headcount=4, via=VIA))
    requested_at, limit = (datetime.fromisoformat(data[k]) for k in ("requested_at", "wait_limit_at"))
    assert limit - requested_at == timedelta(minutes=15)
    assert data == {"call_id": data["call_id"], "mode": "SOLO", "status": "REQUESTED", "origin": HERE, "destination": THERE, "headcount": 4,
                    "requested_at": data["requested_at"], "wait_limit_at": data["wait_limit_at"], "state_version": 1}
    assert api("GET", "/customer/calls/current", me.token)["call"] == data
    [(party, version, via, via_name, payment, scheduled, route, rule)] = api.sql(
        "select party_id, c.version, st_y(via::geometry), via_name, payment_type, scheduled_at, route_plan_id, fare_rule <> '{}'"
        " from calls c join fare_policies using (policy_id) where call_id = %s", data["call_id"])
    assert (version, via, via_name, payment, scheduled, route, rule) == (1, VIA["lat"], VIA["name"], "CARD", None, None, True)
    assert api.sql("select mode, party_status, ready_at is not null from parties where party_id = %s", party) == [("SOLO", "ACTIVE", True)]
    [(rider, member, role, accepted, method)] = api.sql("select participant_id, member_id, role, invite_status, method_id from party_members where party_id = %s", party)
    assert (member, role, accepted, method) == (me.id, "REPRESENTATIVE", "ACCEPTED", me.card)
    assert payments.asked == [{"member_id": me.id, "participant_id": rider, "payment_type": "CARD", "method_id": me.card, "coupon_id": None, "point_amount": 0}]


@pytest.mark.parametrize("changes", [
    {"payment_type": "ON_SITE", "method_id": None}, {"taxi_type": "DELUXE"}, {"taxi_type": "DELUXE", "headcount": 1}, {"point_amount": 0}])
def test_other_solo_calls(api, changes):
    me = customer(api)
    post(api, me, solo(api, me, **changes))


def test_solo_call_keeps_no_pool_conditions(api):
    me = customer(api)
    call = post(api, me, solo(api, me, gender_rule="ANY", max_size=3, walk_limit_minutes=5, detour_limit_minutes=6))["call_id"]
    assert api.sql("select gender_rule, max_size, walk_limit, detour_limit, wait_limit from call_conditions where call_id = %s", call) == [(None, None, None, None, 15)]


@pytest.mark.parametrize("minutes, late", [(0, 0), (0, 4), (5, 4), (10, 0)])
def test_ready_time(api, minutes, late):
    me = customer(api)
    at = ready(api, minutes=minutes, seconds=-late)
    call = post(api, me, solo(api, me, ready_at=at))["call_id"]
    assert z(api.sql("select ready_at from call_conditions where call_id = %s", call)[0][0]) == at


@pytest.fixture
def fixed_time(api, monkeypatch):
    """접수가 처음과 마지막에 읽는 시각을 하나로 고정한다. 초 아래가 0이 아니어서 어디서든 잘라 내면 경계가 어긋난다."""
    from calls import create
    at = api.sql("select date_trunc('second', clock_timestamp())")[0][0] + timedelta(microseconds=123456)

    async def clock(_):
        return at
    monkeypatch.setattr(create, "clock", clock)
    return at


def saved_ready_times(api, call_id):
    return api.sql("select p.ready_at, n.ready_at from calls c join parties p using (party_id) join call_conditions n using (call_id) where call_id = %s", call_id)


@pytest.mark.parametrize("minutes", [0, 5, 10])
@pytest.mark.parametrize("offset", [{"seconds": -10}, {"seconds": 0}, {"seconds": 2}, {"seconds": 3}])
def test_ready_time_within_the_window(api, fixed_time, minutes, offset):
    """세 선택 모두 10초 전부터 3초 뒤까지 양 끝을 포함해 받고, 보낸 시각을 그대로 남긴다."""
    me, at = customer(api), fixed_time + timedelta(minutes=minutes) + timedelta(**offset)
    call = post(api, me, solo(api, me, ready_at=exact(at)))["call_id"]
    assert saved_ready_times(api, call) == [(at, at)]


@pytest.mark.parametrize("minutes", [0, 5, 10])
@pytest.mark.parametrize("offset", [{"seconds": -10, "microseconds": -1}, {"seconds": 3, "microseconds": 1}])
def test_ready_time_just_outside_the_window(api, payments, fixed_time, minutes, offset):
    me, at = customer(api), fixed_time + timedelta(minutes=minutes) + timedelta(**offset)
    refuse(api, me, solo(api, me, ready_at=exact(at)), 400, "INVALID_REQUEST")
    assert payments.asked == []


def test_group_call_keeps_the_ready_time_it_was_sent(api, fixed_time):
    """일행의 준비 시각은 새로 만들지 않고 고쳐 쓰므로 혼자 부를 때와 따로 본다."""
    g, at = group(api), fixed_time + timedelta(seconds=3)
    call = post(api, g.rep, together(api, g, ready_at=exact(at)))["call_id"]
    assert saved_ready_times(api, call) == [(at, at)]


def test_party_only_call_ends_open_invitations(api):
    g = group(api, 2, consent=False)
    invited = [add(api, "party_members", party_id=g.id, role="MEMBER", invite_status=status, invite_seq=9, invite_channel="LINK",
                   invite_expires_at=datetime.now(timezone.utc) + timedelta(days=1)) for status in ("PENDING", "DECLINED")]
    data = post(api, g.rep, together(api, g, "PARTY_ONLY"))
    assert (data["mode"], data["headcount"]) == ("PARTY_ONLY", 2)
    assert api.sql("select party_id, route_plan_id from calls where call_id = %s", data["call_id"]) == [(g.id, g.route)]
    assert dict(api.sql("select participant_id, invite_status from party_members where party_id = %s", g.id)) == {
        **{p.participant: "ACCEPTED" for p in g.people}, invited[0]: "EXPIRED", invited[1]: "DECLINED"}
    assert api.sql("select participant_id, action from invitation_events where participant_id = any(%s)", invited) == [(invited[0], "EXPIRED")]
    assert api("GET", "/customer/calls/current", g.people[1].token)["call"]["call_id"] == data["call_id"]


def test_party_only_call_keeps_the_detour_of_its_route(api):
    g = group(api, 2)
    api.sql("update route_plans set detour_limit = 6 where route_plan_id = %s", g.route)
    refuse(api, g.rep, together(api, g, "PARTY_ONLY", detour_limit_minutes=10), 409, "ROUTE_VERSION_CONFLICT", g)
    call = post(api, g.rep, together(api, g, "PARTY_ONLY"))["call_id"]
    assert api.sql("select detour_limit from call_conditions where call_id = %s", call) == [(6,)]


def test_pool_call_keeps_the_consent_and_records_the_mode(api, payments):
    g = group(api, 2)
    benefit = benefits(api, g.rep)
    consents = api.sql("select pool_consent_at from party_members where party_id = %s order by participant_id", g.id)
    call = post(api, g.rep, together(api, g, max_size=3, walk_limit_minutes=3, detour_limit_minutes=10, **benefit))["call_id"]
    assert api.sql("select pool_consent_at from party_members where party_id = %s order by participant_id", g.id) == consents
    assert api.sql("select mode from parties where party_id = %s", g.id) == [("EXTERNAL_POOL",)]
    assert api.sql("select gender_rule, max_size, walk_limit, wait_limit, detour_limit from call_conditions where call_id = %s", call) == [("SAME_GENDER", 3, 3, 15, 10)]
    assert [(a["participant_id"], a["coupon_id"], a["point_amount"]) for a in payments.asked] == [(g.rep.participant, benefit["coupon_id"], 1000)]
    assert api.sql("select member_id, participant_id, kind, coupon_id from benefit_entries where action = 'RESERVE' and member_id = %s order by kind", g.rep.id) == [
        (g.rep.id, g.rep.participant, "COUPON", benefit["coupon_id"]), (g.rep.id, g.rep.participant, "POINT", None)]


@pytest.mark.parametrize("preferences, limits", [(None, (3, 8, 10)), ({"max_size": 2, "walk_limit": 5, "detour_limit": 10}, (2, 5, 10))])
def test_missing_limits_come_from_the_saved_preferences(api, preferences, limits):
    g = group(api)
    if preferences:
        add(api, "ride_preferences", member_id=g.rep.id, taxi_type="MEDIUM", gender_rule="SAME_GENDER", wait_limit=20, **preferences)
    call = post(api, g.rep, together(api, g))["call_id"]
    assert api.sql("select max_size, walk_limit, detour_limit from call_conditions where call_id = %s", call) == [limits]


def test_preferred_zone_must_be_open(api):
    me, venue = customer(api), add(api, "event_venues", name="잠실종합운동장")
    zone, closed = (add(api, "zones", event_venue_id=venue, name="A구역", location=point(HERE), status=status, sign_text="안내판") for status in ("OPEN", "CLOSED"))
    for bad in (closed, "zone_none"):
        refuse(api, me, solo(api, me, preferred_zone_id=bad), 422, "INVALID_CALL_CONDITION")
    call = post(api, me, solo(api, me, preferred_zone_id=zone))["call_id"]
    assert api.sql("select zone_id from call_conditions where call_id = %s", call) == [(zone,)]


# --- 인증과 형식

def test_only_customers_with_a_key(api):
    me = customer(api)
    body = solo(api, me)
    for token in (None, person(api, "driver").token):
        api("POST", "/customer/calls", token, 401, "UNAUTHORIZED", json=body, headers=key())
    for headers in ({}, {"Idempotency-Key": "1"}):
        api("POST", "/customer/calls", me.token, 400, "INVALID_REQUEST", json=body, headers=headers)
    api.sql("update sessions set revoked_at = now() where member_id = %s", me.id)
    refuse(api, me, body, 401, "UNAUTHORIZED")


@pytest.mark.parametrize("changes", [
    {"mode": "TAXI"}, {"headcount": "2"}, {"headcount": True}, {"headcount": 2.0}, {"headcount": 0}, {"wait_limit_minutes": "15"}, {"wait_limit_minutes": 0},
    {"origin": {**HERE, "lat": "37.5"}}, {"origin": {**HERE, "lat": True}}, {"origin": {**HERE, "lat": 90.1}}, {"origin": {**HERE, "lng": float("nan")}},
    {"origin": {**HERE, "lng": float("inf")}}, {"origin": {**HERE, "name": "  "}}, {"destination": {**THERE, "address": ""}}, {"destination": {"name": "문정역"}},
    {"ready_at": "어제"}, {"ready_at": 1782000000}, {"ready_at": "2026-13-01T00:00:00Z"}, {"ready_at": "2026-12-24T22:00:00+09:00"}, {"ready_at": "2026-12-24T13:00:00"},
    {"method_id": None}, {"point_amount": 1001}, {"point_amount": -1}, {"point_amount": 1.5}, {"group_id": "pty_1"}, {"route_plan_id": "rtp_1"},
    {"mode": "PARTY_ONLY"}, {"mode": "EXTERNAL_POOL"}, {"version": 1}, {"origin": None}])
def test_malformed_request(api, changes):
    me = customer(api)
    refuse(api, me, solo(api, me, **changes), 400, "INVALID_REQUEST")


@pytest.mark.parametrize("later", [{"seconds": -30}, {"minutes": 3}, {"minutes": 11}, {"days": 1}])
def test_ready_time_outside_the_choices(api, later):
    me = customer(api)
    refuse(api, me, solo(api, me, ready_at=ready(api, **later)), 400, "INVALID_REQUEST")


# --- 조건

@pytest.mark.parametrize("changes", [
    {"headcount": 5}, {"payment_type": "ON_SITE", "taxi_type": "LARGE"}, {"payment_type": "ON_SITE", "ready_in": 5}, {"ready_in": 10, "wait_limit_minutes": 10},
    {"via": VIA, "taxi_type": "DELUXE"}, {"via": VIA, "taxi_type": "LARGE"}])
def test_solo_conditions(api, changes):
    me, changes = customer(api), dict(changes)
    at = ready(api, minutes=changes.pop("ready_in", 0))
    refuse(api, me, solo(api, me, ready_at=at, **changes), 422, "INVALID_CALL_CONDITION")


def test_large_taxi_has_no_fare_policy(api, payments):
    """형식은 맞는 차종이라 400이 아니다. 서울 요금 정책에 미터 요금이 없어 받지 않는다."""
    me, g = customer(api), group(api)
    for headcount in (1, 4):
        refuse(api, me, solo(api, me, taxi_type="LARGE", headcount=headcount), 422, "INVALID_CALL_CONDITION")
    api.sql("update route_plans set taxi_type = 'LARGE' where party_id = %s", g.id)
    refuse(api, g.rep, together(api, g, "PARTY_ONLY", taxi_type="LARGE"), 422, "INVALID_CALL_CONDITION", g)
    assert payments.asked == []


@pytest.mark.parametrize("changes", [
    {"mode": "SOLO"}, {"taxi_type": "LARGE"}, {"taxi_type": "DELUXE"}, {"gender_rule": "ANY"}, {"wait_limit_minutes": 7}, {"walk_limit_minutes": 4},
    {"detour_limit_minutes": 5}, {"max_size": 2}, {"max_size": 4}, {"payment_type": "ON_SITE"}, {"via": VIA}, {"headcount": 1}, {"headcount": 3}])
def test_pool_conditions(api, changes):
    g = group(api, 2)
    refuse(api, g.rep, together(api, g, **changes), 422, "INVALID_CALL_CONDITION", g)


# --- 회원 상태

@pytest.mark.parametrize("action", ["CALL_LIMIT", "SUSPENSION"])
@pytest.mark.parametrize("who", [0, 1])
def test_restricted_member(api, action, who):
    g = group(api, 2)
    sanction = add(api, "sanctions", member_id=g.people[who].id, source_type="AUTO", action=action, status="ACTIVE", reason="반복 취소")
    refuse(api, g.rep, together(api, g), 403, "CALL_RESTRICTED", g)
    api.sql("update sanctions set starts_at = now() - interval '2 days', ends_at = now() - interval '1 day' where sanction_id = %s", sanction)
    post(api, g.rep, together(api, g))


def test_self_cancel_limit_tells_when_it_ends(api):
    """본인의 당일 자진 취소 제한만 풀리는 시각을 알려 준다. 동행자의 제한과 운영자의 제한은 알리지 않는다."""
    g = group(api, 2)
    ends_at = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(microsecond=0)
    clock = f"{ends_at + timedelta(hours=9):%H:%M}"

    def told():
        return send(api, g.rep, together(api, g), key()).json()
    for who in (1, 0):
        add(api, "sanctions", member_id=g.people[who].id, source_type="AUTO", action="CALL_LIMIT", status="ACTIVE", reason="당일 자진 취소 3회", ends_at=ends_at)
        assert told()["error"] == "CALL_RESTRICTED" and (f"{clock}까지" in told()["message"]) == (who == 0)
    add(api, "sanctions", member_id=g.rep.id, source_type="AUTO", action="SUSPENSION", status="ACTIVE", reason="정지")
    assert told()["error"] == "CALL_RESTRICTED" and clock not in told()["message"]


def test_suspended_companion(api):
    g = group(api, 2)
    api.sql("update members set status = 'SUSPENDED' where member_id = %s", g.people[1].id)
    refuse(api, g.rep, together(api, g), 403, "CALL_RESTRICTED", g)


@pytest.mark.parametrize("who", [0, 1])
def test_unpaid_member(api, who):
    g = group(api, 2)
    owe(api, g.people[who])
    refuse(api, g.rep, together(api, g), 409, "UNPAID_SHARE_EXISTS", g)


def test_one_call_at_a_time(api):
    g, me = group(api, 2), customer(api)
    refuse(api, g.people[1], solo(api, g.people[1]), 409, "ACTIVE_CALL_EXISTS")  # 아직 접수하지 않은 일행에 들어 있다
    call = post(api, me, solo(api, me))["call_id"]
    refuse(api, me, solo(api, me), 409, "ACTIVE_CALL_EXISTS")
    api.sql("update calls set status = 'CANCELED' where call_id = %s", call)
    post(api, me, solo(api, me))


def test_group_of_an_ended_call_is_not_used_again(api):
    g = group(api)
    call = post(api, g.rep, together(api, g))["call_id"]
    refuse(api, g.rep, together(api, g), 409, "ACTIVE_CALL_EXISTS", g)
    api.sql("update calls set status = 'CANCELED' where call_id = %s", call)
    refuse(api, g.rep, together(api, g), 422, "INVALID_CALL_CONDITION", g)


# --- 일행과 경로

def test_only_the_representative_of_an_active_group(api):
    """대표가 아니면 어느 경우인지, 일행이 있는지, 경로가 맞는지 모두 같은 답이라 구별할 수 없다."""
    g, stranger = group(api, 2), customer(api)
    companion, answers = g.people[1], []

    def refused(who, **changes):
        body = together(api, g, **{"method_id": who.card, **changes})
        refuse(api, who, body, 403, "CALL_RESTRICTED", g)
        answers.append({k: v for k, v in send(api, who, body, key()).json().items() if k != "timestamp"})
    for changes in ({}, {"route_plan_id": "rtp_none"}, {"method_id": "pm_none"}, {"origin": VIA}, {"headcount": 1}, {"mode": "PARTY_ONLY", "gender_rule": None}):
        refused(companion, **changes)
        refused(stranger, **changes)
        refused(stranger, group_id="pty_none", **changes)
        refused(g.rep, group_id="pty_none", **changes)
    api.sql("update parties set party_status = 'CANCELED' where party_id = %s", g.id)
    refused(g.rep)
    assert all(answer == answers[0] for answer in answers)


def test_stranger_does_not_wait_for_the_group(api):
    """기다리게 하면 일행이 있다는 사실이 드러나고, 남의 일행을 잠글 수도 있다."""
    g, stranger = group(api, 2), customer(api)
    body = together(api, g, method_id=stranger.card)
    with ThreadPoolExecutor(1) as pool, connect(api) as other:
        other.execute("select 1 from parties where party_id = %s for update", (g.id,))
        pool.submit(post, api, stranger, body, 403, "CALL_RESTRICTED").result(timeout=5)


@pytest.mark.parametrize("change", [
    *(f"update route_plans set status = '{status}' where party_id = %s" for status in ("DRAFT", "CANCELED", "EXPIRED", "REVIEWING", "confirmed")),
    "update parties set route_version = 3 where party_id = %s", "update route_plans set route_version = 1 where party_id = %s",
    "update party_members set confirmed_route_version = 1 where role = 'MEMBER' and party_id = %s",
    "update party_members set confirmed_route_version = null where role = 'MEMBER' and party_id = %s",
    "update route_plans set taxi_type = 'LARGE' where party_id = %s", "update route_plans set detour_limit = 6 where party_id = %s",
    "update parties set origin = 'SRID=4326;POINT(127.0731 37.5164)' where party_id = %s",
    "update party_members set dropoff = 'SRID=4326;POINT(127.1144 37.4962)' where role = 'REPRESENTATIVE' and party_id = %s",
    "update party_members set dropoff = null where role = 'MEMBER' and party_id = %s"])
def test_route_that_changed(api, change):
    g = group(api, 2)
    api.sql(change, g.id)
    refuse(api, g.rep, together(api, g), 409, "ROUTE_VERSION_CONFLICT", g)


@pytest.mark.parametrize("make", [
    lambda a, b: [], lambda a, b: [{"participant_ids": []}], lambda a, b: [{"participant_ids": [a, b]}, {"participant_ids": []}],
    lambda a, b: [{"participant_ids": [a]}], lambda a, b: [{"participant_ids": [b]}], lambda a, b: [{"participant_ids": [a, a]}],
    lambda a, b: [{"participant_ids": [a, b, b]}], lambda a, b: [{"participant_ids": [a, b]}, {"participant_ids": [b]}],
    lambda a, b: [{"participant_ids": [a, b, "ptc_none"]}], lambda a, b: [{"participant_ids": [a, b]}, {}], lambda a, b: [{"participant_ids": None}],
    lambda a, b: [{"participant_ids": {a: 1, b: 1}}], lambda a, b: [a, b], lambda a, b: {"participant_ids": [a, b]}])
@pytest.mark.parametrize("mode", ["PARTY_ONLY", "EXTERNAL_POOL"])
def test_route_must_drop_everyone_exactly_once(api, make, mode):
    g = group(api, 2)
    api.sql("update route_plans set stops = %s where route_plan_id = %s", json.dumps(make(*(p.participant for p in g.people))), g.route)
    refuse(api, g.rep, together(api, g, mode), 409, "ROUTE_VERSION_CONFLICT", g)


def drop_together(api, g):
    api.sql("update route_plans set stops = %s where route_plan_id = %s", json.dumps([{"participant_ids": [p.participant for p in g.people]}]), g.route)


def test_people_dropped_together(api):
    g = group(api, 2)
    drop_together(api, g)
    api.sql("update party_members set dropoff = %s where party_id = %s", point(THERE), g.id)
    post(api, g.rep, together(api, g))


@pytest.mark.parametrize("place", [VIA, {**THERE, "lat": THERE["lat"] + 2e-6}, {**THERE, "lng": THERE["lng"] - 2e-6}])
@pytest.mark.parametrize("mode", ["PARTY_ONLY", "EXTERNAL_POOL"])
def test_people_dropped_together_must_go_to_the_same_place(api, payments, place, mode):
    g = group(api, 2)
    drop_together(api, g)
    api.sql("update party_members set dropoff = %s where participant_id = %s", point(place), g.people[1].participant)
    refuse(api, g.rep, together(api, g, mode), 409, "ROUTE_VERSION_CONFLICT", g)
    assert payments.asked == [] and kept(api, g) == (0, 0, 0)


def test_companions_dropped_together_must_go_to_the_same_place(api, payments):
    """대표와 따로 내리는 정차도 본다."""
    g = group(api, 3)
    api.sql("update party_members set dropoff = %s where participant_id = %s", point(HERE), g.people[2].participant)
    refuse(api, g.rep, together(api, g, "PARTY_ONLY"), 409, "ROUTE_VERSION_CONFLICT", g)
    assert payments.asked == [] and kept(api, g) == (0, 0, 0)


@pytest.mark.parametrize("mode", ["PARTY_ONLY", "EXTERNAL_POOL"])
def test_newer_route_blocks_the_confirmed_one(api, payments, mode):
    g = group(api)
    stops = [{"participant_ids": [g.rep.participant]}]
    plan(api, g.id, 1, stops, "REVIEWING")  # 지난 버전은 모르는 상태여도 막지 않는다
    newer = plan(api, g.id, 3, stops)
    for status in ("CONFIRMED", "REVIEWING"):
        api.sql("update route_plans set status = %s where route_plan_id = %s", status, newer)
        for route in (g.route, newer):
            refuse(api, g.rep, together(api, g, mode, route_plan_id=route), 409, "ROUTE_VERSION_CONFLICT", g)
    assert payments.asked == [] and kept(api, g) == (0, 0, 0)
    api.sql("update route_plans set status = 'DRAFT' where route_plan_id = %s", newer)
    post(api, g.rep, together(api, g, mode))


def test_two_routes_of_the_same_version(api):
    g = group(api)
    stops = [{"participant_ids": [g.rep.participant]}]
    for status, version in (("DRAFT", 2), ("CANCELED", 2), ("EXPIRED", 2), ("CONFIRMED", 1)):
        plan(api, g.id, version, stops, status)
    other = plan(api, g.id, 2, stops)
    for status in ("CONFIRMED", "REVIEWING"):  # 모르는 상태도 살아 있는 경로로 본다
        api.sql("update route_plans set status = %s where route_plan_id = %s", status, other)
        refuse(api, g.rep, together(api, g), 409, "ROUTE_VERSION_CONFLICT", g)
    api.sql("update route_plans set status = 'CANCELED' where route_plan_id = %s", other)
    post(api, g.rep, together(api, g))  # 쓰지 않는 경로와 지난 버전은 막지 않는다


@pytest.mark.parametrize("table, change", [
    ("route_plans", "update route_plans set status = 'CANCELED' where party_id = %s"),
    ("route_plans", "update route_plans set route_version = route_version + 1 where party_id = %s"),
    ("route_plans", "update route_plans set stops = '[]' where party_id = %s"),
    ("parties", "update parties set route_version = route_version + 1 where party_id = %s"),
    ("party_members", "update party_members set confirmed_route_version = null where party_id = %s")])
def test_route_changed_while_waiting(api, saved, table, change):
    g = group(api, 2)
    body, before = together(api, g), traces(api)
    after_waiting(api, g.rep, body, (f"select 1 from {table} where party_id = %s for update", (g.id,)), lambda other: other.execute(change, (g.id,)),
                  409, "ROUTE_VERSION_CONFLICT")
    assert traces(api) == before and saved.written == saved.sent == []


def test_route_of_another_group(api):
    g = group(api)
    for route in (group(api).route, "rtp_none"):
        refuse(api, g.rep, together(api, g, route_plan_id=route), 409, "ROUTE_VERSION_CONFLICT", g)


@pytest.mark.parametrize("change", [
    "update members set phone_verified = false where member_id = %s", "update members set identity_verified = false where member_id = %s",
    "update members set gender = 'MALE' where member_id = %s", "update party_members set pool_consent_at = null where member_id = %s"])
@pytest.mark.parametrize("who", [0, 1])
def test_everyone_must_be_eligible_for_the_pool(api, change, who):
    g = group(api, 2)
    api.sql(change, g.people[who].id)
    refuse(api, g.rep, together(api, g), 403, "POOL_NOT_ELIGIBLE", g)


def test_pool_needs_a_recorded_consent(api):
    me = customer(api)
    refuse(api, me, solo(api, me, mode="EXTERNAL_POOL", headcount=1, gender_rule="SAME_GENDER"), 403, "POOL_NOT_ELIGIBLE")


@pytest.mark.parametrize("who", [0, 1])
def test_everyone_in_the_group_needs_a_verified_phone(api, who):
    g = group(api, 2)
    api.sql("update members set phone_verified = false where member_id = %s", g.people[who].id)
    refuse(api, g.rep, together(api, g, "PARTY_ONLY"), 422, "INVALID_CALL_CONDITION", g)


# --- 결제

def test_card_must_be_mine_and_usable(api):
    me, other = customer(api), customer(api)
    for bad in (other.card, card(api, me, disabled_at=datetime.now(timezone.utc)), "pm_none"):
        refuse(api, me, solo(api, me, method_id=bad), 404, "PAYMENT_METHOD_NOT_FOUND")


@pytest.mark.parametrize("change", [
    "update payment_methods set disabled_at = now() where member_id = %s", "update party_members set method_id = null where member_id = %s"])
def test_companion_card_must_be_usable(api, payments, change):
    g = group(api, 2)
    api.sql(change, g.people[1].id)
    refuse(api, g.rep, together(api, g), 404, "PAYMENT_METHOD_NOT_FOUND", g)
    assert payments.asked == []


@pytest.mark.parametrize("who", [0, 1])
def test_card_disabled_while_waiting(api, saved, who):
    g = group(api, 2)
    body, card_id = together(api, g, **benefits(api, g.rep)), g.people[who].card
    before = traces(api, g)
    after_waiting(api, g.rep, body, ("select 1 from payment_methods where method_id = %s for update", (card_id,)),
                  lambda other: other.execute("update payment_methods set disabled_at = now() where method_id = %s", (card_id,)), 404, "PAYMENT_METHOD_NOT_FOUND")
    assert traces(api, g) == before and saved.written == saved.sent == []


@pytest.mark.parametrize("benefit", [{"point_amount": 100}, {"coupon_id": "cpn_1"}])
def test_benefit_is_refused_by_the_payment_side(api, benefit):
    me, g = customer(api), group(api, 2)
    refuse(api, me, solo(api, me, **benefit), 422, "BENEFIT_NOT_APPLICABLE")
    refuse(api, g.rep, together(api, g, "PARTY_ONLY", **benefit), 422, "BENEFIT_NOT_APPLICABLE", g)


# --- 되돌리기

@pytest.mark.parametrize("error, status, code", [
    (ApiError(422, "BENEFIT_NOT_APPLICABLE", "포인트가 부족합니다."), 422, "BENEFIT_NOT_APPLICABLE"), (RuntimeError("결제"), 500, "INTERNAL_SERVER_ERROR")])
def test_payment_failure_undoes_everything(api, payments, saved, error, status, code):
    me, g = customer(api), group(api, 2)
    payments.error = error
    refuse(api, me, solo(api, me), status, code)
    refuse(api, g.rep, together(api, g, **benefits(api, g.rep)), status, code, g)
    assert len(payments.asked) == 2 and saved.written == saved.sent == []
    assert payments.reserved == [0, 2] and kept(api, g) == (0, 0, 0)  # 포인트와 쿠폰을 실제로 예약했다가 되돌렸다


def test_failure_after_the_payment_undoes_everything(api, payments, saved):
    me, g, headers = customer(api), group(api, 2), key()
    add(api, "party_members", party_id=g.id, role="MEMBER", invite_status="PENDING", invite_seq=9, invite_channel="LINK",
        invite_expires_at=datetime.now(timezone.utc) + timedelta(days=1))
    saved.error = RuntimeError("저장")
    pool_body, pool_headers, before = together(api, g, **benefits(api, g.rep)), key(), traces(api, g)
    post(api, g.rep, pool_body, 500, "INTERNAL_SERVER_ERROR", pool_headers)
    assert traces(api, g) == before
    body = solo(api, me)
    post(api, me, body, 500, "INTERNAL_SERVER_ERROR", headers)
    assert len(payments.asked) == len(saved.written) == 2 and saved.sent == []
    assert payments.reserved == [2, 0] and kept(api, g) == (0, 0, 0)
    for call_id, version in saved.written:
        assert consume(api, call_id, version) is None
    saved.error = None
    solo_call = post(api, me, body, headers=headers)["call_id"]  # 실패한 키는 남지 않아 그대로 다시 보낼 수 있다
    pool_call = post(api, g.rep, pool_body, headers=pool_headers)["call_id"]
    assert kept(api, g) == (1, 1, 2) and saved.sent == [(solo_call, 1), (pool_call, 1)] and consume(api, pool_call, 1)


def test_server_works_before_the_payment_side_is_ready(api, monkeypatch):
    me, g = customer(api), group(api)
    for name in ("payments", "payments.calls"):
        monkeypatch.setitem(sys.modules, name, None)
    refuse(api, me, solo(api, me), 500, "INTERNAL_SERVER_ERROR")
    refuse(api, g.rep, together(api, g), 500, "INTERNAL_SERVER_ERROR", g)
    assert api("GET", "/customer/calls/current", me.token) is None


# --- 다시 보내기와 경합

def send(api, who, body, headers):
    return api.client.post("/api/v1/customer/calls", json=body, headers={"Authorization": f"Bearer {who.token}", **headers})


def test_same_key_gives_the_whole_first_answer(api, payments):
    me, other, headers = customer(api), customer(api), key()
    body = solo(api, me)
    first = send(api, me, body, headers)
    api.sql("update calls set status = 'COMPLETED', state_version = 9 where call_id = %s", first.json()["data"]["call_id"])
    time.sleep(1.1)  # 응답의 timestamp까지 처음 것이어야 한다
    again = send(api, me, body, headers)
    assert (first.status_code, again.status_code) == (201, 201) and first.json() == again.json()
    assert (first.json()["status_code"], first.json()["message"]) == (201, "호출 신청을 완료했습니다.") and len(payments.asked) == 1
    post(api, me, {**body, "headcount": 3}, 409, "IDEMPOTENCY_KEY_REUSED", headers)
    assert post(api, other, solo(api, other), headers=headers)["call_id"] != first.json()["data"]["call_id"]  # 남의 키와 섞이지 않는다


@pytest.mark.parametrize("is_same_key", [True, False])
def test_requests_at_the_same_time(api, payments, is_same_key):
    me, headers = customer(api), key()
    body = solo(api, me)
    with ThreadPoolExecutor(5) as pool:
        replies = list(pool.map(lambda _: send(api, me, body, headers if is_same_key else key()), range(5)))
    if is_same_key:
        assert [r.status_code for r in replies] == [201] * 5 and all(r.json() == replies[0].json() for r in replies)
    else:
        assert sorted(r.status_code for r in replies) == [201] + [409] * 4
        assert {r.json()["error"] for r in replies} == {None, "ACTIVE_CALL_EXISTS"}
    assert api.sql("select count(*) from calls join party_members using (party_id) where member_id = %s", me.id) == [(1,)] and len(payments.asked) == 1


def test_retry_keeps_one_reservation(api, saved, payments):
    g, headers = group(api, 2), key()
    body = together(api, g, **benefits(api, g.rep))
    first, again = (send(api, g.rep, body, headers) for _ in range(2))
    assert (first.status_code, again.status_code) == (201, 201) and first.json() == again.json()
    assert kept(api, g) == (1, 1, 2) and len(payments.asked) == 1
    assert saved.sent == [(first.json()["data"]["call_id"], 1)]


@pytest.mark.parametrize("is_same_key", [True, False])
def test_same_group_at_the_same_time(api, saved, payments, is_same_key):
    g, headers = group(api, 2), key()
    body = together(api, g, **benefits(api, g.rep))
    with ThreadPoolExecutor(3) as pool:
        replies = list(pool.map(lambda _: send(api, g.rep, body, headers if is_same_key else key()), range(3)))
    refused = sorted((r.status_code, r.json()["error"]) for r in replies if r.status_code != 201)
    assert refused == ([] if is_same_key else [(409, "ACTIVE_CALL_EXISTS")] * 2)
    assert kept(api, g) == (1, 1, 2) and len(payments.asked) == len(saved.sent) == 1


def test_groups_sharing_a_member_do_not_both_call(api):
    shared, a, b = customer(api), customer(api), customer(api)
    one, two = group(api, people=[a, shared]), group(api, people=[b, shared])
    bodies = [(a, together(api, one)), (b, together(api, two))]
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda x: send(api, *x, key()), bodies))
    assert [(r.status_code, r.json()["error"]) for r in replies] == [(409, "ACTIVE_CALL_EXISTS")] * 2
    api.sql("update parties set party_status = 'CANCELED' where party_id = %s", two.id)
    with ThreadPoolExecutor(2) as pool:
        group_call, own_call = pool.map(lambda x: send(api, *x, key()), [(a, together(api, one)), (shared, solo(api, shared))])
    assert (group_call.status_code, own_call.status_code) == (201, 409)


@pytest.mark.parametrize("change, status, error", [
    ("update sessions set revoked_at = now() where member_id = %s", 401, "UNAUTHORIZED"),
    ("update sessions set expires_at = now() - interval '1 second' where member_id = %s", 401, "UNAUTHORIZED"),
    ("update members set status = 'SUSPENDED' where member_id = %s", 403, "CALL_RESTRICTED"),
    ("insert into sanctions (member_id, source_type, action, status, reason) values (%s, 'AUTO', 'CALL_LIMIT', 'ACTIVE', '반복 취소')", 403, "CALL_RESTRICTED")])
def test_state_is_checked_again_after_waiting(api, change, status, error):
    me = customer(api)
    body, before = solo(api, me), traces(api)
    after_waiting(api, me, body, ("select 1 from members where member_id = %s for update", (me.id,)), lambda other: other.execute(change, (me.id,)), status, error)
    assert traces(api) == before


@pytest.mark.parametrize("table", ["members", "payment_methods", "fare_policies"])  # payment_methods는 결제 담당이 잠근다
def test_ready_time_is_checked_again_after_waiting(api, saved, table):
    me = customer(api)
    lock = policy_lock(current_policy(api)) if table == "fare_policies" else (f"select 1 from {table} where member_id = %s for update", (me.id,))
    at = api.sql("select date_trunc('second', clock_timestamp()) - interval '7 seconds'")[0][0]  # 처음 확인할 때는 10초 안이다
    body, before = solo(api, me, ready_at=z(at)), traces(api)
    after_waiting(api, me, body, lock,
                  lambda other: other.execute("select pg_sleep_until(%s)", (at + timedelta(seconds=10.5),)), 400, "INVALID_REQUEST")
    assert traces(api) == before and saved.written == saved.sent == []


@pytest.mark.parametrize("table", ["members", "payment_methods"])
def test_wait_limit_starts_after_waiting(api, table):
    me, released = customer(api), []
    call = after_waiting(api, me, solo(api, me), (f"select 1 from {table} where member_id = %s for update", (me.id,)),
                         lambda other: released.append(other.execute("select clock_timestamp()").fetchone()[0]))["call_id"]
    [(requested_at, limit)] = api.sql("select requested_at, wait_limit_at from calls where call_id = %s", call)
    assert requested_at >= released[0] and limit == requested_at + timedelta(minutes=15)


# --- 결제 준비를 기다리는 동안 바뀐 것

def open_zone(api):
    return add(api, "zones", event_venue_id=add(api, "event_venues", name="잠실종합운동장"), name="A구역", location=point(HERE), status="OPEN", sign_text="안내판")


def soon(api):
    return api.sql("select clock_timestamp() + interval '3 seconds'")[0][0]


# 아래는 신청하기 전의 상태를 만들고, 신청이 기다리는 동안 다른 연결이 실행할 것을 돌려준다
def login_expires(api, g, zone):
    at = soon(api)
    api.sql("update sessions set expires_at = %s where member_id = %s", at, g.rep.id)
    return "select pg_sleep_until(%s + interval '0.1 seconds')", (at,)


def sanction_starts(api, g, zone):
    at = soon(api)
    add(api, "sanctions", member_id=g.people[1].id, source_type="AUTO", action="CALL_LIMIT", status="ACTIVE", reason="반복 취소", starts_at=at)
    return "select pg_sleep_until(%s + interval '0.1 seconds')", (at,)


def fare_is_billed(api, g, zone):
    change = ("update order_shares s set settlement_status = %s from trip_passengers p join party_members m using (participant_id)"
              " where p.ride_id = s.ride_id and m.member_id = %s")
    owe(api, g.people[1])
    api.sql(change, "ESTIMATED", g.people[1].id)
    return change, ("BILLED", g.people[1].id)


def other_invitation_is_accepted(api, g, zone):
    invited = add(api, "party_members", party_id=group(api).id, member_id=g.people[1].id, role="MEMBER", invite_status="PENDING", invite_seq=9,
                  invite_channel="LINK", invite_expires_at=datetime.now(timezone.utc) + timedelta(days=1))
    return "update party_members set invite_status = 'ACCEPTED' where participant_id = %s", (invited,)


def other_call_is_active(api, g, zone):
    """동행자가 전에 부른 호출. 이 일행에 들어 있으면 따로 부를 수 없으므로 잠깐 끝내 두고 부른다."""
    api.sql("update parties set party_status = 'CANCELED' where party_id = %s", g.id)
    call = post(api, g.people[1], solo(api, g.people[1]))["call_id"]
    api.sql("update calls set status = 'CANCELED' where call_id = %s", call)
    api.sql("update parties set party_status = 'ACTIVE' where party_id = %s", g.id)
    return "update calls set status = 'REQUESTED' where call_id = %s", (call,)


def zone_closes(api, g, zone):
    return "update zones set status = 'CLOSED' where zone_id = %s", (zone,)


@pytest.mark.parametrize("make, status, error", [
    (login_expires, 401, "UNAUTHORIZED"), (sanction_starts, 403, "CALL_RESTRICTED"), (fare_is_billed, 409, "UNPAID_SHARE_EXISTS"),
    (other_invitation_is_accepted, 409, "ACTIVE_CALL_EXISTS"), (other_call_is_active, 409, "ACTIVE_CALL_EXISTS"),
    (zone_closes, 422, "INVALID_CALL_CONDITION")])
def test_everything_is_checked_again_after_the_payment(api, payments, make, status, error):
    g, zone = group(api, 2), open_zone(api)
    change = make(api, g, zone)
    body = together(api, g, preferred_zone_id=zone, **benefits(api, g.rep))
    before = traces(api, g)
    after_waiting(api, g.rep, body, ("select 1 from payment_methods where method_id = %s for update", (g.rep.card,)),
                  lambda other: other.execute(*change), status, error)
    assert payments.reserved[-1] == 2  # 혜택까지 예약한 뒤에 걸러 되돌렸다
    assert traces(api, g) == before and kept(api, g) == (0, 0, 0)


@pytest.mark.parametrize("after, status, error", [("OPEN", 201, None), ("CLOSED", 422, "INVALID_CALL_CONDITION")])
def test_zone_being_changed_is_waited_for(api, payments, after, status, error):
    me, zone = customer(api), open_zone(api)
    after_waiting(api, me, solo(api, me, preferred_zone_id=zone), ("select 1 from zones where zone_id = %s for update", (zone,)),
                  lambda other: other.execute("update zones set status = %s where zone_id = %s", (after, zone)), status, error)
    assert len(payments.asked) == 1  # 결제 준비가 끝난 뒤에 잠근다
    assert api.sql("select count(*) from call_conditions where zone_id = %s", zone) == [(int(status == 201),)]


@pytest.mark.parametrize("mode", ["PARTY_ONLY", "EXTERNAL_POOL"])
def test_only_the_group_being_called_is_excepted(api, mode):
    g = group(api, 2)
    other = group(api, people=[customer(api), g.people[1]])
    refuse(api, g.rep, together(api, g, mode), 409, "ACTIVE_CALL_EXISTS", g)
    api.sql("update parties set party_status = 'CANCELED' where party_id = %s", other.id)
    post(api, g.rep, together(api, g, mode))


@pytest.fixture
def last_time(api, payments, monkeypatch):
    """접수가 읽는 시각을 정한다. 결제 준비가 끝난 뒤에는 정확히 이 시각이고, 그 전에는 1초 이르다."""
    from calls import create
    at = api.sql("select date_trunc('minute', clock_timestamp()) + interval '2 minutes'")[0][0]

    async def clock(_):
        return at if payments.asked else at - timedelta(seconds=1)
    monkeypatch.setattr(create, "clock", clock)
    return at


@pytest.mark.parametrize("change, ready_before, status, error", [
    ("update sessions set expires_at = %s where member_id = %s", 1, 401, "UNAUTHORIZED"),
    ("insert into sanctions (starts_at, member_id, source_type, action, status, reason) values (%s, %s, 'AUTO', 'CALL_LIMIT', 'ACTIVE', '반복 취소')",
     1, 403, "CALL_RESTRICTED"),
    (None, 11, 400, "INVALID_REQUEST")])
def test_last_time_decides(api, payments, last_time, change, ready_before, status, error):
    """시작하는 순간의 제재는 막고, 만료되는 순간의 세션은 쓸 수 없다."""
    me = customer(api)
    if change:
        api.sql(change, last_time, me.id)
    refuse(api, me, solo(api, me, ready_at=z(last_time - timedelta(seconds=ready_before))), status, error)
    assert len(payments.asked) == 1


def test_call_is_requested_at_the_last_time(api, last_time):
    """끝나는 순간의 제재와 아직 시작하지 않은 제재는 막지 않는다."""
    me, second = customer(api), timedelta(seconds=1)
    for starts_at, ends_at in ((last_time - timedelta(days=1), last_time - second), (last_time + second, None)):
        add(api, "sanctions", member_id=me.id, source_type="AUTO", action="CALL_LIMIT", status="ACTIVE", reason="반복 취소", starts_at=starts_at, ends_at=ends_at)
    api.sql("update sessions set expires_at = %s where member_id = %s", last_time + second, me.id)
    call = post(api, me, solo(api, me, ready_at=z(last_time - second)))["call_id"]
    assert api.sql("select requested_at, wait_limit_at from calls where call_id = %s", call) == [(last_time, last_time + timedelta(minutes=15))]


# --- 요금 정책을 기다리는 동안 바뀐 것

@pytest.fixture
def policy(api):
    """지금 쓰는 것보다 앞 순위인 요금 정책을 만든다. 끝나면 요금을 비워 다른 시험이 고르지 않게 한다."""
    rule, names = api.sql("select fare_rule from fare_policies where policy_id = %s", current_policy(api))[0][0], []

    def make(**columns):
        names.append(uuid.uuid4().hex)
        return add(api, "fare_policies", **{"policy_name": names[-1], "version": 1, "region": "서울", "valid_from": api.sql("select clock_timestamp()")[0][0],
                                            "eligibility": "{}", "fare_rule": json.dumps(rule), **columns})
    yield make
    api.sql("update fare_policies set fare_rule = '{}' where policy_name = any(%s)", names)


@pytest.mark.parametrize("make, status, error", [
    (login_expires, 401, "UNAUTHORIZED"), (sanction_starts, 403, "CALL_RESTRICTED"), (fare_is_billed, 409, "UNPAID_SHARE_EXISTS")])
def test_everything_is_checked_again_after_the_policy(api, saved, payments, make, status, error):
    g, zone = group(api, 2), open_zone(api)
    change = make(api, g, zone)
    body = together(api, g, preferred_zone_id=zone, **benefits(api, g.rep))
    before = traces(api, g)
    after_waiting(api, g.rep, body, policy_lock(current_policy(api)), lambda other: other.execute(*change), status, error)
    assert payments.reserved == [2] and saved.written == saved.sent == []
    assert traces(api, g) == before and kept(api, g) == (0, 0, 0)


def test_call_after_the_policy_is_released(api, saved, payments):
    g, headers, released = group(api, 2), key(), []
    body, locked = together(api, g, **benefits(api, g.rep)), current_policy(api)
    call = after_waiting(api, g.rep, body, policy_lock(locked),
                         lambda other: released.append(other.execute("select clock_timestamp()").fetchone()[0]), headers=headers)
    [(used, requested_at, limit)] = api.sql("select policy_id, requested_at, wait_limit_at from calls where call_id = %s", call["call_id"])
    assert used == locked and requested_at >= released[0] and limit == requested_at + timedelta(minutes=15)
    assert post(api, g.rep, body, headers=headers) == call
    assert kept(api, g) == (1, 1, 2) and len(payments.asked) == 1 and saved.sent == [(call["call_id"], 1)]


# 아래는 신청이 고를 정책을 만들고, 그 정책을 잠근 연결이 실행할 것을 함께 돌려준다
def next_policy_starts(api, policy):
    locked, at = policy(), soon(api)
    policy(valid_from=at)
    return locked, ("select pg_sleep_until(%s + interval '0.1 seconds')", (at,))


def policy_expires(api, policy):
    at = soon(api)
    return policy(valid_to=at), ("select pg_sleep_until(%s + interval '0.1 seconds')", (at,))


def policy_is_deleted(api, policy):
    locked = policy()
    return locked, ("delete from fare_policies where policy_id = %s", (locked,))


def policy_loses_its_fares(api, policy):
    locked = policy()
    return locked, ("update fare_policies set fare_rule = '{}' where policy_id = %s", (locked,))


@pytest.mark.parametrize("make", [next_policy_starts, policy_expires, policy_is_deleted, policy_loses_its_fares])
def test_policy_is_checked_again_after_waiting(api, saved, payments, policy, make):
    """쓸 수 있는 다른 정책이 있어도 기다리던 신청은 그 정책으로 넘어가지 않는다. 같은 키로 다시 보내면 그때의 정책을 쓴다."""
    g, headers = group(api, 2), key()
    locked, change = make(api, policy)
    body = together(api, g, **benefits(api, g.rep))
    before = traces(api, g)
    after_waiting(api, g.rep, body, policy_lock(locked), lambda other: other.execute(*change), 500, "INTERNAL_SERVER_ERROR", headers)
    assert payments.reserved == [2] and saved.written == saved.sent == []
    assert traces(api, g) == before and kept(api, g) == (0, 0, 0)
    call = post(api, g.rep, body, headers=headers)["call_id"]
    assert policy_of(api, call) == current_policy(api) != locked
    assert kept(api, g) == (1, 1, 2) and saved.sent == [(call, 1)]


def test_policy_registered_again_while_waiting(api, saved, payments, policy):
    """지우고 같은 ID로 다시 등록하면 기다리던 신청은 아무것도 잠그지 못한다. ID가 같아도 받지 않고, 같은 키로 다시 보내면 다시 등록한 정책을 쓴다."""
    g, headers, locked = group(api, 2), key(), policy()
    body = together(api, g, **benefits(api, g.rep))
    before = traces(api, g)

    def register_again(other):
        old, = other.execute("delete from fare_policies where policy_id = %s returning to_jsonb(fare_policies)::text", (locked,)).fetchone()
        new = other.execute("insert into fare_policies select * from jsonb_populate_record(null::fare_policies, %s::jsonb) returning policy_id", (old,)).fetchone()
        assert new == (locked,)
    after_waiting(api, g.rep, body, policy_lock(locked), register_again, 500, "INTERNAL_SERVER_ERROR", headers)
    assert current_policy(api) == locked  # ID만 비교하면 그대로인 것처럼 보인다
    assert payments.reserved == [2] and saved.written == saved.sent == []
    assert traces(api, g) == before and kept(api, g) == (0, 0, 0)
    call = post(api, g.rep, body, headers=headers)["call_id"]
    assert policy_of(api, call) == current_policy(api) == locked
    assert kept(api, g) == (1, 1, 2) and saved.sent == [(call, 1)]


@pytest.mark.parametrize("is_late", [False, True])
def test_tied_policies_are_refused(api, saved, payments, policy, is_late):
    """맨 앞 순위가 둘이면 받지 않는다. 더 앞선 정책이 생기면 그 뒤의 동률은 막지 않는다."""
    g, headers, at = group(api, 2), key(), api.sql("select clock_timestamp()")[0][0]
    first = policy(valid_from=at)
    body = together(api, g, **benefits(api, g.rep))
    before = traces(api, g)
    if is_late:
        after_waiting(api, g.rep, body, policy_lock(first), lambda _: policy(valid_from=at), 500, "INTERNAL_SERVER_ERROR", headers)
    else:
        policy(valid_from=at)
        post(api, g.rep, body, 500, "INTERNAL_SERVER_ERROR", headers)
    assert payments.reserved == [2] and saved.written == saved.sent == []
    assert traces(api, g) == before and kept(api, g) == (0, 0, 0)
    newer = policy(valid_from=at, version=2)
    assert policy_of(api, post(api, g.rep, body, headers=headers)["call_id"]) == newer and kept(api, g) == (1, 1, 2)


def test_other_policies_are_not_waited_for(api, policy):
    me, older = customer(api), current_policy(api)
    policy()
    with ThreadPoolExecutor(1) as pool, connect(api) as other:
        other.execute(*policy_lock(older))
        pool.submit(post, api, me, solo(api, me)).result(timeout=5)


def test_call_before_the_first_policy(api, saved, payments, monkeypatch):
    """접수 시각을 첫 정책이 시작하기 직전과 시작하는 순간으로 옮긴다. 시작하는 순간부터 쓸 수 있다."""
    from calls import create
    [(first, starts_at)] = api.sql("select policy_id, valid_from from fare_policies where region = '서울' and fare_rule <> '{}'"
                                   " order by valid_from, version desc limit 1")
    now = [starts_at - timedelta(microseconds=1)]

    async def clock(_):
        return now[0]
    monkeypatch.setattr(create, "clock", clock)
    g, headers = group(api, 2), key()
    body = together(api, g, ready_at=z(starts_at - timedelta(seconds=2)), **benefits(api, g.rep))
    before = traces(api, g)
    post(api, g.rep, body, 500, "INTERNAL_SERVER_ERROR", headers)
    assert payments.reserved == [2] and saved.written == saved.sent == []
    assert traces(api, g) == before and kept(api, g) == (0, 0, 0)
    now[0] = starts_at
    assert policy_of(api, post(api, g.rep, body, headers=headers)["call_id"]) == first and kept(api, g) == (1, 1, 2)


def test_policy_is_not_used_when_it_ends(api, last_time, policy):
    me, older = customer(api), current_policy(api)
    policy(valid_to=last_time)
    call = post(api, me, solo(api, me, ready_at=z(last_time - timedelta(seconds=1))))["call_id"]
    assert policy_of(api, call) == older


# --- 저장한 응답을 다시 줄 때

@pytest.mark.parametrize("change", [
    "update sessions set revoked_at = now() where member_id = %s", "update sessions set expires_at = now() - interval '1 second' where member_id = %s",
    "with me as (select %s::text as id) update sessions set member_id = (select member_id from members, me where member_id <> id limit 1) from me where member_id = id",
    "update members set status = 'SUSPENDED' where member_id = %s"])
def test_saved_answer_needs_a_valid_login(api, payments, change):
    """처음 인증을 지난 뒤, 저장한 응답을 받기 전에 로그인이 무효가 된 경우다."""
    me, headers = customer(api), key()
    body = solo(api, me)
    post(api, me, body, headers=headers)
    before = traces(api)
    after_waiting(api, me, body, ("select 1 from members where member_id = %s for update", (me.id,)), lambda other: other.execute(change, (me.id,)),
                  401, "UNAUTHORIZED", headers)
    assert traces(api) == before and len(payments.asked) == 1


def test_saved_answer_is_not_judged_again(api, payments, monkeypatch):
    from calls import create
    me, headers = customer(api), key()
    body = solo(api, me)
    first = send(api, me, body, headers)
    monkeypatch.setattr(create, "READY_MINUTES", ())  # 어떤 준비 시각도 받지 않는다
    owe(api, me)
    add(api, "sanctions", member_id=me.id, source_type="AUTO", action="CALL_LIMIT", status="ACTIVE", reason="반복 취소")
    again = send(api, me, body, headers)
    assert (first.status_code, again.status_code) == (201, 201) and first.json() == again.json() and len(payments.asked) == 1
    refuse(api, me, body, 400, "INVALID_REQUEST")


# --- 배차가 읽는 호출

def test_dispatch_reads_two_single_teams(api, saved, payments):
    from dispatch import rules, search
    teams = [group(api), group(api)]
    calls = [post(api, g.rep, together(api, g)) for g in teams]
    assert saved.outside == [0, 0] and [version for _, version in saved.sent] == [1, 1]
    assert [i for i, _ in saved.sent] == [c["call_id"] for c in calls]
    seen = {i: consume(api, i, version) for i, version in saved.sent}
    for g, data in zip(teams, calls):
        call = seen[data["call_id"]]
        limits = call["limits"]
        assert (call["mode"], call["status"], call["version"], call["state_version"], call["party_id"]) == ("EXTERNAL_POOL", "REQUESTED", 1, 1, g.id)
        assert (call["rep_id"], [p["member_id"] for p in call["people"]], limits["headcount"]) == (g.rep.participant, [g.rep.id], 1)
        assert (limits["taxi_type"], limits["gender_rule"], limits["max_size"], limits["walk_limit"], limits["wait_limit"], limits["detour_limit"]) == (
            "MEDIUM", "SAME_GENDER", 3, 8, 15, 10)
        assert call["wait_limit_at"] == call["requested_at"] + timedelta(minutes=15) and limits["ready_at"] < call["wait_limit_at"]
        assert z(call["wait_limit_at"]) == data["wait_limit_at"]
    assert rules.check_group(seen, 2) is None
    assert set(seen) <= set(as_dispatch(api, search.waiting_calls))
    assert [(a["coupon_id"], a["point_amount"]) for a in payments.asked] == [(None, 0)] * 2


def test_consumer_refuses_what_is_no_longer_searched(api, saved):
    g = group(api)
    post(api, g.rep, together(api, g))
    [(call_id, version)] = saved.sent
    api.sql("update calls set state_version = state_version + 5 where call_id = %s", call_id)
    assert consume(api, call_id, version)  # 화면 순서 번호만 달라진 호출은 그대로 찾는다
    for bad in ((None, version), (call_id, None), ("call_none", version), (call_id, version + 1)):
        assert consume(api, *bad) is None
    api.sql("update calls set version = version + 1 where call_id = %s", call_id)
    assert consume(api, call_id, version) is None and consume(api, call_id, version + 1)
    api.sql("update calls set status = 'CANCELED' where call_id = %s", call_id)
    assert consume(api, call_id, version + 1) is None


@pytest.mark.parametrize("change", [
    *(f"update calls set status = '{status}' where call_id = %s" for status in ("CANCELED", "UNMATCHED", "CONFIRMED")),
    "update calls set wait_limit_at = clock_timestamp() where call_id = %s", "update calls set wait_limit_at = null where call_id = %s",
    "update call_conditions set ready_at = clock_timestamp() + interval '5 minutes' where call_id = %s",
    "delete from call_conditions where call_id = %s", *(f"update call_conditions set {name} = null where call_id = %s" for name in SEARCH_LIMITS),
    "update call_conditions set headcount = 3 where call_id = %s",
    f"update party_members set invite_status = 'CANCELED' where role = 'MEMBER' and party_id = {PARTY_OF}",
    # 사람 수는 맞지만 대표가 없다
    f"with gone as (update party_members set invite_status = 'CANCELED' where role = 'REPRESENTATIVE' and party_id = {PARTY_OF} returning party_id)"
    " update call_conditions set headcount = 1 where call_id = (select call_id from calls join gone using (party_id))",
    f"update party_members set pool_consent_at = null where role = 'MEMBER' and party_id = {PARTY_OF}",
    f"update party_members set dropoff = null where role = 'MEMBER' and party_id = {PARTY_OF}",
    f"update members set status = 'SUSPENDED' where member_id in (select member_id from party_members where role = 'MEMBER' and party_id = {PARTY_OF})",
    f"update members set phone_verified = false where member_id in (select member_id from party_members where role = 'MEMBER' and party_id = {PARTY_OF})"])
def test_consumer_refuses_an_unusable_call(api, saved, change):
    g = group(api, 2)
    post(api, g.rep, together(api, g))
    [(call_id, version)] = saved.sent
    assert consume(api, call_id, version)
    api.sql(change, call_id)
    assert consume(api, call_id, version) is None


@pytest.mark.parametrize("change", [
    "update calls set version = version + 1 where call_id = %s", "update calls set dispatch_generation = dispatch_generation + 1 where call_id = %s",
    "update calls set status = 'CANCELED' where call_id = %s", f"update parties set route_version = route_version + 1 where party_id = {PARTY_OF}"])
@pytest.mark.parametrize("ahead", [0, 1])
def test_consumer_refuses_a_change_between_its_reads(api, saved, change, ahead):
    g = group(api)
    post(api, g.rep, together(api, g))
    [(call_id, version)] = saved.sent
    assert consume(api, call_id, version + ahead, between=lambda: api.sql(change, call_id)) is None
