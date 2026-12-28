"""호출한 뒤 쿠폰과 포인트를 바꾸는 API."""

import uuid

import pytest
from test_payment_calls import (
    add_member,
    get_wallet,
    join,
    log_in,
)
from test_payments import give, key, together


def place_call(api, *members, mode="EXTERNAL_POOL", payment="CARD", status="REQUESTED"):
    first = join(api, members[0], mode)
    party = api.sql(
        "select party_id from party_members where participant_id = %s", first
    )[0][0]
    for i, member in enumerate(members[1:], 2):
        api.sql(
            "insert into party_members (party_id, member_id, role, invite_status,"
            " invite_seq, invite_channel, invite_expires_at) values (%s, %s, 'MEMBER',"
            " 'ACCEPTED', %s, 'LINK', now())",
            party,
            member,
            i,
        )
    policy = api.sql("select policy_id from fare_policies limit 1")[0][0]
    return api.sql(
        "insert into calls (party_id, policy_id, origin, origin_name, mode,"
        " payment_type, status, request_key) values (%s, %s,"
        " 'SRID=4326;POINT(127.0731 37.5154)', '잠실', %s, %s, %s, %s) returning"
        " call_id",
        party,
        policy,
        mode,
        payment,
        status,
        uuid.uuid4().hex,
    )[0][0]


def choose(
    api, member, call, coupon=None, point=0, status=200, error=None, headers=None
):
    return api(
        "POST",
        f"/customer/calls/{call}/benefits",
        log_in(api, member),
        status,
        error,
        headers=headers or key(),
        json={"coupon_id": coupon, "point_amount": point},
    )


@pytest.fixture
def member(api):
    return add_member(api)


def test_benefits_are_chosen_changed_and_released(api, member):
    coupon, call = give(api, member, point=1500, coupon=2000), place_call(api, member)
    assert choose(api, member, call, coupon, 1000) == {
        "coupon_id": coupon,
        "coupon_amount_krw": 2000,
        "point_amount": 1000,
        "status": "RESERVED",
    }
    assert get_wallet(api, member) == (500, ["RESERVED"])
    choose(api, member, call, coupon, 300)  # 같은 쿠폰을 그대로 두고 포인트만 바꾼다
    assert get_wallet(api, member) == (1200, ["RESERVED"])
    assert choose(api, member, call)["coupon_id"] is None
    assert get_wallet(api, member) == (1500, ["AVAILABLE"])


def test_same_request_is_applied_once(api, member):
    give(api, member, point=1000)
    call, headers = place_call(api, member), key()
    first = choose(api, member, call, point=400, headers=headers)
    assert choose(api, member, call, point=400, headers=headers) == first
    choose(api, member, call, None, 500, 409, "IDEMPOTENCY_KEY_REUSED", headers)
    assert get_wallet(api, member)[0] == 600


def test_simultaneous_changes_leave_one_reservation(api, member):
    give(api, member, point=1000)
    call = place_call(api, member)
    together(*[lambda: choose(api, member, call, point=700)] * 4)
    assert get_wallet(api, member)[0] == 300


def test_each_companion_uses_their_own_benefits(api, member):
    friend = add_member(api)
    give(api, member, point=1000)
    give(api, friend, point=1000)
    call = place_call(api, member, friend)
    choose(api, member, call, point=100)
    choose(api, friend, call, point=200)
    assert (get_wallet(api, member)[0], get_wallet(api, friend)[0]) == (900, 800)


def test_other_calls_are_hidden(api, member):
    call, stranger = place_call(api, member), add_member(api)
    choose(api, stranger, call, None, 0, 404, "CALL_NOT_FOUND")
    choose(api, member, "call_none", None, 0, 404, "CALL_NOT_FOUND")
    api.sql(
        "insert into party_members (party_id, member_id, role, invite_status,"
        " invite_seq, invite_channel, invite_expires_at) select party_id, %s, 'MEMBER',"
        " 'PENDING', 2, 'LINK', now() from calls where call_id = %s",
        stranger,
        call,
    )
    choose(api, stranger, call, None, 0, 404, "CALL_NOT_FOUND")


