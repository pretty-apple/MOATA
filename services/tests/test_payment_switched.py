"""호출 방식을 바꾸다 멈췄을 때 결제 근거를 확인하는 함수. 가짜 결제사로 확인한다."""

import uuid

import pytest
from test_drivers import operator  # noqa: F401
from test_payment_calls import add_card, add_member, join, prepare, run
from test_payments import charges, fake_pg, give, pay, receipt, ride, work  # noqa: F401


def check(api, old, new, **kw):
    async def go():
        from core.db import db
        from payments.switched import check_switched_payment

        async with db.connection() as conn:
            return await check_switched_payment(conn, old, new, **kw)

    return api.client.portal.call(go)


def add_call(api, participant, mode, payment="CARD", parent=None):
    return api.sql(
        "insert into calls (party_id, parent_call_id, policy_id, origin, origin_name,"
        " mode, payment_type, request_key) select party_id, %s, (select policy_id from"
        " fare_policies order by valid_from limit 1), 'SRID=4326;POINT(127 37.5)',"
        " '잠실', %s, %s, %s from party_members where participant_id = %s returning"
        " call_id",
        parent,
        mode,
        payment,
        uuid.uuid4().hex,
        participant,
    )[0][0]


@pytest.fixture
def switched(api, ride):  # noqa: F811
    """같이 타기에서 혼자 타기로 바꾼 두 호출. 요금 정책은 ride가 만든다."""
    ride()

    def go(payment="CARD"):
        member = add_member(api)
        before, after = join(api, member), join(api, member, "SOLO")
        old = add_call(api, before, "EXTERNAL_POOL", payment)
        new = add_call(api, after, "SOLO", payment, old)
        return member, before, after, old, new

    return go


def test_own_card_and_no_payment(api, switched):
    member, _, after, old, new = switched()
    assert check(api, old, new) == "UNCLEAR"  # 카드를 저장하지 못한 접수
    prepare(api, member, after, add_card(api, member))
    assert check(api, old, new) == check(api, old, new) == "MATCHED"
    others = add_card(api, add_member(api))
    api.sql(
        "update party_members set method_id = %s where participant_id = %s",
        others,
        after,
    )
    assert check(api, old, new) == "UNCLEAR"


def test_paying_the_driver_needs_no_card(api, switched):
    *_, old, new = switched("ON_SITE")
    assert check(api, old, new) == "NOT_REQUIRED"


def test_benefits_left_on_the_old_call(api, switched):
    from payments.calls import release_benefits

    member, before, after, old, new = switched()
    card = add_card(api, member)
    give(api, member, point=500)
    prepare(api, member, before, card, None, 500)
    prepare(api, member, after, card)
    assert check(api, old, new) == "UNCLEAR"
    run(api, lambda conn: release_benefits(conn, before))
    assert check(api, old, new) == "MATCHED"


def follow(api, trip, who):
    """결제가 걸린 호출을 앞 호출로 둔다. 있어서는 안 되는 상태다."""
    member = trip.people[who].member
    after = join(api, member, "SOLO")
    prepare(api, member, after, add_card(api, member))
    old = trip.people[who].call
    return old, add_call(api, after, "SOLO", parent=old)


def test_lost_answer_is_looked_up_and_never_charged_again(api, ride):  # noqa: F811
    trip = ride()
    first = pay(api, trip, "민지", "fake-timeout")
    assert first["status"] == "CHECKING"
    share = receipt(api, trip, "민지")["share_id"]
    old, new = follow(api, trip, "민지")
    assert check(api, old, new) == check(api, old, new) == "UNCLEAR"
    assert api.sql(
        "select payment_id, status from payments where share_id = %s", share
    ) == [(first["payment_id"], "APPROVED")]
    assert charges(api, share) == 6000


def test_lost_request_is_clear_once_it_is_known_to_have_failed(api, ride):  # noqa: F811
    trip = ride()
    first = pay(api, trip, "민지", "fake-lost")["payment_id"]
    old, new = follow(api, trip, "민지")
    assert check(api, old, new) == "UNCLEAR"  # 늦게 승인될 수 있다
    api.sql(
        "update payments set requested_at = now() - interval '2 minutes' where"
        " payment_id = %s",
        first,
    )
    assert check(api, old, new) == "MATCHED"
    assert api.sql("select status from payments where payment_id = %s", first) == [
        ("FAILED",)
    ]


def test_provider_that_does_not_answer(api, ride):  # noqa: F811
    trip = ride()
    pay(api, trip, "민지", "fake-timeout")
    old, new = follow(api, trip, "민지")

    async def broken(payment_id):
        raise TimeoutError

    assert check(api, old, new, recheck=broken) == "UNCLEAR"
