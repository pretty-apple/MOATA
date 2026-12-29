"""운영자의 고객 검색과 이력. 문의는 접수 API를 부르지 않고 SQL로 넣는다."""
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import count

import psycopg
import pytest
from test_boarding import add, assign, make_call, make_shift, person
from test_drivers import operator  # noqa: F401

numbers = count(910000)
MINUTE = timedelta(minutes=1)
HISTORY = {"calls": "TRIP_READ", "trips": "TRIP_READ", "orders": "PAYMENT_READ", "cases": "CASE_READ"}
PATHS = ("", "/cus_none", *(f"/cus_none/{name}" for name in HISTORY))
# 형식은 맞고 뜻만 틀린 조건. 없는 고객이어도 고객을 찾기 전에 400이다
BAD_FILTERS = [("", "INVALID_PHONE_LAST4", {"phone_last4": "123"}),
               ("", "INVALID_REQUEST", {"joined_from": "2026-12-25", "joined_to": "2026-12-24"}),
               *((f"/cus_none/{name}", "INVALID_REQUEST", {"from": "2026-12-24T00:00:00Z", "to": "2026-12-24T00:00:00Z"}) for name in HISTORY)]
REVOKE = "update admin_sessions set revoked_at = now(), status = 'UNAUTHENTICATED' where operator_id = %s"
EXPIRE = "update admin_sessions set expires_at = now() where operator_id = %s"
# 팀 명세의 응답 예시와 같은 키. 더 있어도 안 된다
CUSTOMER = {"customer_id", "customer_no", "display_name", "phone", "status", "joined_at"}
DETAIL = CUSTOMER | {"phone_verified", "identity_verified", "last_trip_id", "unpaid_amount_krw", "active_sanction_id"}
CALL = {"call_id", "call_no", "representative_customer_id", "headcount", "mode", "status", "zone_name", "driver_id", "trip_id", "is_reassigned",
        "requested_at"}
TRIP = {"trip_id", "trip_no", "status", "driver_id", "plate_number", "party_count", "passenger_count", "assigned_at", "started_at", "ended_at"}
ORDER = {"order_id", "trip_id", "representative_customer_id", "final_fare_krw", "discount_krw", "approved_krw", "refunded_krw", "net_paid_krw",
         "unpaid_krw", "status", "created_at", "my_share_id", "my_share_amount_krw"}
CASE = {"case_id", "case_no", "kind", "category", "summary", "reporter_type", "reporter_id", "assignee_id", "priority", "status", "version",
        "created_at", "relation"}


@pytest.fixture(autouse=True)
def own_data(api, monkeypatch):
    """번호를 다른 시험과 나누고, 근무를 만들며 생긴 심사 대기 신청을 치운다."""
    monkeypatch.setattr("test_boarding.numbers", numbers)
    before = {i for i, in api.sql("select application_id from applications")}
    yield
    made = [i for i, in api.sql("select application_id from applications where status = 'SUBMITTED'") if i not in before]
    api.sql("update applications set status = 'APPROVED', reviewed_at = now() where application_id = any(%s)", made)


@pytest.fixture
def desk(api, operator):  # noqa: F811
    return operator("CUSTOMER_SUPPORT")


@pytest.fixture
def get(api, desk):
    return lambda path="", status=200, error=None, /, **params: ask(api, desk, path, status, error, **params)


def ask(api, who, path="", status=200, error=None, /, **params):  # 조회 조건에도 status가 있어 앞의 인자는 순서로만 받는다
    return api("GET", f"/admin/customers{path}", who and who["access_token"], status, error, params=params)


def ids(page, name="customer_id"):
    return [item[name] for item in page["items"]]


