import pytest
from test_boarding import key
from test_drivers import operator  # noqa: F401
from test_payment_calls import get_wallet, ride_with  # noqa: F401
from test_payments import (  # noqa: F401
    ask_card_change,
    charges,
    fake_pg,
    get_points,
    give,
    pay,
    receipt,
    refund,
    ride,
    work,
)


def report(api, trip, who, hold=False, category="NO_SHOW"):
    person = trip.people[who]
    case_id = api.sql(
        "insert into cases (member_id, kind, category, original) values (%s, 'REPORT',"
        " %s, '타지 않았는데 운행이 시작됐어요.') returning case_id",
        person.member,
        category,
    )[0][0]
    api.sql(
        "insert into case_links (case_id, ride_id, relation) values (%s, %s, 'TRIP')",
        case_id,
        person.ride,
    )
    if hold:
        api.sql(
            "update order_shares set billing_hold = true, settlement_status ="
            " 'ESTIMATED', hold_case_id = %s where ride_id = %s",
            case_id,
            person.ride,
        )
    return case_id


def decide(api, op, share, decision, status=200, error=None, headers=None):
    return api(
        "POST",
        f"/admin/order-shares/{share}/hold-decisions",
        op["access_token"],
        status,
        error,
        headers=headers or key(),
        json={"decision": decision, "reason": "운행 기록 확인"},
    )


def state(api, share):
    return api.sql(
        "select s.status, settlement_status, billing_hold, hold_case_id,"
        " effective_amount, o.status from order_shares s join orders o using"
        " (order_id) where share_id = %s",
        share,
    )[0]


def test_charge_resumes_billing(api, ride, operator):  # noqa: F811
    trip, op = ride(), operator("ADMIN")
    share = receipt(api, trip, "민지")["share_id"]
    case_id = report(api, trip, "민지", hold=True)
    pay(api, trip, "민지", status=409, error="BILLING_ON_HOLD")
    assert decide(api, op, share, "CHARGE") == {
        "share_id": share,
        "decision": "CHARGE",
        "case_id": case_id,
        "status": "UNPAID",
        "effective_amount_krw": 6000,
        "refunds": [],
    }
    assert state(api, share) == ("UNPAID", "BILLED", False, None, 6000, "BILLED")
    pay(api, trip, "민지")
    decide(api, op, share, "CHARGE", 409, "BILLING_NOT_HELD")


def test_charge_after_interruption(api, ride, operator):  # noqa: F811
    trip, op = ride(is_interrupted=True), operator("ADMIN")
    share = receipt(api, trip, "지호")["share_id"]
    decide(api, op, share, "CHARGE")
    assert state(api, share) == ("UNPAID", "BILLED", False, None, 10000, "BILLED")
    pay(api, trip, "지호")
    on_site = ride(
        parties=[{"가": 1}], fares=(9000,), payment_type="ON_SITE", is_interrupted=True
    )
    share = receipt(api, on_site, "가")["share_id"]
    decide(api, op, share, "CHARGE")
    assert state(api, share) == ("PAID", "BILLED", False, None, 9000, "BILLED")


def test_void_before_payment(api, ride, operator):  # noqa: F811
    trip, op = ride(parties=[{"민지": 1, "윤서": 1}], fares=(9000,)), operator("ADMIN")
    minji = trip.people["민지"].member
    give(api, minji, point=1000)
    pay(api, trip, "민지", "fake-decline", point_krw=1000)
    assert get_points(api, trip) == 0
    share = receipt(api, trip, "민지")["share_id"]
    report(api, trip, "민지", hold=True)
    assert decide(api, op, share, "VOID")["refunds"] == []
    assert state(api, share) == ("VOIDED", "ESTIMATED", False, None, 0, "BILLED")
    assert get_points(api, trip) == 1000
    pay(api, trip, "민지", status=409, error="NOT_PAYABLE", seen=0)
    pay(api, trip, "윤서")
    decide(api, op, share, "VOID", 409, "SHARE_ALREADY_VOIDED")
    decide(api, op, share, "CHARGE", 409, "SHARE_ALREADY_VOIDED")
    order_id = receipt(api, trip, "민지")["order_id"]
    order = api("GET", f"/admin/orders/{order_id}", op["access_token"])
    mine = next(s for s in order["shares"] if s["share_id"] == share)
    assert (order["discount_krw"], order["unpaid_krw"]) == (0, 0)
    assert (mine["amount_krw"], mine["effective_amount_krw"]) == (4500, 0)


