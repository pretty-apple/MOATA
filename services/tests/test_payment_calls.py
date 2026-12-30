"""호출할 때 카드를 확인하고 혜택을 예약하는 함수와, 그 예약을 정산에 잇는 부분."""

import uuid

import pytest
from test_accounts import new_phone
from test_drivers import operator  # noqa: F401
from test_payments import (  # noqa: F401
    fake_pg,
    give,
    my_share,
    pay,
    receipt,
    refund,
    together,
    work,
)

from tools.payments_demo import make_trip


def run(api, func):
    """호출 담당처럼 트랜잭션을 열고 부른다."""

    async def go():
        from core.db import db

        async with db.connection() as conn, conn.transaction():
            return await func(conn)

    return api.client.portal.call(go)


def join(api, member, mode="EXTERNAL_POOL"):
    """일행과 신청자의 참여 정보. 아직 호출은 없다."""
    party = api.sql(
        "insert into parties (party_status, mode) values ('ACTIVE', %s) returning"
        " party_id",
        mode,
    )[0][0]
    return api.sql(
        "insert into party_members (party_id, member_id, role, invite_status,"
        " invite_seq) values (%s, %s, 'REPRESENTATIVE', 'ACCEPTED', 1) returning"
        " participant_id",
        party,
        member,
    )[0][0]


def add_member(api):
    return api.sql(
        "insert into members (phone, name, gender, birth_date) values (%s, '가',"
        " 'FEMALE', '2001-03-15') returning member_id",
        new_phone(),
    )[0][0]


def add_card(api, member):
    return api.sql(
        "insert into payment_methods (member_id, token_ref, card_company, last_four)"
        " values (%s, %s, '가짜카드', '0001') returning method_id",
        member,
        uuid.uuid4().hex,
    )[0][0]


def prepare(api, member, participant, method, coupon=None, point=0, kind="CARD"):
    from payments.calls import prepare_payment

    return run(
        api,
        lambda conn: prepare_payment(
            conn,
            member_id=member,
            participant_id=participant,
            payment_type=kind,
            method_id=method,
            coupon_id=coupon,
            point_amount=point,
        ),
    )


def release(api, participant):
    from payments.calls import release_benefits

    return run(api, lambda conn: release_benefits(conn, participant))


def get_wallet(api, member):
    """GET /customer/me/benefits가 보여 주는 (포인트 잔액, 쿠폰 상태들)."""

    async def go():
        from payments.benefits import get_benefits

        return await get_benefits(member)

    found = api.client.portal.call(go)
    return found["point_balance"], [c["status"] for c in found["coupons"]]


def fails(status, code, func, *args, **kw):
    from core.http import ApiError

    with pytest.raises(ApiError) as e:
        func(*args, **kw)
    assert (e.value.status_code, e.value.error) == (status, code)


@pytest.fixture
def me(api):
    member = add_member(api)
    return member, join(api, member), add_card(api, member)


# --- 카드 확인과 혜택 예약 ---


def test_card_only(api, me):
    member, participant, method = me
    assert prepare(api, member, participant, method) == {
        "method_id": method,
        "coupon_id": None,
        "coupon_amount_krw": 0,
        "point_amount": 0,
    }
    assert api.sql(
        "select method_id from party_members where participant_id = %s", participant
    ) == [(method,)]


def test_benefits_are_reserved_and_released_once(api, me):
    member, participant, method = me
    coupon = give(api, member, point=1500, coupon=2000)
    assert prepare(api, member, participant, method, coupon, 1000) == {
        "method_id": method,
        "coupon_id": coupon,
        "coupon_amount_krw": 2000,
        "point_amount": 1000,
    }
    assert get_wallet(api, member) == (500, ["RESERVED"])
    # 다시 고르면 앞의 예약을 풀고 새로 잡는다
    prepare(api, member, participant, method, None, 700)
    assert get_wallet(api, member) == (800, ["AVAILABLE"])
    prepare(api, member, participant, method, coupon, 1000)
    # 동시에, 그리고 여러 번 돌려줘도 한 번만 돌아온다
    together(*[lambda: release(api, participant)] * 4)
    release(api, participant)
    assert get_wallet(api, member) == (1500, ["AVAILABLE"])
    release(api, join(api, member))  # 잡아 둔 것이 없어도 된다