@pytest.mark.parametrize("status", ["PROVISIONAL", "CONFIRMED", "BOARDED"])
def test_can_change_until_the_ride_ends(api, member, status):
    give(api, member, point=100)
    choose(api, member, place_call(api, member, status=status), point=100)
    assert get_wallet(api, member)[0] == 0


def test_locked_after_the_ride(api, member):
    give(api, member, point=100)
    call = place_call(api, member)
    choose(api, member, call, point=60)
    api.sql("update calls set status = 'COMPLETED' where call_id = %s", call)
    choose(api, member, call, None, 0, 409, "BENEFIT_LOCKED")
    assert get_wallet(api, member)[0] == 40


@pytest.mark.parametrize(
    "call",
    [
        {"mode": "SOLO"},
        {"mode": "PARTY_ONLY"},
        {"payment": "ON_SITE"},
        {"status": "CANCELED"},
        {"status": "UNMATCHED"},
        {"status": "NO_SHOW"},
    ],
)
def test_calls_that_cannot_use_benefits(api, member, call):
    give(api, member, point=100)
    call = place_call(api, member, **call)
    choose(api, member, call, None, 100, 422, "BENEFIT_NOT_APPLICABLE")
    assert get_wallet(api, member)[0] == 100


def test_failure_keeps_the_old_choice(api, member):
    coupon, theirs = (
        give(api, member, point=500, coupon=2000),
        give(api, add_member(api), coupon=2000),
    )
    call = place_call(api, member)
    choose(api, member, call, coupon, 200)
    for wrong, point in ((theirs, 0), ("cpn_none", 0), (coupon, 501)):
        choose(api, member, call, wrong, point, 422, "BENEFIT_NOT_APPLICABLE")
    choose(api, member, call, coupon, 1001, 400, "INVALID_REQUEST")
    assert get_wallet(api, member) == (300, ["RESERVED"])


def test_point_amount_is_required(api, member):
    call, token = place_call(api, member), log_in(api, member)
    path = f"/customer/calls/{call}/benefits"
    api("POST", path, token, 400, "INVALID_REQUEST", headers=key(), json={})
    api("POST", path, token, 400, "INVALID_REQUEST", json={"point_amount": 0})
    api("POST", path, None, 401, "UNAUTHORIZED", headers=key(), json={})


def read(api, member, call, status=200, error=None):
    return api(
        "GET", f"/customer/calls/{call}/benefits", log_in(api, member), status, error
    )


def test_reading_shows_what_this_call_holds(api, member):
    coupon = give(api, member, point=1500, coupon=2000)
    call, other = place_call(api, member), place_call(api, member)
    empty = {
        "coupon_id": None,
        "point_amount": 0,
        "usable_point_limit": 1000,
        "is_applicable": True,
        "is_changeable": True,
    }
    assert read(api, member, call) == empty
    choose(api, member, call, coupon, 800)
    # 잔액은 700이지만 잡아 둔 800을 먼저 풀므로 1000까지 고를 수 있다
    chosen = {**empty, "coupon_id": coupon, "point_amount": 800}
    assert read(api, member, call) == chosen
    assert read(api, member, other) == {**empty, "usable_point_limit": 700}
    choose(api, member, call, coupon, 1000)
    assert read(api, member, call) == {**chosen, "point_amount": 1000}
    choose(api, member, call)
    assert read(api, member, call) == empty


@pytest.mark.parametrize(
    "call, applicable, changeable",
    [
        ({"mode": "PARTY_ONLY"}, False, True),
        ({"payment": "ON_SITE"}, False, True),
        ({"status": "COMPLETED"}, True, False),
        ({"status": "CANCELED"}, True, False),
    ],
)
def test_reading_tells_whether_it_can_change(api, member, call, applicable, changeable):
    found = read(api, member, place_call(api, member, **call))
    assert (found["is_applicable"], found["is_changeable"]) == (applicable, changeable)


def test_reading_hides_other_calls(api, member):
    call = place_call(api, member)
    read(api, add_member(api), call, 404, "CALL_NOT_FOUND")
    read(api, member, "call_none", 404, "CALL_NOT_FOUND")