def test_void_refunds_card_and_benefits(api, ride, work, operator):  # noqa: F811
    trip, op = ride(), operator("ADMIN")
    give(api, trip.people["민지"].member, point=1000)
    paid = pay(api, trip, "민지", point_krw=1000)
    refund(api, op, paid["payment_id"], 2000)
    work()
    share, headers = paid["share_id"], key()
    decide(api, op, share, "VOID", 409, "BILLING_NOT_HELD")
    report(api, trip, "민지", category="VEHICLE_MISMATCH")
    decide(api, op, share, "VOID", 409, "BILLING_NOT_HELD")
    case_id = report(api, trip, "민지")
    done = decide(api, op, share, "VOID", headers=headers)
    assert decide(api, op, share, "VOID", headers=headers) == done
    [asked] = done["refunds"]
    assert (asked["payment_id"], asked["amount_krw"]) == (paid["payment_id"], 3000)
    assert api.sql(
        "select case_id from payment_tasks where task_id = %s", asked["task_id"]
    ) == [(case_id,)]
    assert state(api, share) == ("VOIDED", "BILLED", False, None, 0, "VOIDED")
    assert (charges(api, share), get_points(api, trip)) == (3000, 1000)
    items = api(
        "GET",
        f"/customer/payments/{paid['payment_id']}/adjustments",
        trip.token["민지"],
    )["items"]
    assert "POINT_RESTORE" in [i["kind"] for i in items]
    work()
    assert (charges(api, share), get_points(api, trip)) == (0, 1000)
    mine = receipt(api, trip, "민지")
    assert (mine["payable_krw"], mine["discount_krw"]) == (0, 0)
    order = api("GET", f"/admin/orders/{mine['order_id']}", op["access_token"])
    [shown] = order["shares"]
    assert (shown["effective_amount_krw"], shown["discount_krw"]) == (0, 0)


def test_void_when_benefits_paid_everything(api, ride, operator):  # noqa: F811
    trip, op = ride(parties=[{"민지": 1}], fares=(1000,)), operator("ADMIN")
    give(api, trip.people["민지"].member, point=1000)
    share = pay(api, trip, "민지", point_krw=1000)["share_id"]
    report(api, trip, "민지")
    assert decide(api, op, share, "VOID")["refunds"] == []
    assert get_points(api, trip) == 1000


def test_void_after_card_change_refunds_only_the_new_card(  # noqa: F811
    api,
    ride,  # noqa: F811
    work,  # noqa: F811
    operator,  # noqa: F811
):
    trip, op = ride(), operator("ADMIN")
    old = pay(api, trip, "민지")
    share = old["share_id"]
    report(api, trip, "민지")
    ask_card_change(api, trip, old["payment_id"])
    decide(api, op, share, "VOID", 409, "PAYMENT_IN_PROGRESS")
    work(), work()
    [asked] = decide(api, op, share, "VOID")["refunds"]
    assert asked["payment_id"] != old["payment_id"] and asked["amount_krw"] == 6000
    work()
    assert charges(api, share) == 0