def test_wrong_cards(api, me):
    member, participant, method = me
    theirs, removed = add_card(api, add_member(api)), add_card(api, member)
    api.sql(
        "update payment_methods set disabled_at = now() where method_id = %s", removed
    )
    fails(400, "INVALID_REQUEST", prepare, api, member, participant, None)
    for wrong in ("pm_none", theirs, removed):
        fails(404, "PAYMENT_METHOD_NOT_FOUND", prepare, api, member, participant, wrong)
    with pytest.raises(LookupError):  # 남의 참여 정보에는 저장하지 않는다
        prepare(api, member, join(api, add_member(api)), method)


def test_benefits_that_cannot_be_used(api, me):
    member, participant, method = me
    coupon = give(api, member, point=500, coupon=2000)
    theirs = give(api, add_member(api), coupon=2000)
    expired = give(api, member, coupon=300)
    api.sql("update coupons set expires_at = now() where coupon_id = %s", expired)
    no = (422, "BENEFIT_NOT_APPLICABLE", prepare, api, member)
    fails(*no, participant, method, point=501)
    for wrong in ("cpn_none", theirs, expired):
        fails(*no, participant, method, wrong)
    # 앱으로 결제하는 같이 타기에만 쓴다
    fails(*no, join(api, member, "SOLO"), method, coupon)
    fails(*no, join(api, member, "PARTY_ONLY"), method, point=100)
    fails(*no, participant, None, coupon, kind="ON_SITE")
    for point in (-1, 1001):
        fails(
            400,
            "INVALID_REQUEST",
            prepare,
            api,
            member,
            participant,
            method,
            point=point,
        )
    prepare(api, member, participant, method, coupon)
    # 다른 호출이 잡아 둔 쿠폰
    fails(*no, join(api, member), method, coupon)
    assert get_wallet(api, member)[0] == 500


def test_on_site_keeps_no_card(api, me):
    member, _, method = me
    participant = join(api, member, "SOLO")
    assert prepare(api, member, participant, method, kind="ON_SITE") == {
        "method_id": None,
        "coupon_id": None,
        "coupon_amount_krw": 0,
        "point_amount": 0,
    }


def test_failure_cancels_the_whole_call(api):
    """once 안에서 실패하면 일행도 키도 남지 않아 같은 키로 다시 신청할 수 있다."""
    from core.idempotency import once
    from payments.calls import prepare_payment

    member, request_key = add_member(api), uuid.uuid4()
    method = add_card(api, member)
    give(api, member, point=500)

    def request(point):
        async def go(conn):
            async def save():
                party = await (
                    await conn.execute(
                        "insert into parties (party_status, mode) values ('ACTIVE',"
                        " 'EXTERNAL_POOL') returning party_id"
                    )
                ).fetchone()
                participant = await (
                    await conn.execute(
                        "insert into party_members (party_id, member_id, role,"
                        " invite_status, invite_seq) values (%s, %s, 'REPRESENTATIVE',"
                        " 'ACCEPTED', 1) returning participant_id",
                        (party[0], member),
                    )
                ).fetchone()
                return await prepare_payment(
                    conn,
                    member_id=member,
                    participant_id=participant[0],
                    payment_type="CARD",
                    method_id=method,
                    coupon_id=None,
                    point_amount=point,
                )

            return await once(conn, member, request_key, str(point), save)

        return run(api, go)

    def count():
        return api.sql(
            "select (select count(*)::int from party_members where member_id = %s),"
            " (select count(*)::int from idempotency_keys where key = %s)",
            member,
            request_key,
        )[0]

    fails(422, "BENEFIT_NOT_APPLICABLE", request, 501)
    assert count() == (0, 0)
    first, again = request(500), request(500)
    assert first == again and first["point_amount"] == 500
    assert count() == (1, 1) and get_wallet(api, member)[0] == 0


