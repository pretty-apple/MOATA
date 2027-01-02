"""일행 주문, 이중 결제 신고, 혜택 이력과 쿠폰, 운영자 거래 조회와 재확인."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from test_boarding import key
from test_drivers import operator  # noqa: F401
from test_payments import (  # noqa: F401
    card,
    charges,
    fake_pg,
    give,
    my_order,
    pay,
    receipt,
    refund,
    party_fares,
    ride,
    save_quote,
    together,
    work,
)

from tools import payments_demo
from tools.payments_demo import make_trip

SOLO = {"parties": [{"가": 1}], "fares": (9000,)}


@pytest.fixture
def admin(operator):  # noqa: F811
    return operator("ADMIN")


def report(api, trip, who, payment, status=202, error=None, headers=None, **body):
    """현장에서도 냈다는 신고."""
    at = datetime.now(timezone.utc) - timedelta(minutes=5)
    return api(
        "POST",
        f"/customer/payments/{payment}/corrections",
        trip.token[who],
        status,
        error,
        headers=headers or key(),
        json={
            "on_site_paid_at": at.isoformat(),
            "on_site_amount_krw": 6000,
            **body,
        },
    )


def get_task(api, trip, who, task, status=200, error=None):
    path = f"/customer/payment-tasks/{task}"
    return api("GET", path, trip.token[who], status, error)


def list_adjustments(api, trip, who, payment):
    path = f"/customer/payments/{payment}/adjustments"
    return [
        (i["kind"], i["amount_krw"], i["status"])
        for i in api("GET", path, trip.token[who])["items"]
    ]


def list_history(api, trip, who, **params):
    path = "/customer/me/benefits/history"
    return api("GET", path, trip.token[who], params=params)


def issue(api, trip, who, status=201, error=None, headers=None, code="FIRST_POOL"):
    return api(
        "POST",
        "/customer/me/coupons",
        trip.token[who],
        status,
        error,
        headers=headers or key(),
        json={"coupon_code": code},
    )


# --- 일행 주문 ---


def test_reserved_ride_adds_the_booking_fee(api, work):  # noqa: F811
    """예약한 운행은 예약료 2,000원이 분담금에 들어가고, 상한에는 걸리지 않는다."""
    trip = make_trip(api.conn, [{"가": 1}], (9000,), (8000,))
    api.sql(
        "update calls set mode = 'SOLO', scheduled_at = now() where call_id in (select"
        " call_id from trip_parties where trip_id = %s)",
        trip.id,
    )
    work()
    assert api.sql(
        "select amount, effective_amount, booking_fee, final_fare, base_fare,"
        " (basis->>'before_cap')::int, (select sum(base_amount + remainder_won)::int"
        " from segment_shares where share_id = s.share_id) from order_shares s join"
        " orders using (order_id) where ride_id = %s",
        trip.people["가"].ride,
    ) == [(10000, 10000, 2000, 10000, 11000, 11000, 9000)]


QUOTED = {"가": 3783, "나": 3783, "다": 10064}


def quoted_trip(api, shares=QUOTED, **kw):
    """제안에서 가와 나의 일행은 7,566원, 다의 일행은 10,064원을 봤다."""
    trip = make_trip(
        api.conn, [{"가": 1, "나": 1}, {"다": 2}], (10600, 4000), **kw
    )
    calls = list(dict.fromkeys(p.call for p in trip.people.values()))
    who = dict(
        api.sql(
            "select ride_id, participant_id from trip_passengers where ride_id ="
            " any(%s)",
            [p.ride for p in trip.people.values()],
        )
    )
    parties = [
        {
            "call_id": call,
            "solo_estimate_krw": solo,
            "shares": [
                {"participant_id": who[p.ride], "estimate_krw": shares[n]}
                for n, p in trip.people.items()
                if p.call == call and n in shares
            ],
        }
        for call, solo in zip(calls, (10600, 14100))
    ]
    quote = {"quote_id": uuid.uuid4().hex, "pool_fee_krw": 3030, "parties": parties}
    save_quote(api, trip, quote)
    return trip


def fee_records(api, trip):
    names = {p.ride: n for n, p in trip.people.items()}
    return {
        names[ride]: won
        for ride, *won in api.sql(
            "select ride_id, amount, effective_amount, booking_fee,"
            " (basis->>'before_cap')::int, (select sum(base_amount +"
            " remainder_won)::int from segment_shares where share_id = s.share_id)"
            " from order_shares s join orders using (order_id) join trip_parties"
            " using (trip_party_id) where trip_id = %s",
            trip.id,
        )
    }


def order_totals(api, trip):
    return api.sql(
        "select base_fare, final_fare from orders join trip_parties p using"
        " (trip_party_id) join calls using (call_id) where p.trip_id = %s order by"
        " requested_at",
        trip.id,
    )


def check_segments(api, trip):
    """구간마다 몫의 합은 미터 금액이다."""
    sums = api.sql(
        "select meter_fare, sum(base_amount + remainder_won)::int from trip_segments"
        " join segment_shares using (segment_id) where trip_id = %s group by"
        " segment_id, meter_fare",
        trip.id,
    )
    assert sums and all(meter == won for meter, won in sums)


def test_pool_is_charged_as_quoted(api, work, admin):  # noqa: F811
    """미터가 예상과 같으면 일행과 사람마다 제안에서 본 금액을 낸다."""
    trip = quoted_trip(api)
    fares = party_fares(api, trip)
    work()
    charged = {
        "가": [3783, 3783, 651, 3783, 3132],
        "나": [3783, 3783, 650, 3783, 3133],
        "다": [10064, 10064, 1729, 10064, 8335],
    }
    assert fee_records(api, trip) == charged
    assert order_totals(api, trip) == [(7566, 7566), (10064, 10064)]
    assert list(fares.values()) == [7566, 10064] and sum(fares.values()) == 17630
    check_segments(api, trip)
    work()
    assert fee_records(api, trip) == charged and len(order_totals(api, trip)) == 2
    order = api.sql(
        "select order_id from orders join trip_parties using (trip_party_id) where"
        " trip_id = %s and call_id = %s",
        trip.id,
        trip.people["다"].call,
    )[0][0]
    path = f"/admin/orders/{order}/fare-breakdown"
    whole = api("GET", path, admin["access_token"])
    assert [s["party_amount_krw"] for s in whole["segments"]] == [4335, 4000]
    assert (whole["subtotal_krw"], whole["booking_fee_krw"]) == (8335, 1729)
    assert (whole["cap_adjustment_krw"], whole["final_fare_krw"]) == (0, 10064)


def test_pool_stays_within_the_cap(api, work):  # noqa: F811
    trip = quoted_trip(api, caps=(8000, 9000))
    fares = party_fares(api, trip)
    work()
    assert order_totals(api, trip) == [(7566, 7566), (10064, 9000)]
    assert list(fares.values()) == [7566, 9000]
    assert fee_records(api, trip)["다"] == [9000, 9000, 1729, 10064, 8335]
    check_segments(api, trip)


def test_pool_member_who_did_not_ride_is_paid_by_the_party(api, work):  # noqa: F811
    trip = quoted_trip(api, absent=("나",))
    fares = party_fares(api, trip)
    work()
    records = fee_records(api, trip)
    assert {n: won[0] for n, won in records.items()} == {"가": 7566, "다": 10064}
    assert list(fares.values()) == [7566, 10064]
    check_segments(api, trip)


@pytest.mark.parametrize("case", ["중단", "1인 금액 없음", "일행끼리"])
def test_other_trips_are_split_by_segment(api, work, case):  # noqa: F811
    """제안과 견줄 수 없는 운행은 구간마다 탄 사람끼리 나눈다."""
    trip = quoted_trip(
        api,
        shares={"가": 3783, "나": 3783} if case == "1인 금액 없음" else QUOTED,
        is_interrupted=case == "중단",
    )
    if case == "일행끼리":
        api.sql(
            "update calls set mode = 'PARTY_ONLY' where call_id in (select call_id from"
            " trip_parties where trip_id = %s)",
            trip.id,
        )
    work()
    assert fee_records(api, trip) == {
        "가": [4185, 4185, 651, 4185, 3534],
        "나": [4183, 4183, 650, 4183, 3533],
        "다": [9262, 9262, 1729, 9262, 7533],
    }


def test_no_pool_fee_when_one_party_rode_alone(api, work):  # noqa: F811
    trip = quoted_trip(api, absent=("다",))
    api.sql(
        "update trip_segments set meter_fare = 0 where trip_id = %s and rider_count ="
        " 0",
        trip.id,
    )
    work()
    assert fee_records(api, trip) == {
        "가": [5300, 5300, 0, 5300, 5300],
        "나": [5300, 5300, 0, 5300, 5300],
    }


@pytest.mark.parametrize(
    "parties, mode, name",
    [
        ([{"가": 1}, {"나": 1}], "EXTERNAL_POOL", "동승 호출료"),
        ([{"가": 1, "나": 1}], "PARTY_ONLY", "예약료"),
    ],
)
def test_booking_fee_is_part_of_the_share(api, ride, parties, mode, name):  # noqa: F811
    """금액 담당이 호출료를 넣으면(분담금과 주문 금액에 포함) 근거와 영수증이 맞는다."""
    trip = ride(parties=parties, fares=(9000,), caps=(8000,))
    order, share = my_order(api, trip, "가"), receipt(api, trip, "가")["share_id"]
    api.sql(
        "update order_shares set booking_fee = 1500, amount = amount + 1500,"
        " effective_amount = effective_amount + 1500, basis = basis ||"
        " jsonb_build_object('before_cap', (basis->>'before_cap')::int + 1500) where"
        " share_id = %s",
        share,
    )
    api.sql(
        "update orders set base_fare = base_fare + 1500, final_fare = final_fare +"
        " 1500 where order_id = %s",
        order,
    )
    path, token = f"/customer/order-shares/{share}/breakdown", trip.token["가"]
    mine = api("GET", path, token)
    assert (mine["mode"], mine["booking_fee_krw"]) == (mode, 1500)
    assert mine["cap_adjustment_krw"] >= 0 and mine["payable_amount_krw"] == (
        mine["subtotal_krw"] + mine["booking_fee_krw"] - mine["cap_adjustment_krw"]
    )
    whole = api("GET", f"/customer/orders/{order}/fare-breakdown", token)
    assert whole["cap_adjustment_krw"] >= 0 and whole["final_fare_krw"] == (
        whole["subtotal_krw"] + whole["booking_fee_krw"] - whole["cap_adjustment_krw"]
    )
    paid = pay(api, trip, "가", seen=mine["payable_amount_krw"])
    text = api.client.get(
        f"/api/v1/customer/payments/{paid['payment_id']}/receipt?format=TXT",
        headers={"Authorization": f"Bearer {token}"},
    ).text
    assert f"{name}(분담금에 들어 있음): 1,500원" in text


def settle_with_real_pg(api, monkeypatch, trip):
    """진짜 결제사일 때처럼 정산하고 {사람: 보류했는지}와 첫 사람의 미납액을 준다."""
    from accounts.customer import unpaid_amount
    from core.db import db
    from fares.service import settle_trip
    from payments import pg

    monkeypatch.setattr(pg, "FAKE", False)

    async def settle():
        async with db.connection() as conn:
            await settle_trip(conn, trip.id)
            return await unpaid_amount(conn, trip.people["가"].member)

    unpaid = api.client.portal.call(settle)
    names = {p.ride: n for n, p in trip.people.items()}
    rows = api.sql(
        "select ride_id, billing_hold, settlement_status, s.status from order_shares s"
        " join trip_passengers using (ride_id) join trip_parties using (trip_party_id)"
        " where trip_id = %s",
        trip.id,
    )
    for _, is_held, settled, status in rows:
        assert (settled, status) == ("ESTIMATED" if is_held else "BILLED", "UNPAID")
    return {names[ride]: is_held for ride, is_held, *_ in rows}, unpaid


@pytest.mark.parametrize(
    "case, held, unpaid",
    [
        ("모두 탐", {"가": False, "나": False, "다": False}, 3783),
        ("일행 중 일부만", {"가": False, "다": False}, 7566),
        ("한 일행만", {"가": False, "나": False}, 5300),
        ("중단", {"가": False, "나": False, "다": True}, 4185),
        ("1인 금액 없음", {"가": True, "나": True, "다": True}, 0),
    ],
)
def test_real_pg_bills_the_quoted_pool(api, monkeypatch, case, held, unpaid):
    """승객이 본 견적대로 계산한 외부 동승만 진짜 돈을 청구한다."""
    absent = {"일행 중 일부만": ("나",), "한 일행만": ("다",)}.get(case, ())
    trip = quoted_trip(
        api,
        shares={"가": 3783, "나": 3783} if case == "1인 금액 없음" else QUOTED,
        absent=absent,
        is_interrupted=case == "중단",
    )
    if case == "한 일행만":
        api.sql(
            "update trip_segments set meter_fare = 0 where trip_id = %s and"
            " rider_count = 0",
            trip.id,
        )
    assert settle_with_real_pg(api, monkeypatch, trip) == (held, unpaid)


@pytest.mark.parametrize(
    "parties, is_held", [([{"가": 1}, {"나": 1}], True), ([{"가": 1, "나": 1}], False)]
)
def test_real_pg_holds_the_pool_without_a_quote(api, monkeypatch, parties, is_held):
    """견적 기록이 없으면 승객이 본 금액을 알 수 없다. 일행끼리 타기는 견적과 상관없다."""
    trip = make_trip(api.conn, parties=parties, fares=(9000,))
    # 보류한 금액은 미납이 아니라서 다음 호출을 막지 않는다
    assert settle_with_real_pg(api, monkeypatch, trip) == (
        {"가": is_held, "나": is_held},
        0 if is_held else 4500,
    )


def test_demo_trip_skips_used_phones(api, monkeypatch):
    """시연 운행이 뽑은 번호를 다른 기사나 회원이 이미 쓰면 새 번호로 만든다."""

    def phones(trip):
        return api.sql(
            "select d.phone, m.phone from drivers d, members m where driver_id = %s and"
            " member_id = %s",
            trip.driver,
            trip.people["가"].member,
        )[0]

    draw = payments_demo.new_phone
    driver, member = phones(make_trip(api.conn, **SOLO))
    drawn = [driver, draw(), member]
    monkeypatch.setattr(
        payments_demo, "new_phone", lambda: drawn.pop(0) if drawn else draw()
    )
    other_driver, other_member = phones(make_trip(api.conn, **SOLO))
    assert not drawn and other_driver != driver and other_member != member


def test_party_sees_its_order(api, ride, admin):  # noqa: F811
    trip = ride(
        parties=[{"가": 1, "나": 2}, {"다": 2}], fares=(9000, 6000), caps=(5000,)
    )
    order, token = my_order(api, trip, "가"), trip.token["가"]
    seen = api("GET", f"/customer/orders/{order}", token)
    assert seen == {
        "order_id": order,
        "trip_id": trip.id,
        "base_fare_krw": 9000,
        "agreed_cap_krw": 5000,
        "final_fare_krw": 5000,
        "service_support_krw": 4000,
        "status": "BILLED",
        "billed_at": seen["billed_at"],
    }
    # 9,000원은 셋이, 6,000원은 둘이 나눈다. 다른 일행의 몫은 나오지 않는다
    breakdown = api("GET", f"/customer/orders/{order}/fare-breakdown", token)
    assert breakdown == {
        "order_id": order,
        "policy_id": breakdown["policy_id"],
        "segments": [
            {
                "sequence": 1,
                "meter_fare_krw": 9000,
                "rider_count": 3,
                "party_amount_krw": 6000,
            },
            {
                "sequence": 2,
                "meter_fare_krw": 6000,
                "rider_count": 2,
                "party_amount_krw": 3000,
            },
        ],
        "subtotal_krw": 9000,
        "booking_fee_krw": 0,
        "cap_krw": 5000,
        "cap_adjustment_krw": 4000,
        "final_fare_krw": 5000,
    }
    path = f"/admin/orders/{order}/fare-breakdown"
    assert api("GET", path, admin["access_token"]) == breakdown
    path = "/admin/orders/none/fare-breakdown"
    api("GET", path, admin["access_token"], 404, "ORDER_NOT_FOUND")


@pytest.mark.parametrize("path", ["", "/fare-breakdown", "/shares"])
def test_other_party_cannot_see_the_order(api, ride, path):  # noqa: F811
    trip = ride()
    order = my_order(api, trip, "민지")
    stranger = trip.token["윤서"]
    api("GET", f"/customer/orders/{order}{path}", stranger, 403, "NOT_ORDER_MEMBER")
    api("GET", f"/customer/orders/none{path}", stranger, 404, "ORDER_NOT_FOUND")


def test_party_sees_who_paid_but_not_how(api, ride):  # noqa: F811
    trip = ride(parties=[{"가": 1, "나": 1, "다": 1, "라": 1}], fares=(12000,))
    pay(api, trip, "가")
    pay(api, trip, "나", "fake-timeout")
    pay(api, trip, "다", "fake-decline")
    order = my_order(api, trip, "가")
    shares = api("GET", f"/customer/orders/{order}/shares", trip.token["라"])
    assert shares["order_id"] == order
    assert [i["payment_state"] for i in shares["items"]] == [
        "PAID",
        "CHECKING",
        "RETRY_REQUIRED",
        "UNPAID",
    ]
    assert {tuple(i) for i in shares["items"]} == {
        ("participant_id", "display_name", "payment_state")
    }


# --- 이중 결제 신고 ---


def test_report_waits_for_a_person(api, ride, work):  # noqa: F811
    trip = ride()
    payment = pay(api, trip, "민지")["payment_id"]
    same = key()
    task = report(api, trip, "민지", payment, headers=same, evidence_file_ids=["f1"])
    assert task == {
        "task_id": task["task_id"],
        "payment_id": payment,
        "kind": "DUPLICATE_CORRECTION",
        "status": "QUEUED",
        "amount_krw": 6000,
        "requested_at": task["requested_at"],
        "completed_at": None,
        "fail_reason": None,
        "case_id": task["case_id"],
    }
    # 다시 신고해도 문의와 작업은 하나다
    assert report(api, trip, "민지", payment)["task_id"] == task["task_id"]
    work(), work()
    assert get_task(api, trip, "민지", task["task_id"])["status"] == "QUEUED"
    assert charges(api, receipt(api, trip, "민지")["share_id"]) == 6000
    assert list_adjustments(api, trip, "민지", payment) == []
    kind, category, original, share = api.sql(
        "select kind, category, original, share_id from cases join case_links using"
        " (case_id) where case_id = %s",
        task["case_id"],
    )[0]
    assert (kind, category) == ("INQUIRY", "FARE")
    assert "6,000원" in original and payment in original
    assert share == receipt(api, trip, "민지")["share_id"]
    # 확인하는 동안 카드를 바꾸면 어느 승인을 취소할지 알 수 없다
    api(
        "POST",
        f"/customer/payments/{payment}/card-changes",
        trip.token["민지"],
        409,
        "PAYMENT_CHECKING",
        headers=key(),
        json={"new_method_id": card(api, trip, "민지")},
    )


def test_reports_at_once_make_one_task(api, ride):  # noqa: F811
    trip = ride()
    payment = pay(api, trip, "민지")["payment_id"]
    tasks = together(*[lambda: report(api, trip, "민지", payment)] * 4)
    assert len({t["task_id"] for t in tasks}) == len({t["case_id"] for t in tasks}) == 1


def test_confirmed_report_cancels_only_the_app_payment(
    api,
    ride,  # noqa: F811
    work,  # noqa: F811
    admin,
):
    trip = ride()
    give(api, trip.people["민지"].member, point=1000)
    payment = pay(api, trip, "민지", point_krw=1000)["payment_id"]
    task = report(api, trip, "민지", payment)
    assert task["amount_krw"] == 5000
    refund(api, admin, payment, 5000, case_id=task["case_id"])
    work()
    done = get_task(api, trip, "민지", task["task_id"])
    assert (done["status"], done["fail_reason"]) == ("SUCCEEDED", None)
    assert done["completed_at"]
    assert charges(api, receipt(api, trip, "민지")["share_id"]) == 0
    # 운임은 현장에서 냈으므로 포인트는 돌려주지 않는다
    assert list_adjustments(api, trip, "민지", payment) == [
        ("REFUND", 5000, "SUCCEEDED")
    ]
    assert list_history(api, trip, "민지")["items"][0]["action"] == "USE"
    report(api, trip, "민지", payment)  # 끝난 신고를 그대로 준다
    assert len(list_adjustments(api, trip, "민지", payment)) == 1


def test_wrong_report_is_closed_with_the_case(api, ride, work):  # noqa: F811
    trip = ride()
    payment = pay(api, trip, "민지")["payment_id"]
    task = report(api, trip, "민지", payment)
    api.sql("update cases set status = 'RESOLVED' where case_id = %s", task["case_id"])
    work()
    done = get_task(api, trip, "민지", task["task_id"])
    assert (done["status"], done["fail_reason"]) == (
        "FAILED",
        "확인 결과 중복 결제가 아닙니다",
    )
    assert charges(api, receipt(api, trip, "민지")["share_id"]) == 6000
    assert report(api, trip, "민지", payment)["task_id"] != task["task_id"]


def test_failed_refund_keeps_the_report_open(api, ride, work, admin):  # noqa: F811
    trip = ride()
    payment = pay(api, trip, "민지", "fake-cancel-decline")["payment_id"]
    task = report(api, trip, "민지", payment)
    refund(api, admin, payment, 6000, case_id=task["case_id"])
    work()
    assert get_task(api, trip, "민지", task["task_id"])["status"] == "QUEUED"


def test_report_is_refused(api, ride):  # noqa: F811
    trip = ride()
    failed = pay(api, trip, "민지", "fake-decline")["payment_id"]
    report(api, trip, "민지", failed, 409, "PAYMENT_NOT_APPROVED")
    payment = pay(api, trip, "민지")["payment_id"]
    report(api, trip, "윤서", payment, 403, "NOT_PAYMENT_OWNER")
    report(api, trip, "민지", "none", 404, "PAYMENT_NOT_FOUND")
    later = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    for wrong in (
        {"on_site_paid_at": later},
        {"on_site_paid_at": "2026-12-28T10:00:00"},  # 시간대가 없다
        {"on_site_amount_krw": 0},
        {"evidence_file_ids": ["f"] * 6},
    ):
        report(api, trip, "민지", payment, 400, "INVALID_REQUEST", **wrong)
    assert api.sql(
        "select count(*)::int from payment_tasks where payment_id = %s", payment
    ) == [(0,)]


def test_task_is_only_for_the_payer(api, ride, admin):  # noqa: F811
    trip = ride()
    payment = pay(api, trip, "민지")["payment_id"]
    task = refund(api, admin, payment, 1000)["task_id"]
    seen = get_task(api, trip, "민지", task)
    assert seen == {
        "task_id": task,
        "payment_id": payment,
        "kind": "REFUND",
        "status": "QUEUED",
        "amount_krw": 1000,
        "requested_at": seen["requested_at"],
        "completed_at": None,
        "fail_reason": None,
    }
    get_task(api, trip, "윤서", task, 403, "NOT_PAYMENT_OWNER")
    get_task(api, trip, "민지", "none", 404, "PAYMENT_TASK_NOT_FOUND")
    path = f"/customer/payments/{payment}/adjustments"
    api("GET", path, trip.token["윤서"], 403, "NOT_PAYMENT_OWNER")
    path = "/customer/payments/none/adjustments"
    api("GET", path, trip.token["민지"], 404, "PAYMENT_NOT_FOUND")


# --- 혜택 ---


def test_full_refund_gives_benefits_back(api, ride, work, admin):  # noqa: F811
    trip = ride()
    coupon = give(api, trip.people["민지"].member, point=1000, coupon=2000)
    payment = pay(api, trip, "민지", coupon_id=coupon, point_krw=1000)["payment_id"]

    def wallet():
        mine = api("GET", "/customer/me/benefits", trip.token["민지"])
        return mine["point_balance"], mine["coupons"][0]["status"]

    refund(api, admin, payment, 1000)
    work()
    assert wallet() == (0, "USED")  # 일부만 환불하면 그대로다
    refund(api, admin, payment, 2000)
    work(), work()
    assert wallet() == (1000, "AVAILABLE")
    assert list_adjustments(api, trip, "민지", payment) == [
        ("REFUND", 1000, "SUCCEEDED"),
        ("REFUND", 2000, "SUCCEEDED"),
        ("POINT_RESTORE", 1000, "SUCCEEDED"),
        ("COUPON_RESTORE", 2000, "SUCCEEDED"),
    ]


def test_refund_after_a_failed_report_gives_benefits_back(api, ride, work, admin):  # noqa: F811
    trip = ride()
    give(api, trip.people["민지"].member, point=1000)
    payment = pay(api, trip, "민지", "fake-cancel-decline", point_krw=1000)["payment_id"]
    task = report(api, trip, "민지", payment)
    refund(api, admin, payment, 5000, case_id=task["case_id"])
    work()
    api.sql("update cases set status = 'RESOLVED' where case_id = %s", task["case_id"])
    work()
    assert get_task(api, trip, "민지", task["task_id"])["status"] == "FAILED"
    api.sql(
        "update payments set pg_ref = 'fake-ok_' || payment_id where payment_id = %s",
        payment,
    )
    refund(api, admin, payment, 5000)
    work()
    mine = api("GET", "/customer/me/benefits", trip.token["민지"])
    assert mine["point_balance"] == 1000


def test_card_change_does_not_give_benefits_back(api, ride, work):  # noqa: F811
    trip = ride()
    give(api, trip.people["민지"].member, point=1000)
    payment = pay(api, trip, "민지", point_krw=1000)["payment_id"]
    task = api(
        "POST",
        f"/customer/payments/{payment}/card-changes",
        trip.token["민지"],
        202,
        headers=key(),
        json={"new_method_id": card(api, trip, "민지")},
    )
    work()
    assert get_task(api, trip, "민지", task["task_id"])["status"] == "SUCCEEDED"
    assert list_adjustments(api, trip, "민지", payment) == [
        ("CARD_CHANGE", 5000, "SUCCEEDED")
    ]
    mine = api("GET", "/customer/me/benefits", trip.token["민지"])
    assert mine["point_balance"] == 0


def test_receipt_lists_what_i_asked_for(api, ride, work, admin):  # noqa: F811
    """앱은 여기서 카드 변경과 신고의 결과 화면을 찾는다. 남이 만든 작업은 뺀다."""
    trip = ride()
    # 결제사가 두 번 승인해 서버가 스스로 취소하는 작업과 운영자의 환불은 내 요청이 아니다
    payment = pay(api, trip, "민지", "fake-duplicate")["payment_id"]
    api("GET", f"/customer/payments/{payment}", trip.token["민지"])
    work()
    assert receipt(api, trip, "민지")["tasks"] == []
    asked = report(api, trip, "민지", payment)
    [seen] = receipt(api, trip, "민지")["tasks"]
    assert seen == {
        "task_id": asked["task_id"],
        "kind": "DUPLICATE_CORRECTION",
        "status": "QUEUED",
        "requested_at": asked["requested_at"],
    }
    api.sql("update cases set status = 'RESOLVED' where case_id = %s", asked["case_id"])
    work()
    changed = api(
        "POST",
        f"/customer/payments/{payment}/card-changes",
        trip.token["민지"],
        202,
        headers=key(),
        json={"new_method_id": card(api, trip, "민지")},
    )
    work()
    after = receipt(api, trip, "민지")
    assert [(t["task_id"], t["status"]) for t in after["tasks"]] == [
        (asked["task_id"], "FAILED"),
        (changed["task_id"], "SUCCEEDED"),
    ]
    # 바꾼 뒤에는 새 결제에만 돈이 남는다. 앱은 이것으로 지금 유효한 결제를 고른다
    assert [
        (p["previous_payment_id"], p["refundable_krw"]) for p in after["payments"]
    ] == [(None, 0), (payment, 6000)]
    refund(api, admin, after["payments"][1]["payment_id"], 1000)
    assert len(receipt(api, trip, "민지")["tasks"]) == 2
    assert receipt(api, trip, "윤서")["tasks"] == []


def test_history_is_newest_first(api, ride):  # noqa: F811
    trip = ride()
    give(api, trip.people["민지"].member, point=1000)
    pay(api, trip, "민지", point_krw=1000)
    pages = [list_history(api, trip, "민지", page=n, size=2) for n in (1, 2)]
    assert [(p["page"], p["size"], p["total_count"]) for p in pages] == [
        (1, 2, 3),
        (2, 2, 3),
    ]
    items = pages[0]["items"] + pages[1]["items"]
    assert [(i["kind"], i["action"], i["amount"]) for i in items] == [
        ("POINT", "USE", -1000),
        ("POINT", "RESERVE", -1000),
        ("POINT", "ISSUE", 1000),
    ]
    share = receipt(api, trip, "민지")["share_id"]
    assert [i["share_id"] for i in items] == [share, share, None]
    assert list_history(api, trip, "윤서")["items"] == []


def test_first_pool_coupon_is_given_once(api, ride):  # noqa: F811
    trip, same = ride(**SOLO), key()
    coupon = issue(api, trip, "가", headers=same)
    assert coupon == {
        "coupon_id": coupon["coupon_id"],
        "name": "첫 같이 타기 쿠폰",
        "amount_krw": 2000,
        "status": "AVAILABLE",
        "expires_at": coupon["expires_at"],
    }
    assert issue(api, trip, "가", headers=same) == coupon
    issue(api, trip, "가", 409, "COUPON_ALREADY_ISSUED")
    issue(api, trip, "가", 400, "INVALID_REQUEST", code="ANY")
    [entry] = list_history(api, trip, "가")["items"]
    assert (entry["kind"], entry["action"], entry["amount"]) == (
        "COUPON",
        "ISSUE",
        2000,
    )
    # 혼자 탄 운행에는 쓸 수 없다
    pay(
        api,
        trip,
        "가",
        status=409,
        error="COUPON_NOT_AVAILABLE",
        coupon_id=coupon["coupon_id"],
    )


def test_coupons_at_once_are_one(api, ride):  # noqa: F811
    trip = ride(**SOLO)
    member = trip.people["가"].member

    def ask():
        return api.client.post(
            "/api/v1/customer/me/coupons",
            headers={"Authorization": f"Bearer {trip.token['가']}", **key()},
            json={"coupon_code": "FIRST_POOL"},
        ).status_code

    assert sorted(together(*[ask] * 4)) == [201, 409, 409, 409]
    count = "select count(*)::int from coupons where member_id = %s"
    assert api.sql(count, member) == [(1,)]


def test_coupon_is_for_the_first_shared_ride(api, ride):  # noqa: F811
    trip = ride()
    issue(api, trip, "민지", 422, "COUPON_NOT_ELIGIBLE")  # 이미 같이 탔다
    # 타기 전에 받아 둔 쿠폰은 같이 탄 운행에 쓴다
    coupon = api.sql(
        "insert into coupons (member_id, coupon_code, name, amount, condition,"
        " expires_at) values (%s, 'FIRST_POOL', '첫 같이 타기 쿠폰', 2000,"
        " 'POOL_ONLY', now() + interval '1 day') returning coupon_id",
        trip.people["민지"].member,
    )[0][0]
    assert pay(api, trip, "민지", coupon_id=coupon)["amount_krw"] == 4000


@pytest.mark.parametrize(
    "now, end",
    [
        ("2026-12-27T15:00:00", "2027-01-31T23:59:59"),
        ("2027-01-31T23:59:59", "2027-02-28T23:59:59"),
        ("2027-07-01T00:00:00", "2027-08-31T23:59:59"),
        ("2027-02-10T09:00:00", "2027-03-31T23:59:59"),
    ],
)
def test_coupon_ends_with_the_next_month(now, end):
    from payments.benefits import _get_next_month_end

    assert _get_next_month_end(datetime.fromisoformat(now)).isoformat() == end


# --- 운영자 ---


def test_operator_rechecks_an_unknown_payment(api, ride, work, admin):  # noqa: F811
    trip, token = ride(), admin["access_token"]
    payment = pay(api, trip, "민지", "fake-timeout")["payment_id"]
    path, same = f"/admin/payments/{payment}/rechecks", key()
    body = {"reason": "승객 문의"}
    task = api("POST", path, token, 202, headers=same, json=body)
    assert task == {
        "task_id": task["task_id"],
        "payment_id": payment,
        "kind": "RECHECK",
        "amount_krw": None,
        "status": "QUEUED",
        "requested_by_type": "OPERATOR",
        "operator_id": admin["operator_id"],
        "queued_at": task["queued_at"],
        "completed_at": None,
        "fail_reason": None,
    }
    assert api("POST", path, token, 202, headers=same, json=body) == task
    work()
    done = api("GET", f"/admin/payment-tasks/{task['task_id']}", token)
    assert (done["status"], done["kind"]) == ("SUCCEEDED", "RECHECK")
    share = receipt(api, trip, "민지")
    assert (share["status"], charges(api, share["share_id"])) == ("PAID", 6000)
    error = "RECHECK_NOT_REQUIRED"
    api("POST", path, token, 409, error, headers=key(), json=body)
    assert api.sql(
        "select reason from audit_logs where action = 'PAYMENT_RECHECK' and"
        " target_key = %s",
        payment,
    ) == [("승객 문의",)]


def test_recheck_and_tasks_need_permission(api, ride, operator, admin):  # noqa: F811
    trip = ride()
    payment = pay(api, trip, "민지", "fake-timeout")["payment_id"]
    path, body = f"/admin/payments/{payment}/rechecks", {"reason": "확인"}
    support = operator("CUSTOMER_SUPPORT")["access_token"]
    reviewer = operator("DRIVER_REVIEWER")["access_token"]
    denied, token = "PERMISSION_DENIED", admin["access_token"]
    api("POST", path, support, 403, denied, headers=key(), json=body)
    for wrong in ({}, {**body, "case_id": "none"}):
        api("POST", path, token, 400, "INVALID_REQUEST", headers=key(), json=wrong)
    missing = "/admin/payments/none/rechecks"
    api("POST", missing, token, 404, "PAYMENT_NOT_FOUND", headers=key(), json=body)
    api("GET", "/admin/payment-tasks/none", token, 404, "PAYMENT_TASK_NOT_FOUND")
    api("GET", "/admin/transactions/none", token, 404, "TRANSACTION_NOT_FOUND")
    for page in (
        "transactions",
        "transactions/x",
        "payment-tasks/x",
        "orders/x/fare-breakdown",
    ):
        api("GET", f"/admin/{page}", reviewer, 403, denied)


def test_operator_finds_transactions(api, ride, work, admin):  # noqa: F811
    trip, token = ride(), admin["access_token"]
    payment = pay(api, trip, "민지", "fake-cancel-decline")["payment_id"]
    refund(api, admin, payment, 1000)
    work()
    order = my_order(api, trip, "민지")

    def search(**params):
        found = api("GET", "/admin/transactions", token, params=params)
        assert found["total_count"] >= len(found["items"])
        return found["items"]

    refused, approved = search(order_id=order)  # 최신순
    assert approved == {
        "transaction_id": approved["transaction_id"],
        "payment_id": payment,
        "order_id": order,
        "kind": "APPROVAL",
        "amount_krw": 6000,
        "status": "SUCCEEDED",
        "provider_ref": approved["provider_ref"],
        "occurred_at": approved["occurred_at"],
    }
    detail = api("GET", f"/admin/transactions/{refused['transaction_id']}", token)
    assert detail == {
        **refused,
        "fail_reason": "취소할 수 없는 거래입니다",
        "share_id": receipt(api, trip, "민지")["share_id"],
    }
    assert search(payment_id=payment, kind="APPROVAL") == [approved]
    assert search(payment_id=payment, status="FAILED") == [refused]
    since = approved["occurred_at"]
    assert search(payment_id=payment, to=since) == []
    assert len(search(**{"payment_id": payment, "from": since})) == 2
    assert search(order_id=uuid.uuid4().hex) == []
    api(
        "GET",
        "/admin/transactions",
        token,
        400,
        "INVALID_REQUEST",
        params={"kind": "REPLACE"},
    )
