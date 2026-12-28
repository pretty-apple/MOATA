import pytest
from test_drivers import operator  # noqa: F401
from test_hold_decisions import decide, report
from test_payments import (  # noqa: F401
    fake_pg,
    give,
    my_order,
    pay,
    receipt,
    refund,
    ride,
    work,
)


def suggested(api, op, order_id):
    items = api("GET", f"/admin/orders/{order_id}/payments", op["access_token"])[
        "items"
    ]
    return {
        i["payment_id"]: (
            i["suggested_refund"]["amount_krw"],
            i["suggested_refund"]["returns_benefits"],
        )
        for i in items
    }


def test_nothing_to_refund_when_charged_correctly(api, ride, work, operator):  # noqa: F811
    trip, op = ride(), operator("ADMIN")
    failed = pay(api, trip, "민지", "fake-decline")["payment_id"]
    paid = pay(api, trip, "민지")["payment_id"]
    order_id = my_order(api, trip, "민지")
    assert suggested(api, op, order_id) == {failed: (0, False), paid: (0, False)}
    refund(api, op, paid, 2000)
    assert suggested(api, op, order_id)[paid] == (0, False)


@pytest.mark.parametrize("owed, expected", [(4000, (2000, False)), (0, (6000, True))])
def test_refunds_only_what_was_overpaid(api, ride, work, operator, owed, expected):  # noqa: F811
    trip, op = ride(), operator("ADMIN")
    paid = pay(api, trip, "민지")
    order_id = my_order(api, trip, "민지")
    api.sql(
        "update order_shares set effective_amount = %s where share_id = %s",
        owed,
        paid["share_id"],
    )
    assert suggested(api, op, order_id) == {paid["payment_id"]: expected}
    refund(api, op, paid["payment_id"], 500)
    left = (expected[0] - 500, expected[1])
    assert suggested(api, op, order_id) == {paid["payment_id"]: left}
    work()
    assert suggested(api, op, order_id) == {paid["payment_id"]: left}


def test_failed_refund_after_void_is_suggested_again(api, ride, operator):  # noqa: F811
    trip, op = ride(), operator("ADMIN")
    paid = pay(api, trip, "민지")
    order_id = my_order(api, trip, "민지")
    report(api, trip, "민지")
    [asked] = decide(api, op, paid["share_id"], "VOID")["refunds"]
    assert suggested(api, op, order_id) == {paid["payment_id"]: (0, False)}
    api.sql("update refunds set status = 'FAILED' where task_id = %s", asked["task_id"])
    assert suggested(api, op, order_id) == {paid["payment_id"]: (6000, False)}


def test_discount_is_not_refunded_in_cash(api, ride, operator):  # noqa: F811
    trip, op = ride(), operator("ADMIN")
    give(api, trip.people["민지"].member, point=1000)
    paid = pay(api, trip, "민지", point_krw=1000)
    order_id = my_order(api, trip, "민지")
    assert suggested(api, op, order_id) == {paid["payment_id"]: (0, False)}
    report(api, trip, "민지")
    [asked] = decide(api, op, paid["share_id"], "VOID")["refunds"]
    assert asked["amount_krw"] == 5000