@pytest.mark.parametrize("kind", ["coupon", "point"])
def test_two_calls_cannot_reserve_the_same_benefit(api, kind):
    from core.http import ApiError

    member = add_member(api)
    method = add_card(api, member)
    chosen = (
        {"coupon": give(api, member, coupon=2000)}
        if kind == "coupon"
        else {"point": 1000}
    )
    if kind == "point":
        give(api, member, point=1000)

    def send(participant):
        def go():
            try:
                prepare(api, member, participant, method, **chosen)
            except ApiError as e:
                return e.error
            return "OK"

        return go

    results = together(*[send(join(api, member)) for _ in range(3)])
    assert sorted(results) == ["BENEFIT_NOT_APPLICABLE"] * 2 + ["OK"]
    assert get_wallet(api, member) == (
        (0, ["RESERVED"]) if chosen.get("coupon") else (0, [])
    )


# --- 정산에 잇기 ---


@pytest.fixture
def ride_with(api, work):  # noqa: F811
    """운행 중에 혜택을 잡아 두고, 끝난 뒤 정산까지 한다."""

    def go(chosen, **kw):
        trip = make_trip(api.conn, **kw)
        trip.coupons = {}
        for name, (point, coupon) in chosen.items():
            person = trip.people[name]
            person.participant = api.sql(
                "select participant_id from trip_passengers where ride_id = %s",
                person.ride,
            )[0][0]
            trip.coupons[name] = give(api, person.member, point, coupon)
            method = add_card(api, person.member)
            prepare(
                api,
                person.member,
                person.participant,
                method,
                trip.coupons[name],
                point,
            )
        work()
        trip.token = {
            name: log_in(api, person.member) for name, person in trip.people.items()
        }
        return trip

    return go


def log_in(api, member):
    from core.auth import create_access_token

    session = api.sql(
        "insert into sessions (member_id, refresh_token_hash, expires_at) values (%s,"
        " %s, now() + interval '1 day') returning session_id",
        member,
        uuid.uuid4().hex,
    )[0][0]
    return create_access_token("customer", member, session)[0]


def get_money(api, trip, who):
    """(분담금, 쿠폰, 포인트, 낼 금액, 상태)"""
    share = my_share(api, trip, who)
    return (
        share["amount_krw"],
        share["coupon_discount_krw"],
        share["point_discount_krw"],
        share["payable_amount_krw"],
        share["status"],
    )


def test_reserved_benefits_are_taken_off_once(api, work, ride_with):  # noqa: F811
    trip = ride_with({"윤서": (1000, 2000)})
    yunseo = trip.people["윤서"]
    assert get_money(api, trip, "윤서") == (9000, 2000, 1000, 6000, "UNPAID")
    assert get_money(api, trip, "민지") == (6000, 0, 0, 6000, "UNPAID")
    # 정산이 다시 돌거나 뒤늦게 돌려 달라고 해도 그대로다
    work()
    release(api, yunseo.participant)
    assert get_money(api, trip, "윤서") == (9000, 2000, 1000, 6000, "UNPAID")
    assert get_wallet(api, yunseo.member) == (0, ["RESERVED"])
    paid = pay(api, trip, "윤서", seen=6000)
    assert (paid["status"], paid["amount_krw"]) == ("APPROVED", 6000)
    assert get_wallet(api, yunseo.member) == (0, ["USED"])
    release(api, yunseo.participant)
    assert get_wallet(api, yunseo.member) == (0, ["USED"])
    assert get_money(api, trip, "윤서") == (9000, 2000, 1000, 6000, "PAID")


def test_benefits_can_be_chosen_again_at_payment(api, ride_with):
    trip = ride_with({"윤서": (1000, 2000)})
    member = trip.people["윤서"].member
    # 포인트만 쓰기로 바꾼다. 쿠폰은 돌아오고 포인트는 한 번만 빠진다
    pay(api, trip, "윤서", "fake-decline", coupon_id=None, point_krw=400, seen=8600)
    assert get_money(api, trip, "윤서") == (9000, 0, 400, 8600, "UNPAID")
    assert get_wallet(api, member) == (600, ["AVAILABLE"])
    pay(api, trip, "윤서", coupon_id=trip.coupons["윤서"], point_krw=1000, seen=6000)
    assert get_wallet(api, member) == (0, ["USED"])