def z(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def audits(api, who):
    """로그인을 뺀 이 운영자의 감사."""
    return api.sql("select action, action_group, target_type, target_key, result from audit_logs where operator_id = %s"
                   " and action <> 'LOGIN' order by created_at, audit_id", who["operator_id"])


def denied(permission, path):
    return (permission, "DENIED", "API", f"/api/v1/admin/customers{path}", "FAILED")


def member(api, name=None, **columns):
    name = name or f"고객{uuid.uuid4().hex[:10]}"
    who = person(api, "customer")
    for column, value in {"name": name, **columns}.items():
        api.sql(f"update members set {column} = %s where member_id = %s", value, who.id)
    who.name = name
    who.no, who.phone = api.sql("select member_no, phone from members where member_id = %s", who.id)[0]
    return who


def move_in(api, call, i, who):
    """이 호출의 i번째 사람을 who로 바꾼다."""
    api.sql("update party_members set member_id = %s where participant_id = %s", who.id, call.people[i].participant)


def boarded(api, participant, status="ALIGHTED", at=None):
    api.sql("update trip_passengers set status = %s, boarded_at = %s, alighted_at = %s where participant_id = %s",
            status, at, at and at + 20 * MINUTE if status == "ALIGHTED" else None, participant)


def ordered(api, call, trip, amounts, at=None):
    """amounts는 사람마다의 분담금이다. None이면 타지 않아 분담금이 없다."""
    policy, = api.sql("select policy_id from calls where call_id = %s", call.id)[0]
    total = sum(a or 0 for a in amounts)
    order = add(api, "orders", trip_party_id=trip.party, policy_id=policy, base_fare=total, final_fare=total, created_at=at or datetime.now(timezone.utc))
    shares = [amount and add(api, "order_shares", order_id=order, ride_id=p.ride, amount=amount, effective_amount=amount, basis="{}", settlement_status="BILLED")
              for p, amount in zip(call.people, amounts)]
    return order, shares


def case(api, reporter, day=24, **columns):
    return add(api, "cases", **{"member_id": reporter.id, "kind": "REPORT", "category": "NO_SHOW", "original": "불편했어요.",
                                "created_at": f"2026-12-{day}T00:00:00Z", **columns})


# --- 권한

def test_reviewer_does_not_get_customers():
    from core.permissions import PERMISSIONS
    assert {role for role, codes in PERMISSIONS.items() if "CUSTOMER_READ" in codes} == {"CUSTOMER_SUPPORT", "ADMIN"}


@pytest.mark.parametrize("path", PATHS)
def test_permission_comes_before_everything(api, operator, path):  # noqa: F811
    """없는 고객과 잘못된 조건이어도 401과 403이 먼저이고, 거부 감사는 한 줄이다."""
    ask(api, None, path, 401, "UNAUTHORIZED", size=0)
    reviewer = operator("DRIVER_REVIEWER")
    ask(api, reviewer, path, 403, "PERMISSION_DENIED", size=0)
    assert audits(api, reviewer) == [denied("CUSTOMER_READ", path)]


def test_support_and_admin_can_read(api, operator):  # noqa: F811
    me = member(api)
    for role in ("CUSTOMER_SUPPORT", "ADMIN"):
        who = operator(role)
        for path in ("", f"/{me.id}", *(f"/{me.id}/{name}" for name in HISTORY)):
            ask(api, who, path)


@pytest.mark.parametrize("name", HISTORY)
def test_history_needs_its_own_permission(api, operator, monkeypatch, name):  # noqa: F811
    from core.permissions import PERMISSIONS
    monkeypatch.setitem(PERMISSIONS, "ONLY_CUSTOMER", ["CUSTOMER_READ"])
    me, who = member(api), operator("ONLY_CUSTOMER")
    ask(api, who, f"/{me.id}/{name}", 403, "PERMISSION_DENIED")
    assert audits(api, who) == [denied(HISTORY[name], f"/{me.id}/{name}")]
    ask(api, who, f"/{me.id}")


# --- 검색

def test_search(api, get):
    me, other = member(api, f"한 {uuid.uuid4().hex[:10]}"), member(api)
    [item] = get(keyword=me.name)["items"]
    joined, = api.sql("select joined_at from members where member_id = %s", me.id)[0]
    assert set(item) == CUSTOMER
    assert item == {"customer_id": me.id, "customer_no": f"U-{me.no:04d}", "display_name": me.name, "phone": f"010-****-{me.phone[-4:]}",
                    "status": "ACTIVE", "joined_at": z(joined)}
    for keyword in (me.name.replace(" ", ""), item["customer_no"], f"u-{me.no}", f"U{me.no}", f" U-{me.no:06d} "):
        assert ids(get(keyword=keyword)) == [me.id], keyword
    assert me.id in ids(get(keyword=str(me.no), size=100))
    assert other.id in ids(get(keyword=other.name, phone_last4=other.phone[-4:]))
    for keyword in ("%", "U-0", f"M-{me.no:04d}", "9" * 40, me.id, me.phone):
        assert ids(get(keyword=keyword)) == [], keyword


def test_search_by_last_digits_and_status(api, get):
    name = f"끝자리{uuid.uuid4().hex[:8]}"
    a, b, nobody = member(api, name), member(api, name), member(api, name, phone=None)
    assert ids(get(keyword=name, phone_last4=a.phone[-4:])) == [a.id]
    assert {i["customer_id"]: i["phone"] for i in get(keyword=name)["items"]}[nobody.id] is None
    api.sql("update members set status = 'SUSPENDED' where member_id = %s", b.id)
    assert ids(get(keyword=name, status="SUSPENDED")) == [b.id]
    assert a.phone not in str(get(keyword=name))


def test_joined_dates_are_korean_and_include_the_last_day(api, get):
    name = f"가입{uuid.uuid4().hex[:8]}"
    before, first, last, after = (member(api, name, joined_at=at).id for at in (
        "2026-12-23T14:59:59Z", "2026-12-23T15:00:00Z", "2026-12-24T14:59:59Z", "2026-12-24T15:00:00Z"))
    assert ids(get(keyword=name, joined_from="2026-12-24", joined_to="2026-12-24")) == [last, first]
    assert ids(get(keyword=name, joined_from="2026-12-25")) == [after]
    assert ids(get(keyword=name, joined_to="2026-12-23")) == [before]
    assert get(keyword=name, joined_to="9999-12-31")["total_count"] == 4


def test_pages(api, get):
    name = f"쪽{uuid.uuid4().hex[:8]}"
    made = sorted(member(api, name, joined_at="2026-12-24T00:00:00Z").id for _ in range(3))
    pages = [get(keyword=name, size=2, page=n) for n in (1, 2, 3)]
    assert [ids(p) for p in pages] == [made[:2], made[2:], []] and [p["total_count"] for p in pages] == [3, 3, 3]
    assert (get()["page"], get()["size"]) == (1, 20)


@pytest.mark.parametrize("query", [
    {"status": "PENDING"}, {"account_status": "ACTIVE"}, {"joined_from": "어제"}, {"joined_to": "2026-02-30"},
    {"joined_from": "2026-12-25", "joined_to": "2026-12-24"}, {"size": 101}, {"size": 0}, {"page": 0}, {"keyword": "가" * 51}])
def test_bad_search(get, query):
    get("", 400, "INVALID_REQUEST", **query)


@pytest.mark.parametrize("digits", ["", "123", "12345", "12a4", "１２３４", "1234\n"])
def test_phone_needs_four_ascii_digits(get, digits):
    get("", 400, "INVALID_PHONE_LAST4", phone_last4=digits)


@pytest.mark.parametrize("name, query", [*((name, query) for name in HISTORY for query in (
    {"from": "2026-12-24"}, {"to": "2026-12-24T00:00:00"}, {"from": "2026-12-24T00:00:00Z", "to": "2026-12-24T00:00:00Z"}, {"size": 101})),
    ("cases", {"relation": "TRIP"})])
def test_bad_history_query(api, get, desk, name, query):
    get(f"/{member(api).id}/{name}", 400, "INVALID_REQUEST", **query)
    assert audits(api, desk) == []


def test_unknown_customer_is_not_audited(api, get, desk):
    driver = person(api, "driver").id
    for customer in ("cus_none", driver):
        for path in ("", *(f"/{name}" for name in HISTORY)):
            get(f"/{customer}{path}", 404, "CUSTOMER_NOT_FOUND")
    get("/a%00", 400, "INVALID_REQUEST")
    assert audits(api, desk) == []


# --- 상세

def test_detail_without_any_ride(api, get):
    me = member(api, phone_verified=True)
    seen = get(f"/{me.id}")
    assert (seen["customer_id"], seen["phone"]) == (me.id, f"010-****-{me.phone[-4:]}") and me.phone not in str(seen)
    assert set(seen) == DETAIL
    assert {k: seen[k] for k in DETAIL - CUSTOMER} == {
        "phone_verified": True, "identity_verified": False, "last_trip_id": None, "unpaid_amount_krw": 0, "active_sanction_id": None}


def test_detail_shows_the_last_real_ride_and_debt(api, get):
    call = make_call(api)
    me, friend = call.people
    trip = assign(api, call, make_shift(api))
    assert get(f"/{me.id}")["last_trip_id"] is None  # 배정만 됐다
    boarded(api, me.participant, at=datetime(2026, 12, 24, 13, tzinfo=timezone.utc))
    boarded(api, friend.participant, "NO_SHOW")
    _, [mine, _] = ordered(api, call, trip, [3100, 5900])
    seen = get(f"/{me.id}")
    assert (seen["last_trip_id"], seen["unpaid_amount_krw"]) == (trip.id, 3100)
    assert get(f"/{friend.id}")["last_trip_id"] is None
    api.sql("update order_shares set status = 'PAID', paid_at = now() where share_id = %s", mine)
    assert get(f"/{me.id}")["unpaid_amount_krw"] == 0


def test_only_the_current_sanction(api, get):
    me, now = member(api), datetime.now(timezone.utc)

    def limit(**columns):
        return add(api, "sanctions", **{"member_id": me.id, "source_type": "AUTO", "action": "CALL_LIMIT", "status": "ACTIVE", "reason": "반복 취소", **columns})
    limit(starts_at=now - timedelta(days=2), ends_at=now - timedelta(days=1))
    limit(starts_at=now + timedelta(days=1))
    assert get(f"/{me.id}")["active_sanction_id"] is None
    current = limit(action="SUSPENSION", starts_at=now - timedelta(days=1), ends_at=now + timedelta(days=1))
    assert get(f"/{me.id}")["active_sanction_id"] == current
    api.sql("update sanctions set status = 'REVOKED', revoked_at = now() where sanction_id = %s", current)
    assert get(f"/{me.id}")["active_sanction_id"] is None


# --- 호출과 운행

def test_calls_include_the_ones_without_a_ride(api, get):
    me, at = member(api), datetime(2026, 12, 24, 13, tzinfo=timezone.utc)
    unmatched, canceled, pending, unrelated = (make_call(api) for _ in range(4))
    for i, (call, status) in enumerate(((unmatched, "UNMATCHED"), (canceled, "CANCELED"), (pending, "CANCELED"))):
        move_in(api, call, 1, me)
        api.sql("update calls set status = %s, requested_at = %s where call_id = %s", status, at + i * MINUTE, call.id)
    api.sql("update party_members set invite_status = 'PENDING' where participant_id = %s", pending.people[1].participant)
    found = get(f"/{me.id}/calls")
    assert ids(found, "call_id") == [canceled.id, unmatched.id] and found["total_count"] == 2 and unrelated.id not in str(found)
    item = found["items"][1]
    no, = api.sql("select call_no from calls where call_id = %s", unmatched.id)[0]
    assert set(item) == CALL
    assert item == {"call_id": unmatched.id, "call_no": f"C-{no:04d}", "representative_customer_id": unmatched.people[0].id, "headcount": 2,
                    "mode": "PARTY_ONLY", "status": "UNMATCHED", "zone_name": None, "driver_id": None, "trip_id": None, "is_reassigned": False,
                    "requested_at": z(at)}
    # 시작은 넣고 끝은 뺀다. 다른 시간대로 보내도 같은 순간이다
    assert ids(get(f"/{me.id}/calls", **{"from": z(at), "to": z(at + MINUTE)}), "call_id") == [unmatched.id]
    assert ids(get(f"/{me.id}/calls", **{"from": "2026-12-24T22:01:00+09:00"}), "call_id") == [canceled.id]


def test_reassigned_call_is_one_row_with_the_latest_trip(api, get):
    call, first, second = make_call(api), make_shift(api), make_shift(api)

    def seen():
        found = get(f"/{call.people[0].id}/calls")
        assert found["total_count"] == len(found["items"]) == 1
        return tuple(found["items"][0][name] for name in ("trip_id", "driver_id", "zone_name", "is_reassigned"))
    old = assign(api, call, first)
    assert seen() == (old.id, first.id, "B구역 · 동문", False)
    api.sql("update trips set status = 'CANCELED' where trip_id = %s", old.id)
    api.sql("update trip_parties set left_at = now() where trip_id = %s", old.id)
    assert seen() == (old.id, first.id, "B구역 · 동문", False)
    new = assign(api, call, second)
    assert seen() == (new.id, second.id, "B구역 · 동문", True)
    api.sql("update trip_parties set left_at = now() where trip_id = %s", new.id)  # 떠난 뒤에도 재배차 이력은 그대로다
    assert seen()[3] is True


def test_trips_are_only_real_rides(api, get):
    call, driver = make_call(api, 4), make_shift(api)
    trip = assign(api, call, driver)
    at = datetime(2026, 12, 24, 13, tzinfo=timezone.utc)
    for p, status in zip(call.people, ("ALIGHTED", "BOARDED", "WAITING", "NO_SHOW")):
        boarded(api, p.participant, status, at if status in ("ALIGHTED", "BOARDED") else None)
    off, on, waiting, absent = (p.id for p in call.people)
    for who in (off, on):
        found = get(f"/{who}/trips")
        assert (ids(found, "trip_id"), found["total_count"], set(found["items"][0])) == ([trip.id], 1, TRIP)
        assert [found["items"][0][name] for name in ("driver_id", "plate_number", "party_count")] == [driver.id, driver.plate, 1]
    for who in (waiting, absent, member(api).id):
        assert get(f"/{who}/trips") == {"items": [], "page": 1, "size": 20, "total_count": 0}
    assigned, = api.sql("select date_trunc('second', assigned_at) from trips where trip_id = %s", trip.id)[0]
    api.sql("update trips set assigned_at = %s where trip_id = %s", assigned, trip.id)
    assert get(f"/{off}/trips", **{"from": z(assigned)})["total_count"] == 1
    assert get(f"/{off}/trips", to=z(assigned))["total_count"] == 0


# --- 주문

def test_order_has_the_share_of_the_same_order_and_rider(api, get):
    me, at = member(api), datetime(2026, 12, 24, 13, tzinfo=timezone.utc)
    made = []
    for i, amounts in enumerate(([3100, 5900], [4200, 4800])):
        call = make_call(api)
        move_in(api, call, 0, me)
        made.append((*ordered(api, call, assign(api, call, make_shift(api)), amounts, at + i * MINUTE), call))
    found = get(f"/{me.id}/orders")
    assert found["total_count"] == 2
    assert [(i["order_id"], i["final_fare_krw"], i["my_share_id"], i["my_share_amount_krw"]) for i in found["items"]] == [
        (made[1][0], 9000, made[1][1][0], 4200), (made[0][0], 9000, made[0][1][0], 3100)]
    item = found["items"][0]
    assert set(item) == ORDER
    assert [item[name] for name in ("representative_customer_id", "discount_krw", "approved_krw", "refunded_krw", "net_paid_krw", "unpaid_krw")] \
        == [me.id, 0, 0, 0, 0, 9000]  # 금액은 분담금이 아니라 일행 전체의 합이다
    assert not any(shares[1] in str(found) for _, shares, _ in made)  # 동승자의 분담금
    assert ids(get(f"/{me.id}/orders", **{"from": z(at), "to": z(at + MINUTE)}), "order_id") == [made[0][0]]
    [friends] = get(f"/{made[0][2].people[1].id}/orders")["items"]
    assert (friends["order_id"], friends["my_share_id"], friends["my_share_amount_krw"]) == (made[0][0], made[0][1][1], 5900)


def test_party_member_who_did_not_ride_has_no_share(api, get):
    call = make_call(api)
    order, _ = ordered(api, call, assign(api, call, make_shift(api)), [9000, None])
    [item] = get(f"/{call.people[1].id}/orders")["items"]
    assert (item["order_id"], item["final_fare_krw"], item["my_share_id"], item["my_share_amount_krw"]) == (order, 9000, None, None)
    assert get(f"/{member(api).id}/orders")["total_count"] == 0


# --- 문의

def test_cases_are_reported_by_or_about_the_customer(api, get):
    call = make_call(api, 3)
    trip = assign(api, call, make_shift(api))
    me, friend, bystander = call.people
    again = make_call(api, 1)
    move_in(api, again, 0, me)
    assign(api, again, make_shift(api))
    mine, about, both = case(api, me, 24, kind="INQUIRY", category="FARE"), case(api, friend, 23), case(api, me, 22)
    for case_id, ride_id in ((about, me.ride), (about, again.people[0].ride), (both, me.ride)):  # 같은 고객의 탑승이 둘이어도 한 줄이다
        add(api, "case_links", case_id=case_id, ride_id=ride_id, relation="SUBJECT")
    add(api, "case_links", case_id=about, ride_id=friend.ride, relation="SUBJECT")  # 대상이 여럿인 문의
    for unclear in ({"ride_id": me.ride, "trip_id": trip.id, "relation": "SUBJECT"}, {"trip_id": trip.id, "relation": "SUBJECT"},
                    {"ride_id": me.ride, "relation": "RIDE"}, {"ride_id": me.ride, "trip_id": trip.id, "relation": "TRIP"}):
        add(api, "case_links", case_id=case(api, friend, 21), **unclear)
    add(api, "signals", case_id=case(api, friend, 20), member_id=me.id, evidence="{}", status="ACTIONED")  # 이상 징후도 신고 대상을 정하지 않는다

    def seen(who, **params):
        found = get(f"/{who.id}/cases", **params)
        assert found["total_count"] == len(found["items"])
        return [(i["case_id"], i["relation"]) for i in found["items"]]
    assert seen(me) == [(mine, "REPORTER"), (about, "SUBJECT"), (both, "REPORTER")]
    assert seen(me, relation="REPORTER") == [(mine, "REPORTER"), (both, "REPORTER")]
    assert seen(me, relation="SUBJECT") == [(about, "SUBJECT"), (both, "SUBJECT")]
    assert seen(friend, relation="SUBJECT") == [(about, "SUBJECT")]
    assert seen(bystander) == []
    assert seen(me, **{"from": "2026-12-23T00:00:00Z", "to": "2026-12-24T00:00:00Z"}) == [(about, "SUBJECT")]
    item = get(f"/{me.id}/cases")["items"][0]
    assert set(item) == CASE
    assert (item["case_no"][:2], item["reporter_type"], item["reporter_id"]) == ("Q-", "CUSTOMER", me.id)


# --- 감사와 한 시점

def test_each_read_is_audited_once(api, get, desk):
    me = member(api)
    get(keyword=me.name)
    assert audits(api, desk) == []
    for path in ("", *(f"/{name}" for name in HISTORY)):
        get(f"/{me.id}{path}")
    assert audits(api, desk) == [(action, None, "CUSTOMER", me.id, "SUCCEEDED") for action in (
        "CUSTOMER_READ", "CUSTOMER_CALLS_READ", "CUSTOMER_TRIPS_READ", "CUSTOMER_ORDERS_READ", "CUSTOMER_CASES_READ")]
    assert me.name not in str(api.sql("select * from audit_logs where operator_id = %s", desk["operator_id"]))


@pytest.mark.parametrize("path", ["", *(f"/{name}" for name in HISTORY)])
def test_nothing_is_shown_when_the_audit_fails(api, get, desk, monkeypatch, path):
    from backoffice import customers
    me, real = member(api), customers.audit

    async def broken(*args, **kw):
        await real(*args, **kw)
        raise RuntimeError("감사 저장 실패")
    with monkeypatch.context() as patch:
        patch.setattr(customers, "audit", broken)
        get(f"/{me.id}{path}", 500, "INTERNAL_SERVER_ERROR")
    assert audits(api, desk) == []
    get(f"/{me.id}{path}")
    assert len(audits(api, desk)) == 1


@pytest.mark.parametrize("path, target", [("", "unpaid_amount"), ("/calls", "read_page"), ("/orders", "fetch_page")])
def test_failed_read_leaves_no_audit(api, get, desk, monkeypatch, path, target):
    from backoffice import customers

    async def broken(*args, **kw):
        raise RuntimeError("조회 실패")
    monkeypatch.setattr(customers, target, broken)
    get(f"/{member(api).id}{path}", 500, "INTERNAL_SERVER_ERROR")
    assert audits(api, desk) == []


def test_total_count_matches_items(api, get, monkeypatch):
    from backoffice import customers
    name = f"시점{uuid.uuid4().hex[:8]}"
    member(api, name)
    real = customers.read_page

    class Conn:
        def __init__(self, conn):
            self.conn = conn

        async def execute(self, query, values=None):
            result = await self.conn.execute(query, values)
            if query.startswith("select count"):
                member(api, name)
            return result
    with monkeypatch.context() as patch:
        patch.setattr(customers, "read_page", lambda conn, *args: real(Conn(conn), *args))
        seen = get(keyword=name)
    assert (seen["total_count"], len(seen["items"])) == (1, 1)
    assert get(keyword=name)["total_count"] == 2


# --- 조회하는 사이의 권한과 세션

def while_changing(api, change, value, send):
    """권한을 바꾸고 아직 커밋하지 않은 동안 요청이 앞단 확인을 지나 기다리게 한 뒤, 커밋한다."""
    with ThreadPoolExecutor(1) as pool, psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute(change, (value,))
        running, until = pool.submit(send), time.monotonic() + 10
        while not api.sql("select count(*) from pg_stat_activity where datname = current_database() and %s = any(pg_blocking_pids(pid))",
                          other.info.backend_pid)[0][0]:
            assert time.monotonic() < until, "잠금을 기다리지 않음"
            time.sleep(0.01)
        other.commit()
        return running.result(timeout=20)


@pytest.mark.parametrize("path", ["", "/orders"])
@pytest.mark.parametrize("change", ["update operators set status = 'DISABLED' where operator_id = %s", REVOKE, EXPIRE])
def test_session_lost_while_reading(api, get, desk, change, path):
    me = member(api)
    while_changing(api, change, desk["operator_id"], lambda: get(f"/{me.id}{path}", 401, "UNAUTHORIZED"))
    assert audits(api, desk) == []


@pytest.mark.parametrize("path", ["", "/{}", "/{}/orders"])
def test_role_lost_while_reading_is_refused_and_audited_once(api, get, desk, path):
    path = path.format(member(api).id)
    while_changing(api, "update operators set role = 'DRIVER_REVIEWER' where operator_id = %s", desk["operator_id"],
                   lambda: get(path, 403, "PERMISSION_DENIED"))
    assert audits(api, desk) == [denied("CUSTOMER_READ", path)]


@pytest.mark.parametrize("path, error, query", BAD_FILTERS)
def test_bad_filter_is_refused_before_looking_up_the_customer(get, api, desk, path, error, query):
    get(path, 400, error, **query)
    assert audits(api, desk) == []


@pytest.mark.parametrize("path, error, query", BAD_FILTERS)
@pytest.mark.parametrize("change", [REVOKE, EXPIRE])
def test_lost_session_comes_before_a_bad_filter(api, get, desk, change, path, error, query):
    """앞단 확인을 지난 뒤 세션이 끝났으면 조건이 틀렸어도 401이다. 400이면 웹이 고객 자료를 그대로 둔다."""
    while_changing(api, change, desk["operator_id"], lambda: get(path, 401, "UNAUTHORIZED", **query))
    assert audits(api, desk) == []


@pytest.mark.parametrize("path, error, query", BAD_FILTERS)
def test_lost_role_comes_before_a_bad_filter(api, get, desk, path, error, query):
    while_changing(api, "update operators set role = 'DRIVER_REVIEWER' where operator_id = %s", desk["operator_id"],
                   lambda: get(path, 403, "PERMISSION_DENIED", **query))
    assert audits(api, desk) == [denied("CUSTOMER_READ", path)]


@pytest.mark.parametrize("path, error, query", [BAD_FILTERS[0], BAD_FILTERS[-1]])
def test_session_that_expires_after_the_check_comes_before_a_bad_filter(api, get, desk, monkeypatch, path, error, query):
    from backoffice import customers
    real, passed = customers._authorize, []

    async def slow(conn, who):
        expires_at = await real(conn, who)
        passed.append(who.operator_id)
        await conn.execute("select pg_sleep_until(%s::timestamptz + interval '10 milliseconds')", (expires_at,))
        return expires_at
    monkeypatch.setattr(customers, "_authorize", slow)
    api.sql("update admin_sessions set expires_at = clock_timestamp() + interval '3 seconds' where operator_id = %s", desk["operator_id"])
    get(path, 401, "UNAUTHORIZED", **query)
    assert passed == [desk["operator_id"]]  # 잠그고 확인할 때는 살아 있었다
    assert audits(api, desk) == []


def test_unrelated_change_only_reads_again(api, get, desk):
    """같은 운영자가 다른 곳에서 로그인하면 운영자 줄이 바뀐다. 권한은 그대로이므로 한 번 더 확인하고 보여 준다."""
    me = member(api)
    seen = while_changing(api, "update operators set last_login_at = now() where operator_id = %s", desk["operator_id"], lambda: get(f"/{me.id}"))
    assert seen["customer_id"] == me.id and len(audits(api, desk)) == 1


@pytest.mark.parametrize("customer", ["known", "cus_none"])
def test_session_that_expires_during_the_read(api, get, desk, monkeypatch, customer):
    """잠근 뒤에도 시간은 흐른다. 끝내기 직전에 만료됐으면 자료도 감사도 남기지 않고, 없는 고객이라는 답보다 401이 먼저다."""
    from backoffice import customers
    real, customer_id = customers._open, member(api).id if customer == "known" else customer

    async def slow(conn, *args):
        await conn.execute("select pg_sleep_until(expires_at + interval '10 milliseconds') from admin_sessions where operator_id = %s", (desk["operator_id"],))
        await real(conn, *args)
    monkeypatch.setattr(customers, "_open", slow)
    api.sql("update admin_sessions set expires_at = clock_timestamp() + interval '3 seconds' where operator_id = %s", desk["operator_id"])
    get(f"/{customer_id}", 401, "UNAUTHORIZED")
    assert audits(api, desk) == []