@pytest.mark.parametrize("token", ["fake-timeout", "fake-ok"])
def test_void_waits_for_an_unknown_payment(api, ride, operator, token):  # noqa: F811
    trip, op = ride(), operator("ADMIN")
    paid = pay(api, trip, "민지", token)
    if token == "fake-ok":
        api.sql(
            "update payments set status = 'PENDING' where payment_id = %s",
            paid["payment_id"],
        )
    report(api, trip, "민지", hold=True)
    decide(api, op, paid["share_id"], "VOID", 409, "PAYMENT_IN_PROGRESS")
    assert state(api, paid["share_id"])[2]


def test_permissions_audit_and_missing_share(api, ride, operator):  # noqa: F811
    trip, op = ride(), operator("ADMIN")
    share = receipt(api, trip, "민지")["share_id"]
    case_id = report(api, trip, "민지", hold=True)
    support = operator("CUSTOMER_SUPPORT")
    decide(api, support, share, "VOID", 403, "PERMISSION_DENIED")
    decide(api, op, "shr_none", "VOID", 404, "ORDER_SHARE_NOT_FOUND")
    decide(api, op, share, "MAYBE", 400, "INVALID_REQUEST")
    order_id = receipt(api, trip, "민지")["order_id"]
    path = f"/admin/orders/{order_id}"
    [shown] = api("GET", path, op["access_token"])["shares"]
    assert shown["non_boarding_case_id"] == case_id
    decide(api, op, share, "VOID")
    assert api.sql(
        "select action, reason, before->>'case_id', after->>'status' from audit_logs"
        " where target_key = %s",
        share,
    ) == [("BILLING_VOID", "운행 기록 확인", case_id, "VOIDED")]


def test_charge_settles_shares_covered_by_benefits(api, ride_with, operator):  # noqa: F811
    trip = ride_with(
        {"가": (0, 9000)},
        parties=[{"가": 1}, {"나": 1}],
        fares=(9000,),
        is_interrupted=True,
    )
    share = receipt(api, trip, "가")["share_id"]
    assert decide(api, operator("ADMIN"), share, "CHARGE")["status"] == "PAID"
    assert state(api, share) == ("PAID", "BILLED", False, None, 0, "BILLED")
    assert get_wallet(api, trip.people["가"].member) == (0, ["USED"])


def test_shared_ride_stays_held_with_the_real_provider(  # noqa: F811
    api,
    ride,  # noqa: F811
    operator,  # noqa: F811
    monkeypatch,
):
    from payments import pg

    trip, op = ride(), operator("ADMIN")
    api.sql(
        "update calls set mode = 'EXTERNAL_POOL' where call_id in (select call_id from"
        " trip_parties where trip_id = %s)",
        trip.id,
    )
    share = receipt(api, trip, "민지")["share_id"]
    report(api, trip, "민지", hold=True)
    monkeypatch.setattr(pg, "FAKE", False)
    decide(api, op, share, "CHARGE", 409, "BILLING_NOT_READY")
    assert state(api, share)[2]
    assert decide(api, op, share, "VOID")["status"] == "VOIDED"


def test_void_after_interrupted_ride_was_charged(api, ride, work, operator):  # noqa: F811
    trip, op = ride(is_interrupted=True), operator("ADMIN")
    share = receipt(api, trip, "지호")["share_id"]
    decide(api, op, share, "CHARGE")
    paid = pay(api, trip, "지호")
    order_id = receipt(api, trip, "지호")["order_id"]
    order = api("GET", f"/admin/orders/{order_id}", op["access_token"])
    shown = {s["share_id"]: s["is_interrupted"] for s in order["shares"]}
    assert shown[share] is True
    [asked] = decide(api, op, share, "VOID")["refunds"]
    assert (asked["payment_id"], asked["amount_krw"]) == (paid["payment_id"], 10000)
    work()
    assert charges(api, share) == 0


def test_void_needs_a_reason_from_the_ride(api, ride, operator):  # noqa: F811
    trip, op = ride(is_interrupted=True), operator("ADMIN")
    share = receipt(api, trip, "민지")["share_id"]
    pay(api, trip, "민지")
    decide(api, op, share, "VOID", 409, "BILLING_NOT_HELD")