def test_full_refund_gives_reserved_benefits_back(
    api,
    work,  # noqa: F811
    ride_with,
    operator,  # noqa: F811
):
    trip = ride_with({"윤서": (1000, 2000)})
    payment = pay(api, trip, "윤서", seen=6000)["payment_id"]
    refund(api, operator("ADMIN"), payment, 6000)
    work()
    assert get_wallet(api, trip.people["윤서"].member) == (1000, ["AVAILABLE"])


def test_benefits_larger_than_the_share(api, ride_with):
    trip = ride_with({"민지": (1000, 5500), "윤서": (1000, 9500)})
    # 쿠폰을 먼저 쓰고 포인트는 남은 금액만 쓴다. 다 냈으니 결제할 것이 없다
    assert get_money(api, trip, "민지") == (6000, 5500, 500, 0, "PAID")
    assert get_wallet(api, trip.people["민지"].member) == (500, ["USED"])
    assert get_money(api, trip, "윤서") == (9000, 9000, 0, 0, "PAID")
    assert get_wallet(api, trip.people["윤서"].member) == (1000, ["USED"])
    pay(api, trip, "윤서", status=409, error="SHARE_ALREADY_PAID", seen=0)
    assert receipt(api, trip, "윤서")["payments"] == []


def test_held_share_keeps_the_reservation(api, ride_with):
    """중단된 운행에서 보류한 사람은 혜택으로 다 덮여도 낸 것으로 보지 않는다."""
    trip = ride_with(
        {"가": (1000, 0), "나": (0, 9000)},
        parties=[{"가": 1}, {"나": 1}],
        fares=(9000,),
        is_interrupted=True,
    )
    assert get_money(api, trip, "가") == (4500, 0, 1000, 3500, "UNPAID")
    assert get_money(api, trip, "나") == (4500, 4500, 0, 0, "UNPAID")
    assert my_share(api, trip, "나")["is_billing_held"]
    assert get_wallet(api, trip.people["나"].member) == (0, ["RESERVED"])
    pay(api, trip, "가", status=409, error="BILLING_ON_HOLD", seen=3500)


def test_absent_passenger_gets_benefits_back(api, ride_with):
    trip = ride_with(
        {"나": (700, 1000)},
        parties=[{"가": 1, "나": 1}, {"다": 1}],
        fares=(9000,),
        absent=("나",),
    )
    assert get_wallet(api, trip.people["나"].member) == (700, ["AVAILABLE"])
    assert get_money(api, trip, "가") == (4500, 0, 0, 4500, "UNPAID")


@pytest.mark.parametrize("is_pooled", [True, False])
def test_pool_coupon_needs_a_pooled_trip(api, work, is_pooled):  # noqa: F811
    """같이 타기로 불렀어도 다른 일행과 타지 않았으면 그 쿠폰은 돌아온다."""
    trip = make_trip(
        api.conn,
        parties=[{"가": 1}, {"나": 1}] if is_pooled else [{"가": 1}],
        fares=(9000,),
    )
    person = trip.people["가"]
    participant, party = api.sql(
        "select participant_id, party_id from trip_passengers join party_members using"
        " (participant_id) where ride_id = %s",
        person.ride,
    )[0]
    api.sql("update parties set mode = 'EXTERNAL_POOL' where party_id = %s", party)
    coupon = give(api, person.member, point=500, coupon=2000)
    api.sql("update coupons set condition = 'POOL_ONLY' where coupon_id = %s", coupon)
    method = add_card(api, person.member)
    prepare(api, person.member, participant, method, coupon, 500)
    work()
    assert get_wallet(api, person.member) == (
        0,
        ["RESERVED" if is_pooled else "AVAILABLE"],
    )
    assert api.sql(
        "select amount - effective_amount from order_shares where ride_id = %s",
        person.ride,
    ) == [(2500 if is_pooled else 500,)]
