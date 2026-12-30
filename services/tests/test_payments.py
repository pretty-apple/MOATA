"""정산, 결제, 재확인, 카드 변경, 환불을 실제 DB로 확인한다."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb
from test_boarding import key
from test_drivers import operator  # noqa: F401

from tools.payments_demo import make_trip


@pytest.fixture(autouse=True)
def fake_pg(no_fakes, monkeypatch):
    from fares import service as fares
    from payments import pg, service

    monkeypatch.setattr(fares, "EARLY_EXIT_FARE", False)
    monkeypatch.setattr(pg, "FAKE", True)
    monkeypatch.setattr(service, "GRACE_SECONDS", 60)


@pytest.fixture
def work(api):
    """워커가 하는 일을 한 바퀴."""
    import worker_payments
    from payments import service

    async def once():
        return await worker_payments.settle_waiting(), await service.run_tasks()

    return lambda: api.client.portal.call(once)


@pytest.fixture
def ride(api, work):
    def go(**kw):
        from core.auth import create_access_token

        trip = make_trip(api.conn, **kw)
        work()
        trip.token = {}
        for app, column, users in (
            ("customer", "member_id", {n: p.member for n, p in trip.people.items()}),
            ("driver", "driver_id", {"기사": trip.driver}),
        ):
            for name, user in users.items():
                session = api.sql(
                    f"insert into sessions ({column}, refresh_token_hash, expires_at)"
                    " values (%s, %s, %s) returning session_id",
                    user,
                    uuid.uuid4().hex,
                    datetime.now(timezone.utc) + timedelta(days=1),
                )[0][0]
                trip.token[name] = create_access_token(app, user, session)[0]
        return trip

    return go


def receipt(api, trip, who):
    return api("GET", f"/customer/trips/{trip.id}/receipt", trip.token[who])


def card(api, trip, who, token="fake-ok"):
    return api(
        "POST",
        "/customer/payment-methods",
        trip.token[who],
        201,
        headers=key(),
        json={"billing_auth_key": token},
    )["method_id"]


def pay(api, trip, who, token="fake-ok", status=201, error=None, headers=None, **body):
    mine = receipt(api, trip, who)
    coupon = (
        api.sql("select amount from coupons where coupon_id = %s", body["coupon_id"])[
            0
        ][0]
        if body.get("coupon_id")
        else 0
    )
    seen = max(max(mine["share_krw"] - coupon, 0) - body.get("point_krw", 0), 0)
    return api(
        "POST",
        f"/customer/order-shares/{mine['share_id']}/payments",
        trip.token[who],
        status,
        error,
        headers=headers or key(),
        json={
            "method_id": body.pop("method_id", None) or card(api, trip, who, token),
            "confirmed_amount_krw": body.pop("seen", seen),
            **body,
        },
    )


def refund(api, op, payment, amount, status=202, error=None, headers=None, **body):
    """남은 금액과 같으면 전액, 아니면 부분 환불."""
    order, share, left = api.sql(
        "select order_id, share_id, amount - (select coalesce(sum(amount), 0)::int from"
        " refunds where payment_id = p.payment_id and status not in ('REJECTED',"
        " 'FAILED')) from payments p where payment_id = %s",
        payment,
    )[0]
    return api(
        "POST",
        f"/admin/payments/{payment}/refunds",
        op["access_token"],
        status,
        error,
        headers=headers or key(),
        json={
            "type": "FULL" if amount == left else "PARTIAL",
            "amount_krw": amount,
            "order_id": order,
            "share_id": share,
            "reason": "고객 요청",
            **body,
        },
    )


def my_order(api, trip, who):
    return api.sql(
        "select order_id from order_shares where share_id = %s",
        receipt(api, trip, who)["share_id"],
    )[0][0]


def my_share(api, trip, who):
    return api(
        "GET", f"/customer/orders/{my_order(api, trip, who)}/shares/me", trip.token[who]
    )


def together(*jobs):
    with ThreadPoolExecutor(len(jobs)) as pool:
        return [f.result() for f in [pool.submit(job) for job in jobs]]


def charges(api, share):
    """결제사에서 승인되고 취소되지 않은 금액."""
    return api.sql(
        "select coalesce(sum(case when t.kind = 'APPROVAL' then t.amount else -t.amount"
        " end), 0)::int from transactions t join payments using (payment_id) where"
        " share_id = %s and t.status = 'SUCCEEDED'",
        share,
    )[0][0]


# --- 정산 ---


def test_settlement_matches_the_example(api, ride, work):
    trip = ride()
    assert [receipt(api, trip, n)["payable_krw"] for n in ("민지", "윤서", "지호")] == [
        6000,
        9000,
        10000,
    ]
    yunseo = receipt(api, trip, "윤서")
    assert [
        (s["fare_krw"], s["rider_count"], s["my_krw"]) for s in yunseo["segments"]
    ] == [(18000, 3, 6000), (6000, 2, 3000), (1000, 1, None)]
    assert yunseo["total_fare_krw"] == 25000 and yunseo["status"] == "UNPAID"
    work()  # 다시 돌아도 한 번만 정산한다
    assert api.sql(
        "select count(*)::int from orders join trip_parties using (trip_party_id) where"
        " trip_id = %s",
        trip.id,
    ) == [(3,)]
    wrong = api.sql(
        "select g.segment_id from trip_segments g join segment_shares s using"
        " (segment_id) where trip_id = %s group by g.segment_id having sum(base_amount"
        " + remainder_won) <> max(meter_fare)",
        trip.id,
    )
    assert wrong == []


def test_settling_twice_at_once_makes_one_order(api, ride):
    import worker_payments

    trip = make_trip(api.conn)
    together(*[lambda: api.client.portal.call(worker_payments.settle_waiting)] * 4)
    assert api.sql(
        "select count(*)::int from orders join trip_parties using (trip_party_id) where"
        " trip_id = %s",
        trip.id,
    ) == [(3,)]


def test_cap_absent_and_on_site(api, ride):
    trip = ride(
        parties=[{"가": 1, "나": 2}, {"다": 2}], fares=(9000, 6000), caps=(5000,)
    )
    # 3000:6000을 5000 안에서
    assert [receipt(api, trip, n)["payable_krw"] for n in "가나다"] == [
        1667,
        3333,
        6000,
    ]
    trip = ride(parties=[{"가": 1, "나": 1}], fares=(9001,), absent=("나",))
    assert receipt(api, trip, "가")["payable_krw"] == 9001
    api(
        "GET",
        f"/customer/trips/{trip.id}/receipt",
        trip.token["나"],
        404,
        "SHARE_NOT_FOUND",
    )
    trip = ride(parties=[{"가": 1}], fares=(9000,), payment_type="ON_SITE")
    pay(api, trip, "가", status=409, error="SHARE_ALREADY_PAID")


def test_interrupted_trip_holds_those_left_on_board(api, ride, work, operator):  # noqa: F811
    trip = ride(is_interrupted=True)
    mine = {n: receipt(api, trip, n) for n in trip.people}
    assert {
        n: (m["payable_krw"], m["is_billing_held"], m["status"])
        for n, m in mine.items()
    } == {
        "민지": (6000, False, "UNPAID"),
        "윤서": (9000, False, "UNPAID"),
        "지호": (10000, True, "UNPAID"),
    }
    pay(api, trip, "지호", status=409, error="BILLING_ON_HOLD")
    pay(api, trip, "민지")  # 먼저 내린 사람은 그대로 낸다
    assert [
        api("GET", "/customer/accounts/me", trip.token[n])["unpaid_amount_krw"]
        for n in ("윤서", "지호")
    ] == [9000, 0]
    assert (
        my_share(api, trip, "지호")["is_billing_held"],
        my_share(api, trip, "지호")["settlement_status"],
    ) == (True, "ESTIMATED")
    work()
    orders = api.sql(
        "select o.status, billed_at is null, s.settlement_status from orders o join"
        " order_shares s using (order_id) join trip_parties using (trip_party_id) where"
        " trip_id = %s order by base_fare",
        trip.id,
    )
    assert orders == [
        ("BILLED", False, "BILLED"),
        ("BILLED", False, "BILLED"),
        ("ESTIMATED", True, "ESTIMATED"),
    ]
    [item] = api("GET", "/driver/trips", trip.token["기사"])["items"]
    assert (item["status"], item["total_fare_krw"]) == ("INTERRUPTED", 25000)
    assert (
        api("GET", f"/driver/trips/{trip.id}/fares", trip.token["기사"])[
            "total_fare_krw"
        ]
        == 25000
    )


def test_hold_is_per_person(api, ride):
    # 가의 몫 4500, 나의 몫 10500
    trip = ride(
        parties=[{"가": 1, "나": 2}],
        fares=(9000, 6000),
        caps=(5000,),
        is_interrupted=True,
    )
    assert [
        (m["payable_krw"], m["is_billing_held"])
        for m in (receipt(api, trip, n) for n in "가나")
    ] == [(1500, False), (3500, True)]
    assert api.sql(
        "select status from orders join trip_parties using (trip_party_id) where"
        " trip_id = %s",
        trip.id,
    ) == [("BILLED",)]
    trip = ride(
        parties=[{"가": 1}], fares=(9000,), payment_type="ON_SITE", is_interrupted=True
    )
    # 기사에게 냈다고 보지 않는다
    assert (
        receipt(api, trip, "가")["status"],
        receipt(api, trip, "가")["is_billing_held"],
    ) == (
        "UNPAID",
        True,
    )
    trip = ride(parties=[{"가": 1}], fares=(0,), is_interrupted=True)
    assert (
        receipt(api, trip, "가")["status"],
        receipt(api, trip, "가")["is_billing_held"],
    ) == ("PAID", False)


def party_fares(api, trip):
    from core.db import db
    from fares import service

    async def ask():
        async with db.connection() as conn:
            return await service.calculate_party_fares(conn, trip.id)

    return api.client.portal.call(ask)


def test_party_fares_before_settlement(api, work):
    trip = make_trip(
        api.conn,
        parties=[{"가": 1, "나": 2}, {"다": 2}, {"라": 1}],
        fares=(9000, 6000),
        caps=(5000,),
        absent=("라",),
    )
    # 종료를 저장하는 중에 부른다
    api.sql(
        "update trips set status = 'IN_PROGRESS', ended_at = null where trip_id = %s",
        trip.id,
    )
    call = {n: p.call for n, p in trip.people.items()}
    fares = party_fares(api, trip)
    # 상한이 걸린 일행은 5000, 아무도 안 탄 일행은 없다
    assert fares == {
        call["가"]: 5000,
        call["다"]: 6000,
    }
    saved = (
        "select call_id, final_fare from orders join trip_parties using (trip_party_id)"
        " where trip_id = %s"
    )
    assert api.sql(saved, trip.id) == []
    api.sql(
        "update trips set status = 'COMPLETED', ended_at = now() where trip_id = %s",
        trip.id,
    )
    work()
    # 운행을 끝낼 때 보여 준 금액과 정산한 금액이 같다
    assert dict(api.sql(saved, trip.id)) == fares


def test_party_fares_is_empty_when_records_disagree(api):
    trip = make_trip(api.conn)
    api.sql(
        "update trip_segments set rider_count = 1 where trip_id = %s and sequence = 1",
        trip.id,
    )
    assert party_fares(api, trip) == {} == party_fares(api, SimpleNamespace(id="none"))
    api.sql("update trips set status = 'CANCELED' where trip_id = %s", trip.id)


def save_quote(api, trip, body):
    tag = body["quote_id"]
    api.sql(
        "insert into dispatch_jobs (job_id, request_body) values (%s, '{}')", tag
    )
    api.sql(
        "insert into dispatch_quotes (quote_request_id, job_id, candidate_id,"
        " basis, requested_at, quote_id, quote_body, received_at) values (%s, %s,"
        " 'S1', '{}', now(), %s, %s, now())",
        tag,
        tag,
        tag,
        Jsonb(body),
    )
    # 견적과 이어지는지만 보므로 승차 구역은 만들지 않는다
    with api.conn.transaction():
        api.conn.execute("set local session_replication_role = replica")
        api.conn.execute(
            "insert into dispatch_context (proposal_id, job_id, candidate_id,"
            " zone_id, held_at, secure_by, quote_id, quote_until, snapshot) select"
            " final_proposal_id, %s, 'S1', 'none', now(), now() + interval '1"
            " minute', %s, now() + interval '1 minute', '{}' from trips where"
            " trip_id = %s",
            (tag, tag, trip.id),
        )


def early_trip(api, estimate=6000, reason=None, **kw):
    """민지가 원래 하차 지점보다 먼저 내렸고 차는 그곳에 들르지 않았다.

    estimate는 견적에 적힌 민지의 예상액.
    """
    trip = make_trip(api.conn, fares=(12000, 12000, 1000), **kw)
    minji, tag = trip.people["민지"], uuid.uuid4().hex
    api.sql(
        "update trip_stops set sequence = sequence * 10 where trip_id = %s", trip.id
    )
    planned = api.sql(
        "insert into trip_stops (trip_id, sequence, kind, name, location) select"
        " trip_id, 25, 'DROPOFF', '원래 하차', location from trip_stops where trip_id ="
        " %s and sequence = 10 returning stop_id",
        trip.id,
    )[0][0]
    api.sql(
        "insert into trip_events (trip_id, ride_id, event_type, reason, actor) values"
        " (%s, %s, 'EARLY_ALIGHTED', %s, 'DRIVER')",
        trip.id,
        minji.ride,
        reason or planned,
    )
    if estimate is not None:
        who = dict(
            api.sql(
                "select ride_id, participant_id from trip_passengers where ride_id ="
                " any(%s)",
                [p.ride for p in trip.people.values()],
            )
        )
        body = {
            "quote_id": tag,
            "parties": [
                {
                    "call_id": p.call,
                    "shares": [
                        {
                            "participant_id": who[p.ride],
                            "estimate_krw": estimate if n == "민지" else 9999,
                        }
                    ],
                }
                for n, p in trip.people.items()
            ],
        }
        save_quote(api, trip, body)
    return trip


def shares_of(api, trip):
    names = {p.ride: n for n, p in trip.people.items()}
    return {
        names[r]: (won, basis.get("ridden_only"), held)
        for r, won, basis, held in api.sql(
            "select ride_id, s.amount, s.basis, s.billing_hold from order_shares s join"
            " orders using (order_id) join trip_parties using (trip_party_id) where"
            " trip_id = %s",
            trip.id,
        )
    }


RIDDEN = {
    "민지": (4000, None, False),
    "윤서": (10000, None, False),
    "지호": (11000, None, False),
}


def test_early_exit_pays_for_the_ride_until_the_team_decides(api, work):
    trip = early_trip(api)
    assert party_fares(api, trip) == {
        trip.people[n].call: won for n, (won, *_) in RIDDEN.items()
    }
    work()
    assert shares_of(api, trip) == RIDDEN
    # 꺼져 있으면 먼저 내린 기록은 읽지도 않는다
    wrong = early_trip(api, reason="없는 지점")
    work()
    assert shares_of(api, wrong) == RIDDEN


def test_early_exit_fare_when_turned_on(api, work, monkeypatch):
    from fares import service

    monkeypatch.setattr(service, "EARLY_EXIT_FARE", True)
    trip, plain = early_trip(api), make_trip(api.conn)
    fares = party_fares(api, trip)
    work()
    assert shares_of(api, trip) == {
        "민지": (6000, 4000, False),
        "윤서": (9000, 10000, False),
        "지호": (10000, 11000, False),
    }
    assert fares == {
        trip.people[n].call: won
        for n, won in (("민지", 6000), ("윤서", 9000), ("지호", 10000))
    }
    parts = api.sql(
        "select g.sequence, max(meter_fare), sum(base_amount + remainder_won)::int,"
        " count(*)::int from trip_segments g join segment_shares using (segment_id)"
        " where trip_id = %s group by g.sequence order by 1",
        trip.id,
    )
    # 민지는 내린 뒤의 2번 구간에서 2,000원을 더 낸다
    assert parts == [
        (1, 12000, 12000, 3),
        (2, 12000, 12000, 3),
        (3, 1000, 1000, 1),
    ]
    # 먼저 내린 사람이 없으면 그대로
    assert shares_of(api, plain) == {
        "민지": (6000, None, False),
        "윤서": (9000, None, False),
        "지호": (10000, None, False),
    }


def test_early_exit_falls_back_to_the_ride(api, work, monkeypatch, capsys):
    from fares import service

    monkeypatch.setattr(service, "EARLY_EXIT_FARE", True)
    unknown, stopped = (
        early_trip(api, estimate=None),
        early_trip(api, is_interrupted=True),
    )
    work()
    assert shares_of(api, unknown) == RIDDEN  # 견적이 없다
    # 중단된 운행. 보류는 끝까지 못 간 지호만
    assert shares_of(api, stopped) == {
        **RIDDEN,
        "지호": (11000, None, True),
    }
    wrong = early_trip(api, reason="없는 지점")
    capsys.readouterr()
    work()
    assert (
        party_fares(api, wrong) == {} == shares_of(api, wrong)
        and "먼저 내린 기록" in capsys.readouterr().out
    )
    api.sql("update trips set status = 'CANCELED' where trip_id = %s", wrong.id)


def test_wrong_record_is_left_for_people(api, work, capsys):
    trip = make_trip(api.conn)
    api.sql(
        "update trip_segments set rider_count = 1 where trip_id = %s and sequence = 1",
        trip.id,
    )
    good = make_trip(api.conn)
    work(), work()
    count = (
        "select count(*)::int from orders join trip_parties using (trip_party_id) where"
        " trip_id = %s"
    )
    # 한 건이 틀려도 다른 운행은 정산한다
    assert api.sql(count, trip.id) == [(0,)] and api.sql(count, good.id) == [(3,)]
    assert capsys.readouterr().out.count("정산하지 못함") == 1
    api.sql("update trips set status = 'CANCELED' where trip_id = %s", trip.id)


# --- 결제 ---


def test_failed_person_pays_again_alone(api, ride):
    trip = ride()
    assert pay(api, trip, "민지")["status"] == "APPROVED"
    failed = pay(api, trip, "윤서", "fake-decline")
    assert (failed["status"], failed["fail_reason"]) == (
        "FAILED",
        "한도를 초과했습니다",
    )
    assert (
        receipt(api, trip, "민지")["status"] == "PAID"
        and receipt(api, trip, "윤서")["status"] == "UNPAID"
    )
    again = pay(api, trip, "윤서")
    assert (again["status"], again["payment_type"], again["amount_krw"]) == (
        "APPROVED",
        "RETRY",
        9000,
    )
    pay(api, trip, "민지", status=409, error="SHARE_ALREADY_PAID")


def test_same_request_charges_once(api, ride):
    trip = ride()
    method, headers = card(api, trip, "민지"), key()
    share = receipt(api, trip, "민지")["share_id"]
    path, token = f"/customer/order-shares/{share}/payments", trip.token["민지"]
    together(
        *[
            lambda: api.client.post(
                "/api/v1" + path,
                headers={**headers, "Authorization": f"Bearer {token}"},
                json={"method_id": method, "confirmed_amount_krw": 6000},
            )
        ]
        * 6
    )
    assert (
        charges(api, share) == 6000 and len(receipt(api, trip, "민지")["payments"]) == 1
    )
    api(
        "POST",
        path,
        token,
        409,
        "IDEMPOTENCY_KEY_REUSED",
        headers=headers,
        json={"method_id": method, "point_krw": 1, "confirmed_amount_krw": 5999},
    )


def test_different_requests_at_once_charge_once(api, ride):
    trip = ride()
    method = card(api, trip, "지호")
    share = receipt(api, trip, "지호")["share_id"]

    def send():
        return api.client.post(
            f"/api/v1/customer/order-shares/{share}/payments",
            headers={**key(), "Authorization": f"Bearer {trip.token['지호']}"},
            json={"method_id": method, "confirmed_amount_krw": 10000},
        ).status_code

    assert sorted(together(*[send] * 6)) == [201, 409, 409, 409, 409, 409]
    assert charges(api, share) == 10000


def test_no_answer_is_not_a_failure(api, ride, work):
    trip = ride()
    first = pay(api, trip, "민지", "fake-timeout")
    assert first["status"] == "CHECKING"
    # 재결제를 누르면 먼저 물어보고, 이미 승인된 것을 안다
    pay(api, trip, "민지", status=409, error="SHARE_ALREADY_PAID")
    share = receipt(api, trip, "민지")["share_id"]
    assert charges(api, share) == 6000
    assert (
        api("GET", f"/customer/payments/{first['payment_id']}", trip.token["민지"])[
            "status"
        ]
        == "APPROVED"
    )
    assert api.sql(
        "select status from payment_tasks where payment_id = %s", first["payment_id"]
    ) == [("SUCCEEDED",)]
    second = pay(api, trip, "윤서", "fake-timeout")
    assert second["status"] == "CHECKING"
    # 결과를 볼 때도 결제사에 묻는다
    assert (
        api("GET", f"/customer/payments/{second['payment_id']}", trip.token["윤서"])[
            "status"
        ]
        == "APPROVED"
    )


def test_lost_request_fails_only_after_waiting(api, ride, work):
    trip = ride()
    first = pay(api, trip, "민지", "fake-lost")["payment_id"]
    work()
    # 늦게 승인될 수 있어 아직 기다린다
    pay(api, trip, "민지", status=409, error="PAYMENT_CHECKING")
    api.sql(
        "update payments set requested_at = now() - interval '2 minutes' where"
        " payment_id = %s",
        first,
    )
    work()
    assert (
        api("GET", f"/customer/payments/{first}", trip.token["민지"])["status"]
        == "FAILED"
    )
    assert pay(api, trip, "민지")["status"] == "APPROVED"


def test_crashed_request_is_found_by_the_worker(api, ride, work):
    trip = ride()
    paid = pay(api, trip, "민지", "fake-timeout")["payment_id"]
    # 저장만 하고 서버가 죽은 모습
    api.sql("delete from payment_tasks where payment_id = %s", paid)
    api.sql(
        "update payments set status = 'PENDING', requested_at = now() - interval '2"
        " minutes' where payment_id = %s",
        paid,
    )
    work()
    assert receipt(api, trip, "민지")["status"] == "PAID"


def test_double_approval_is_returned(api, ride, work):
    trip = ride()
    pay(api, trip, "민지", "fake-duplicate")
    share = receipt(api, trip, "민지")["share_id"]
    work(), work()
    assert (
        receipt(api, trip, "민지")["status"] == "PAID" and charges(api, share) == 6000
    )
    assert api.sql(
        "select count(*)::int from transactions join payments using (payment_id) where"
        " share_id = %s and kind = 'APPROVAL'",
        share,
    ) == [(2,)]


def test_late_approval_after_failure_is_returned(api, ride, work):
    from payments import service

    trip = ride()
    first = pay(api, trip, "민지", "fake-decline")["payment_id"]
    api.client.portal.call(service._finish_payment, first, [f"late_{uuid.uuid4().hex}"])
    work()
    share = receipt(api, trip, "민지")
    assert share["status"] == "UNPAID" and charges(api, share["share_id"]) == 0


def test_other_people_cannot_see_or_pay(api, ride):
    trip = ride()
    mine = pay(api, trip, "민지")
    other = trip.token["윤서"]
    api(
        "GET",
        f"/customer/payments/{mine['payment_id']}",
        other,
        403,
        "NOT_PAYMENT_OWNER",
    )
    api("GET", "/customer/payments/none", other, 404, "PAYMENT_NOT_FOUND")
    api(
        "GET",
        f"/customer/payments/{mine['payment_id']}/receipt",
        other,
        403,
        "NOT_PAYMENT_OWNER",
    )
    api(
        "GET",
        f"/customer/order-shares/{mine['share_id']}/breakdown",
        other,
        403,
        "NOT_SHARE_OWNER",
    )
    api(
        "GET",
        f"/customer/orders/{my_order(api, trip, '민지')}/shares/me",
        other,
        403,
        "NOT_ORDER_MEMBER",
    )
    api(
        "POST",
        f"/customer/order-shares/{mine['share_id']}/payments",
        other,
        403,
        "NOT_SHARE_OWNER",
        json={"method_id": "x", "confirmed_amount_krw": 6000},
        headers=key(),
    )
    api(
        "POST",
        "/customer/order-shares/none/payments",
        other,
        404,
        "ORDER_SHARE_NOT_FOUND",
        json={"method_id": "x", "confirmed_amount_krw": 6000},
        headers=key(),
    )
    api(
        "POST",
        f"/customer/payments/{mine['payment_id']}/card-changes",
        other,
        403,
        "NOT_PAYMENT_OWNER",
        json={"new_method_id": "x"},
        headers=key(),
    )
    share = receipt(api, trip, "윤서")["share_id"]
    api(
        "POST",
        f"/customer/order-shares/{share}/payments",
        other,
        404,
        "PAYMENT_METHOD_NOT_FOUND",
        json={"method_id": card(api, trip, "민지"), "confirmed_amount_krw": 9000},
        headers=key(),
    )


def test_payment_is_off_without_the_fake(api, ride, monkeypatch):
    from payments import pg

    trip = ride()
    method = card(api, trip, "민지")
    monkeypatch.setattr(pg, "FAKE", False)
    pay(api, trip, "민지", method_id=method, status=503, error="PAYMENT_UNAVAILABLE")


def test_cards(api, ride):
    trip = ride()
    token = trip.token["민지"]
    first, second = card(api, trip, "민지"), card(api, trip, "민지")
    api(
        "POST",
        "/customer/payment-methods",
        token,
        422,
        "CARD_REJECTED",
        headers=key(),
        json={"billing_auth_key": "4111111111111111"},
    )
    api("DELETE", f"/customer/payment-methods/{first}", token)
    [left] = api("GET", "/customer/payment-methods", token)["items"]
    assert left == {
        "method_id": second,
        "card_company": "가짜카드",
        "last_four": left["last_four"],
        "label": None,
        "is_default": True,
        "is_locked": False,
        "locked_reason": None,
    }
    path = "/customer/payment-methods"
    api("DELETE", f"{path}/{second}", token, 409, "LAST_CARD_NOT_DELETABLE")
    same = key()
    third, again = (
        api(
            "POST",
            path,
            token,
            201,
            headers=same,
            json={"billing_auth_key": "fake-ok", "label": "생활비", "is_default": True},
        )
        for _ in range(2)
    )
    # 같은 요청은 한 번만 등록한다
    assert third == again and third["label"] == "생활비" and third["is_default"]
    edited = api("PATCH", f"{path}/{second}", token, json={"is_default": True})
    assert edited["is_default"] and [
        c["is_default"] for c in api("GET", path, token)["items"]
    ] == [True, False]
    assert (
        api("PATCH", f"{path}/{third['method_id']}", token, json={"label": None})[
            "label"
        ]
        is None
    )
    api(
        "PATCH",
        f"{path}/{second}",
        trip.token["윤서"],
        404,
        "PAYMENT_METHOD_NOT_FOUND",
        json={"label": "남"},
    )


def test_card_in_use_or_unpaid_is_locked(api, ride):
    trip = ride()
    token, member = trip.token["민지"], trip.people["민지"].member
    first, _ = card(api, trip, "민지"), card(api, trip, "민지")
    # 신청할 때 고른 카드
    api.sql(
        "update party_members set method_id = %s where member_id = %s", first, member
    )

    def locked():
        return {
            c["method_id"]: c["locked_reason"]
            for c in api("GET", "/customer/payment-methods", token)["items"]
        }[first]

    assert locked() == "UNPAID"
    api("DELETE", f"/customer/payment-methods/{first}", token, 409, "CARD_LOCKED")
    api(
        "PATCH",
        f"/customer/payment-methods/{first}",
        token,
        409,
        "CARD_LOCKED",
        json={"label": "x"},
    )
    pay(api, trip, "민지", method_id=first)
    assert locked() is None
    call = api.sql(
        "select call_id from calls join party_members using (party_id) where member_id"
        " = %s",
        member,
    )[0][0]
    api.sql("update calls set status = 'CONFIRMED' where call_id = %s", call)
    assert locked() == "IN_USE"


def test_amount_must_be_what_the_passenger_saw(api, ride):
    trip = ride()
    pay(api, trip, "민지", status=409, error="PAYABLE_AMOUNT_CHANGED", seen=5000)
    assert receipt(api, trip, "민지")["payments"] == []
    api.sql(
        "update order_shares set billing_hold = true where share_id = %s",
        receipt(api, trip, "민지")["share_id"],
    )
    pay(api, trip, "민지", status=409, error="BILLING_ON_HOLD")


# --- 쿠폰과 포인트 ---


def give(api, member, point=0, coupon=0):
    if point:
        api.sql(
            "insert into benefit_entries (member_id, kind, action, amount, request_key)"
            " values (%s, 'POINT', 'ISSUE', %s, %s)",
            member,
            point,
            uuid.uuid4().hex,
        )
    if coupon:
        return api.sql(
            "insert into coupons (member_id, coupon_code, name, amount, condition,"
            " expires_at) values (%s, %s, '첫 이용', %s, '없음', now() + interval '1"
            " day') returning coupon_id",
            member,
            uuid.uuid4().hex,
            coupon,
        )[0][0]


def test_benefits_stay_reserved_when_payment_fails(api, ride):
    trip = ride()
    coupon = give(api, trip.people["윤서"].member, point=3000, coupon=2000)

    def wallet():
        return api("GET", "/customer/me/benefits", trip.token["윤서"])

    assert (
        pay(api, trip, "윤서", "fake-decline", coupon_id=coupon, point_krw=1000)[
            "amount_krw"
        ]
        == 6000
    )
    assert (
        wallet()["point_balance"],
        wallet()["usable_point_limit"],
        wallet()["coupons"][0]["status"],
    ) == (2000, 1000, "RESERVED")
    share = my_share(api, trip, "윤서")
    assert (
        share["effective_amount_krw"],
        share["coupon_discount_krw"],
        share["point_discount_krw"],
        share["payable_amount_krw"],
    ) == (9000, 2000, 1000, 6000)
    # 혜택을 빼고 다시 고른다
    assert (
        pay(api, trip, "윤서", "fake-decline", coupon_id=None, point_krw=0, seen=9000)[
            "amount_krw"
        ]
        == 9000
    )
    assert (
        wallet()["point_balance"],
        wallet()["coupons"][0]["status"],
        my_share(api, trip, "윤서")["payable_amount_krw"],
    ) == (3000, "AVAILABLE", 9000)
    pay(api, trip, "윤서", "fake-decline", coupon_id=coupon, point_krw=1000)
    # 고르지 않으면 잡아 둔 혜택을 그대로 쓴다
    assert pay(api, trip, "윤서", seen=6000)["amount_krw"] == 6000
    expired = give(api, trip.people["윤서"].member, coupon=500)
    api.sql("update coupons set expires_at = now() where coupon_id = %s", expired)
    assert (
        wallet()["point_balance"],
        {c["coupon_id"]: c["status"] for c in wallet()["coupons"]},
    ) == (2000, {coupon: "USED", expired: "EXPIRED"})
    mine = receipt(api, trip, "윤서")
    assert (mine["share_krw"], mine["discount_krw"], mine["payable_krw"]) == (
        9000,
        3000,
        6000,
    )
    assert sorted((b["kind"], b["amount_krw"]) for b in mine["benefits"]) == [
        ("COUPON", 2000),
        ("POINT", 1000),
    ]


def test_benefit_limits_and_free_ride(api, ride):
    trip = ride()
    coupon = give(api, trip.people["민지"].member, point=500, coupon=9000)
    pay(api, trip, "민지", status=409, error="POINT_NOT_ENOUGH", point_krw=501)
    pay(
        api,
        trip,
        "민지",
        status=409,
        error="POINT_EXCEEDS_AMOUNT",
        point_krw=1,
        coupon_id=coupon,
    )
    pay(api, trip, "윤서", status=409, error="COUPON_NOT_AVAILABLE", coupon_id=coupon)
    # 한 번에 1,000포인트까지
    pay(api, trip, "민지", status=400, error="INVALID_REQUEST", point_krw=1001, seen=0)
    share = receipt(api, trip, "민지")["share_id"]
    path, token = f"/customer/order-shares/{share}/payments", trip.token["민지"]
    # 낼 돈이 있으면 카드가 필요하다
    api(
        "POST",
        path,
        token,
        400,
        "INVALID_REQUEST",
        headers=key(),
        json={"confirmed_amount_krw": 6000},
    )
    same = key()
    free, again = (
        api(
            "POST",
            path,
            token,
            201,
            headers=same,
            json={"confirmed_amount_krw": 0, "coupon_id": coupon},
        )
        for _ in range(2)
    )
    assert free == again and (
        free["payment_id"],
        free["share_id"],
        free["status"],
        free["amount_krw"],
    ) == (None, share, "APPROVED", 0)
    assert receipt(api, trip, "민지")["status"] == "PAID" and api.sql(
        "select count(*)::int from payments where share_id = %s", share
    ) == [(0,)]


def test_points_are_not_spent_twice_at_once(api, ride):
    a, b = ride(), ride()
    member = a.people["민지"].member
    api.sql(
        "update party_members set member_id = %s where member_id = %s",
        member,
        b.people["민지"].member,
    )
    b.token["민지"] = a.token["민지"]
    give(api, member, point=1000)
    method, shares = (
        card(api, a, "민지"),
        [receipt(api, t, "민지")["share_id"] for t in (a, b)],
    )

    def send(share):
        return lambda: (
            api.client.post(
                f"/api/v1/customer/order-shares/{share}/payments",
                headers={**key(), "Authorization": f"Bearer {a.token['민지']}"},
                json={
                    "method_id": method,
                    "point_krw": 1000,
                    "confirmed_amount_krw": 5000,
                },
            ).status_code
        )

    assert sorted(together(*map(send, shares))) == [201, 409]
    assert api("GET", "/customer/me/benefits", a.token["민지"])["point_balance"] == 0


# --- 카드 변경과 환불 ---


def test_card_change_cancels_the_old_one_after_the_new(api, ride, work):
    trip = ride()
    old = pay(api, trip, "민지")
    path, token = (
        f"/customer/payments/{old['payment_id']}/card-changes",
        trip.token["민지"],
    )

    def change(token_name, *result, **kw):
        return api(
            "POST",
            path,
            token,
            *(result or (202,)),
            json={"new_method_id": card(api, trip, "민지", token_name)},
            headers=key(),
        )

    def tasks():
        return api.sql(
            "select status, fail_reason from payment_tasks where payment_id = %s order"
            " by queued_at",
            old["payment_id"],
        )

    asked = change("fake-decline")
    assert asked == {
        "task_id": asked["task_id"],
        "payment_id": old["payment_id"],
        "kind": "CARD_CHANGE",
        "status": "QUEUED",
        "amount_krw": 6000,
        "requested_at": asked["requested_at"],
        "completed_at": None,
        "fail_reason": None,
    }
    change("fake-ok", 409, "PAYMENT_CHECKING")  # 앞의 요청이 끝나야 한다
    work()
    assert tasks() == [("FAILED", "한도를 초과했습니다")]
    # 옛 결제가 남는다
    assert (
        receipt(api, trip, "민지")["status"] == "PAID"
        and charges(api, old["share_id"]) == 6000
    )
    api.sql(
        "update payment_methods set disabled_at = now() where method_id = %s",
        api.sql(
            "select evidence->>'new_method_id' from payment_tasks where task_id = %s",
            change("fake-ok")["task_id"],
        )[0][0],
    )
    work()
    # 접수한 뒤에 카드를 지웠다
    assert tasks()[1] == (
        "FAILED",
        "카드를 찾을 수 없습니다.",
    )
    change("fake-timeout")
    work(), work(), work()
    assert tasks()[2] == ("SUCCEEDED", None)
    first, _, new = receipt(api, trip, "민지")["payments"]
    assert (
        new["status"],
        new["payment_type"],
        new["amount_krw"],
        first["refunded_krw"],
        charges(api, old["share_id"]),
    ) == ("APPROVED", "REPLACEMENT", 6000, 6000, 6000)
    change("fake-ok", 409, "CARD_CHANGE_NOT_ALLOWED")  # 이미 바꾼 결제다


def undo_ride(api, ride):
    trip = ride()
    give(api, trip.people["민지"].member, point=1000)
    old = pay(api, trip, "민지", "fake-cancel-decline", point_krw=1000)
    return trip, old["payment_id"], old["share_id"]


def ask_card_change(api, trip, payment, *result, token="fake-ok"):
    return api(
        "POST",
        f"/customer/payments/{payment}/card-changes",
        trip.token["민지"],
        *(result or (202,)),
        json={"new_method_id": card(api, trip, "민지", token)},
        headers=key(),
    )


def get_points(api, trip):
    return api("GET", "/customer/me/benefits", trip.token["민지"])["point_balance"]


def get_replacement(api, share):
    return api.sql(
        "select payment_id from payments where share_id = %s and payment_type ="
        " 'REPLACEMENT'",
        share,
    )[0][0]


def test_card_change_is_undone_when_the_old_one_stays(api, ride, work, operator):  # noqa: F811
    trip, old, share = undo_ride(api, ride)
    ask_card_change(api, trip, old)
    work(), work(), work()
    new = get_replacement(api, share)
    assert charges(api, share) == 5000
    assert api.sql(
        "select kind, status from payment_tasks where payment_id = any(%s) order by"
        " queued_at",
        [old, new],
    ) == [("CARD_CHANGE", "FAILED"), ("DUPLICATE_CORRECTION", "SUCCEEDED")]
    assert [
        (p["status"], p["refunded_krw"]) for p in receipt(api, trip, "민지")["payments"]
    ] == [("APPROVED", 0), ("APPROVED", 5000)]
    assert receipt(api, trip, "민지")["status"] == "PAID"
    assert get_points(api, trip) == 0
    refund(api, operator("ADMIN"), new, 5000, 400, "INVALID_REQUEST", type="FULL")
    ask_card_change(api, trip, old, 409, "CARD_CHANGE_NOT_ALLOWED")


def test_benefits_wait_until_nothing_is_charged(api, ride, work, operator):  # noqa: F811
    trip, old, share = undo_ride(api, ride)
    ask_card_change(api, trip, old, token="fake-cancel-decline")
    work(), work(), work()
    new, op = get_replacement(api, share), operator("ADMIN")
    assert charges(api, share) == 10000
    api.sql(
        "update payments set pg_ref = 'fake-ok_' || payment_id where payment_id ="
        " any(%s)",
        [old, new],
    )
    refund(api, op, new, 5000)
    work()
    assert (charges(api, share), get_points(api, trip)) == (5000, 0)
    refund(api, op, old, 5000)
    work()
    assert (charges(api, share), get_points(api, trip)) == (0, 1000)


def test_new_card_is_busy_until_the_change_ends(api, ride, work, operator):  # noqa: F811
    trip, old, share = undo_ride(api, ride)
    api.sql(
        "update payments set pg_ref = 'fake-cancel-timeout_' || payment_id where"
        " payment_id = %s",
        old,
    )
    ask_card_change(api, trip, old)
    work()
    new, op = get_replacement(api, share), operator("ADMIN")
    refund(api, op, new, 5000, 409, "PAYMENT_IN_PROGRESS")
    ask_card_change(api, trip, new, 409, "PAYMENT_CHECKING")
    work()
    assert charges(api, share) == 5000
    refund(api, op, new, 5000)
    work()
    assert (charges(api, share), get_points(api, trip)) == (0, 1000)


def test_old_card_is_busy_until_the_new_one_is_canceled(api, ride, work, operator):  # noqa: F811
    trip, old, share = undo_ride(api, ride)
    ask_card_change(api, trip, old, token="fake-cancel-timeout")
    work(), work()
    op = operator("ADMIN")
    assert charges(api, share) == 10000
    refund(api, op, old, 5000, 409, "PAYMENT_IN_PROGRESS")
    work()
    assert charges(api, share) == 5000
    api.sql(
        "update payments set pg_ref = 'fake-ok_' || payment_id where payment_id = %s",
        old,
    )
    refund(api, op, old, 5000)
    work()
    assert (charges(api, share), get_points(api, trip)) == (0, 1000)


def test_late_approval_does_not_return_used_benefits(api, ride, work, monkeypatch):
    from payments import service

    trip = ride()
    monkeypatch.setattr(service, "GRACE_SECONDS", 0)
    lost = pay(api, trip, "민지", "fake-lost")
    work()
    assert receipt(api, trip, "민지")["payments"][0]["status"] == "FAILED"
    coupon = give(api, trip.people["민지"].member, coupon=6000)
    pay(api, trip, "민지", coupon_id=coupon)
    api.client.portal.call(
        service._finish_payment, lost["payment_id"], ["fake-ok_" + lost["payment_id"]]
    )
    work()
    assert charges(api, lost["share_id"]) == 0
    mine = api("GET", "/customer/me/benefits", trip.token["민지"])
    assert mine["coupons"][0]["status"] == "USED"


def test_one_bad_trip_does_not_stop_the_rest(api, ride, work, monkeypatch, operator):  # noqa: F811
    import worker_payments

    paid = ride()
    payment = pay(api, paid, "민지")["payment_id"]
    refund(api, operator("ADMIN"), payment, 6000)
    trips = [make_trip(api.conn) for _ in range(3)]
    settle = worker_payments.settle_trip

    async def fail_one(conn, trip_id):
        if trip_id == trips[1].id:
            await conn.execute("set local statement_timeout = 1")
            await conn.execute("select pg_sleep(1)")
        return await settle(conn, trip_id)

    def count_orders():
        return [
            api.sql(
                "select count(*)::int from orders join trip_parties using"
                " (trip_party_id) where trip_id = %s",
                trip.id,
            )[0][0]
            for trip in trips
        ]

    monkeypatch.setattr(worker_payments, "settle_trip", fail_one)
    work()
    assert count_orders() == [3, 0, 3]
    assert charges(api, receipt(api, paid, "민지")["share_id"]) == 0
    monkeypatch.setattr(worker_payments, "settle_trip", settle)
    work()
    assert count_orders() == [3, 3, 3]


def test_refunds_never_exceed_the_payment(api, ride, work, operator):  # noqa: F811
    trip, op = ride(), operator("ADMIN")
    payment = pay(api, trip, "지호")["payment_id"]

    def send():
        return api.client.post(
            f"/api/v1/admin/payments/{payment}/refunds",
            headers={**key(), "Authorization": f"Bearer {op['access_token']}"},
            json={
                "type": "PARTIAL",
                "amount_krw": 4000,
                "order_id": order,
                "share_id": share,
                "reason": "동시",
            },
        ).status_code

    order, share = my_order(api, trip, "지호"), receipt(api, trip, "지호")["share_id"]
    # 한 번에 한 건만 처리한다
    assert sorted(together(*[send] * 6)) == [
        202,
        409,
        409,
        409,
        409,
        409,
    ]
    refund(api, op, payment, 1, 409, "PAYMENT_IN_PROGRESS")
    work()
    assert send() == 202
    work()
    for wrong in (
        {"amount_krw": 2001},
        {"amount_krw": 2000, "type": "PARTIAL"},
        {"amount_krw": 1999, "type": "FULL"},
        {"amount_krw": 0},
        {"amount_krw": 1, "case_id": "none"},
    ):
        refund(
            api,
            op,
            payment,
            status=400,
            error="INVALID_REQUEST",
            **{"amount": 0, **wrong},
        )
    for wrong in (
        {"order_id": my_order(api, trip, "민지")},
        {"share_id": receipt(api, trip, "민지")["share_id"]},
    ):
        refund(api, op, payment, 2000, 422, "PAYMENT_ORDER_MISMATCH", **wrong)
    same = key()
    task, again = (
        refund(api, op, payment, 2000, headers=same, type="FULL") for _ in range(2)
    )
    assert (
        task
        == again
        == {
            "task_id": task["task_id"],
            "payment_id": payment,
            "kind": "REFUND",
            "amount_krw": 2000,
            "status": "QUEUED",
            "requested_by_type": "OPERATOR",
            "operator_id": op["operator_id"],
            "queued_at": task["queued_at"],
            "completed_at": None,
            "fail_reason": None,
        }
    )
    work()
    items = api(
        "GET", "/admin/refunds", op["access_token"], params={"keyword": payment}
    )["items"]
    assert [i["status"] for i in items] == ["REFUNDED"] * 3 and sum(
        i["amount_krw"] for i in items
    ) == 10000
    assert charges(api, receipt(api, trip, "지호")["share_id"]) == 0


def test_refund_answers(api, ride, work, operator):  # noqa: F811
    trip, op = ride(), operator("ADMIN")
    refused = pay(api, trip, "민지", "fake-cancel-decline")["payment_id"]
    refund(api, op, refused, 6000)
    work()
    refund(api, op, refused, 6000)  # 거절된 환불은 남은 금액을 돌려놓는다
    slow = pay(api, trip, "윤서", "fake-cancel-timeout")["payment_id"]
    refund(api, op, slow, 9000)
    work()
    status = "select status from payment_tasks where payment_id = %s"
    assert api.sql(status, slow) == [("CHECKING",)]
    refund(api, op, slow, 1, 409, "PAYMENT_IN_PROGRESS")
    order = my_order(api, trip, "윤서")

    def found():
        return [
            o["order_id"]
            for o in api(
                "GET",
                "/admin/orders",
                op["access_token"],
                params={"keyword": trip.id, "is_check_required": True},
            )["items"]
        ]

    assert found() == [order]  # 결과를 확인해야 하는 주문
    work(), work()
    assert found() == []
    assert (
        api.sql(status, slow) == [("SUCCEEDED",)]
        and charges(api, receipt(api, trip, "윤서")["share_id"]) == 0
    )
    failed = pay(api, trip, "지호", "fake-decline")["payment_id"]
    refund(api, op, failed, 1, 409, "REFUND_NOT_ALLOWED")


def test_only_admin_refunds(api, ride, operator):  # noqa: F811
    trip = ride()
    payment = pay(api, trip, "민지")["payment_id"]
    support = operator("CUSTOMER_SUPPORT")
    refund(api, support, payment, 1, 403, "PERMISSION_DENIED")
    api("GET", "/admin/orders", support["access_token"])
    api(
        "GET",
        "/admin/orders",
        operator("DRIVER_REVIEWER")["access_token"],
        403,
        "PERMISSION_DENIED",
    )


# --- 조회 ---


def test_what_drivers_and_operators_see(api, ride, operator):  # noqa: F811
    trip, op = ride(), operator("ADMIN")["access_token"]
    pay(api, trip, "민지")
    fares = api("GET", f"/driver/trips/{trip.id}/fares", trip.token["기사"])
    assert fares["total_fare_krw"] == 25000 and [
        p["fare_krw"] for p in fares["parties"]
    ] == [6000, 9000, 10000]
    assert (
        fares["origin_name"],
        fares["destination_name"],
        fares["passenger_count"],
    ) == ("잠실 동문", "3번째 하차", 3)
    api(
        "GET",
        f"/driver/trips/{trip.id}/fares",
        ride().token["기사"],
        403,
        "NOT_ASSIGNED_DRIVER",
    )

    def trips(**p):
        return api("GET", "/driver/trips", trip.token["기사"], params=p)

    ended = api.sql(
        "select (ended_at at time zone 'Asia/Seoul')::date from trips where trip_id"
        " = %s",
        trip.id,
    )[0][0]
    today = trips(date=ended.isoformat())
    [ridden] = today["items"]
    assert (
        today["date"],
        today["trip_count"],
        today["total_count"],
        today["total_fare_krw"],
    ) == (ended.isoformat(), 1, 1, 25000)
    assert ridden == {
        "trip_id": trip.id,
        "trip_no": ridden["trip_no"],
        "status": "COMPLETED",
        "origin_name": "잠실 동문",
        "destination_name": "3번째 하차",
        "passenger_count": 3,
        "started_at": ridden["started_at"],
        "ended_at": ridden["ended_at"],
        "total_fare_krw": 25000,
    }
    before = trips(date=(ended - timedelta(days=1)).isoformat())
    assert (before["trip_count"], before["total_fare_krw"], before["items"]) == (
        0,
        0,
        [],
    )
    trips_no_date = api("GET", "/driver/trips", trip.token["기사"])
    assert (
        trips_no_date["date"]
        == datetime.now(timezone(timedelta(hours=9))).date().isoformat()
    )
    api(
        "GET",
        "/driver/trips",
        trip.token["기사"],
        400,
        "INVALID_REQUEST",
        params={"date": "어제"},
    )

    def orders(**p):
        return api("GET", "/admin/orders", op, params=p)["items"]

    member, order = trip.people["민지"].member, my_order(api, trip, "민지")
    assert [
        sorted(o["approved_krw"] for o in orders(keyword=k))
        for k in (trip.id, ridden["trip_no"])
    ] == [[0, 0, 6000]] * 2
    [minji] = orders(keyword=member)
    assert minji == {
        "order_id": order,
        "trip_id": trip.id,
        "representative_customer_id": member,
        "final_fare_krw": 6000,
        "discount_krw": 0,
        "approved_krw": 6000,
        "refunded_krw": 0,
        "net_paid_krw": 6000,
        "unpaid_krw": 0,
        "status": "BILLED",
        "created_at": minji["created_at"],
    }
    assert [o["unpaid_krw"] for o in orders(keyword=trip.people["윤서"].member)] == [
        9000
    ]
    assert (
        orders(keyword=trip.id, status="VOIDED")
        == []
        == orders(keyword=trip.id, to="2020-01-01T00:00:00Z")
    )
    share = receipt(api, trip, "민지")["share_id"]
    assert api("GET", f"/admin/orders/{order}", op) == {
        **minji,
        "agreed_cap_krw": None,
        "service_support_krw": 0,
        "shares": [
            {
                "share_id": share,
                "customer_id": member,
                "amount_krw": 6000,
                "effective_amount_krw": 6000,
                "discount_krw": 0,
                "net_paid_krw": 6000,
                "status": "PAID",
                "is_billing_held": False,
                "non_boarding_case_id": None,
                "is_interrupted": False,
            }
        ],
    }
    [tried] = api("GET", f"/admin/orders/{order}/payments", op)["items"]
    assert tried == {
        "payment_id": tried["payment_id"],
        "share_id": share,
        "customer_id": member,
        "attempt_no": 1,
        "payment_type": "INITIAL",
        "amount_krw": 6000,
        "status": "APPROVED",
        "refundable_amount_krw": 6000,
        "suggested_refund": {"amount_krw": 0, "returns_benefits": False},
        "requested_at": tried["requested_at"],
    }
    money = api("GET", f"/admin/payments/{tried['payment_id']}/transactions", op)
    [moved] = money["items"]
    assert money["payment_id"] == tried["payment_id"] and moved == {
        "transaction_id": moved["transaction_id"],
        "payment_id": tried["payment_id"],
        "order_id": order,
        "kind": "APPROVAL",
        "amount_krw": 6000,
        "status": "SUCCEEDED",
        "provider_ref": moved["provider_ref"],
        "occurred_at": moved["occurred_at"],
    }
    for path, error in (
        ("orders/none", "ORDER_NOT_FOUND"),
        ("orders/none/payments", "ORDER_NOT_FOUND"),
        ("payments/none/transactions", "PAYMENT_NOT_FOUND"),
        ("policies/none", "POLICY_NOT_FOUND"),
    ):
        api("GET", f"/admin/{path}", op, 404, error)
        api(
            "GET",
            f"/admin/{path}",
            operator("DRIVER_REVIEWER")["access_token"],
            403,
            "PERMISSION_DENIED",
        )


def test_what_passengers_see(api, ride):
    # 가의 몫 4500 → 1500, 나의 몫 10500 → 3500
    trip = ride(
        parties=[{"가": 1, "나": 2}], fares=(9000, 6000), caps=(5000,), absent=()
    )
    coupon, token = (
        give(api, trip.people["나"].member, point=700, coupon=1000),
        trip.token["나"],
    )
    order, share = my_order(api, trip, "나"), receipt(api, trip, "나")["share_id"]
    api.sql(
        "update party_members set dropoff_name = '강남역 11번 출구' where member_id"
        " = %s",
        trip.people["나"].member,
    )
    paid = pay(api, trip, "나", coupon_id=coupon, point_krw=700)
    assert paid == {
        "payment_id": paid["payment_id"],
        "share_id": share,
        "payment_type": "INITIAL",
        "amount_krw": 1800,
        "method_label": "가짜카드 0001",
        "status": "APPROVED",
        "requested_at": paid["requested_at"],
        "approved_at": paid["approved_at"],
        "fail_reason": None,
    }
    assert api("GET", f"/customer/payments/{paid['payment_id']}", token) == paid
    assert my_share(api, trip, "나") == {
        "share_id": share,
        "order_id": order,
        "trip_id": trip.id,
        "mode": "PARTY_ONLY",
        "amount_krw": 3500,
        "effective_amount_krw": 3500,
        "coupon_discount_krw": 1000,
        "point_discount_krw": 700,
        "booking_fee_krw": 0,
        "cancel_fee_krw": 0,
        "payable_amount_krw": 1800,
        "status": "PAID",
        "settlement_status": "BILLED",
        "is_billing_held": False,
    }
    assert api("GET", f"/customer/order-shares/{share}/breakdown", token) == {
        "share_id": share,
        "segments": [
            {
                "sequence": 1,
                "meter_fare_krw": 9000,
                "rider_count": 2,
                "my_amount_krw": 4500,
            },
            {
                "sequence": 2,
                "meter_fare_krw": 6000,
                "rider_count": 1,
                "my_amount_krw": 6000,
            },
        ],
        "subtotal_krw": 10500,
        "mode": "PARTY_ONLY",
        "booking_fee_krw": 0,
        "cap_adjustment_krw": 7000,
        "coupon_discount_krw": 1000,
        "point_discount_krw": 700,
        "payable_amount_krw": 1800,
    }
    path = f"/customer/payments/{paid['payment_id']}/receipt"
    got = api("GET", path, token)
    assert got == {
        "trip_no": got["trip_no"],
        "origin_name": "잠실",
        "destination_name": "강남역 11번 출구",
        "boarded_at": None,
        "alighted_at": None,
        "plate_number": got["plate_number"],
        "driver_name": "가** 기사님",
        "party_passenger_count": 2,
        "share_amount_krw": 3500,
        "service_support_krw": 7000,
        "mode": "PARTY_ONLY",
        "booking_fee_krw": 0,
        "coupon_discount_krw": 1000,
        "point_discount_krw": 700,
        "paid_amount_krw": 1800,
        "method_label": "가짜카드 0001",
        "approved_at": paid["approved_at"],
    }
    file = api.client.get(
        f"/api/v1{path}?format=TXT", headers={"Authorization": f"Bearer {token}"}
    )
    assert (
        file.headers["content-type"] == "text/plain; charset=utf-8"
        and "attachment" in file.headers["content-disposition"]
        and "결제 금액: 1,800원" in file.text
    )
    api("GET", path, token, 400, "INVALID_REQUEST", params={"format": "PDF"})
    failed = pay(api, trip, "가", "fake-decline")["payment_id"]
    api(
        "GET",
        f"/customer/payments/{failed}/receipt",
        trip.token["가"],
        409,
        "PAYMENT_NOT_APPROVED",
    )
    api("GET", "/customer/orders/none/shares/me", token, 404, "ORDER_NOT_FOUND")
    api(
        "GET",
        "/customer/order-shares/none/breakdown",
        token,
        404,
        "ORDER_SHARE_NOT_FOUND",
    )


def test_absent_member_has_no_share(api, ride):
    trip = ride(parties=[{"가": 1, "나": 1}], fares=(9001,), absent=("나",))
    path = f"/customer/orders/{my_order(api, trip, '가')}/shares/me"
    api("GET", path, trip.token["나"], 404, "ORDER_SHARE_NOT_FOUND")
    api.sql("update trips set status = 'IN_PROGRESS' where trip_id = %s", trip.id)
    api("GET", path, trip.token["가"], 409, "SETTLEMENT_NOT_READY")
    api.sql("update trips set status = 'COMPLETED' where trip_id = %s", trip.id)


def test_trip_history(api, ride):
    paid, unpaid, on_site = (
        ride(),
        ride(),
        ride(parties=[{"민지": 1}], fares=(9000,), payment_type="ON_SITE"),
    )
    member, token = paid.people["민지"].member, paid.token["민지"]
    pay(api, paid, "민지")
    for trip in (unpaid, on_site):
        api.sql(
            "update party_members set member_id = %s where member_id = %s",
            member,
            trip.people["민지"].member,
        )
    api.sql(
        "update trips set started_at = now() - interval '3 days' where trip_id = %s",
        unpaid.id,
    )
    policy = api.sql(
        "select policy_id from calls where call_id = %s", paid.people["민지"].call
    )[0][0]

    def call(status):
        party = api.sql(
            "insert into parties (party_status, mode) values ('ACTIVE', 'SOLO')"
            " returning party_id"
        )[0][0]
        api.sql(
            "insert into party_members (party_id, member_id, role, invite_status,"
            " invite_seq) values (%s, %s, 'REPRESENTATIVE', 'ACCEPTED', 1)",
            party,
            member,
        )
        return api.sql(
            "insert into calls (party_id, policy_id, origin, origin_name, mode,"
            " payment_type, status, request_key) values (%s, %s, 'SRID=4326;POINT(127"
            " 37)', '잠실', 'SOLO', 'CARD', %s, %s) returning call_id",
            party,
            policy,
            status,
            uuid.uuid4().hex,
        )[0][0]

    canceled, waiting = call("CANCELED"), call("REQUESTED")

    def seen(**p):
        return api("GET", "/customer/trips", token, params=p)

    everything = seen()
    first = everything["items"][0]
    # 진행 중인 호출은 없다
    assert everything["total_count"] == 4 and waiting not in [
        i["call_id"] for i in everything["items"]
    ]
    # 오래됐어도 미결제가 맨 위
    assert first == {
        "call_id": unpaid.people["민지"].call,
        "trip_id": unpaid.id,
        "trip_no": first["trip_no"],
        "call_status": "COMPLETED",
        "origin_name": "잠실",
        "destination_name": "1번째 하차",
        "started_at": first["started_at"],
        "my_paid_amount_krw": 0,
        "share_status": "UNPAID",
        "order_id": first["order_id"],
    }
    assert {i["trip_id"]: i["my_paid_amount_krw"] for i in everything["items"]} == {
        unpaid.id: 0,
        paid.id: 6000,
        on_site.id: 9000,
        None: 0,
    }
    assert [
        (i["call_id"], i["trip_id"], i["trip_no"], i["share_status"])
        for i in seen(filter="CANCELED")["items"]
    ] == [(canceled, None, None, None)]
    assert seen(filter="COMPLETED")["total_count"] == 3
    day = api.sql(
        "select (started_at at time zone 'Asia/Seoul')::date from trips where trip_id"
        " = %s",
        unpaid.id,
    )[0][0].isoformat()
    assert [i["trip_id"] for i in seen(**{"from": day, "to": day})["items"]] == [
        unpaid.id
    ]
    assert (
        seen(to="9999-12-31")["total_count"] == 4
        and seen(size=1, page=2)["items"][0]["share_status"] != "UNPAID"
    )
    api(
        "GET",
        "/customer/trips",
        token,
        400,
        "INVALID_REQUEST",
        params={"filter": "진행중"},
    )


def test_driver_history_counts_everyone_on_a_solo_call(api, ride):
    trip = ride(parties=[{"민지": 1}], fares=(9000,))
    call = trip.people["민지"].call
    api.sql("update calls set mode = 'SOLO' where call_id = %s", call)
    api.sql(
        "insert into call_conditions (call_id, ready_at, headcount, taxi_type,"
        " wait_limit) values (%s, now(), 3, 'MEDIUM', 15)",
        call,
    )
    day = api.sql(
        "select (ended_at at time zone 'Asia/Seoul')::date from trips where trip_id"
        " = %s",
        trip.id,
    )[0][0].isoformat()
    token = trip.token["기사"]
    [listed] = api("GET", "/driver/trips", token, params={"date": day})["items"]
    fares = api("GET", f"/driver/trips/{trip.id}/fares", token)
    assert listed["passenger_count"] == fares["passenger_count"] == 3
    assert [p["headcount"] for p in fares["parties"]] == [3]


def test_mode_change_is_not_a_canceled_trip(api, ride):
    """방식을 바꾸느라 취소한 호출은 바꾼 호출에 함께 있는 사람에게만 숨긴다."""
    trip = ride(parties=[{"민지": 1, "윤서": 1}, {"지호": 1}], fares=(9000,))
    call = trip.people["민지"].call

    def copy_call(reason, *members):
        """민지의 호출과 같은 조건으로 불렀다가 취소한 앞 호출."""
        old = api.sql(
            "insert into parties (party_status, mode) values ('ACTIVE', 'SOLO')"
            " returning party_id"
        )[0][0]
        for seq, name in enumerate(members, 1):
            api.sql(
                "insert into party_members (party_id, member_id, role, invite_status,"
                " invite_seq, invite_channel, invite_expires_at) values (%s, %s, %s,"
                " 'ACCEPTED', %s, 'LINK', now())",
                old,
                trip.people[name].member,
                "MEMBER" if seq > 1 else "REPRESENTATIVE",
                seq,
            )
        copied = api.sql(
            "insert into calls (party_id, policy_id, origin, origin_name, mode,"
            " payment_type, status, request_key) select %s, policy_id, origin,"
            " origin_name, 'SOLO', 'CARD', 'CANCELED', %s from calls where call_id = %s"
            " returning call_id",
            old,
            uuid.uuid4().hex,
            call,
        )[0][0]
        api.sql(
            "insert into call_events (call_id, after_status, reason, actor) values (%s,"
            " 'CANCELED', %s, 'CUSTOMER')",
            copied,
            reason,
        )
        return copied

    def list_canceled(name):
        page = api(
            "GET",
            "/customer/trips",
            trip.token[name],
            params={"filter": "CANCELED"},
        )
        assert page["total_count"] == len(page["items"])
        return {i["call_id"] for i in page["items"]}

    def link(parent):
        api.sql("update calls set parent_call_id = %s where call_id = %s", parent, call)

    changed = copy_call("MODE_CHANGED", "민지", "윤서", "지호")
    assert list_canceled("민지") == {changed}  # 이어진 호출이 없으면 숨기지 않는다
    link(changed)
    assert list_canceled("민지") == list_canceled("윤서") == set()
    assert list_canceled("지호") == {changed}  # 바꾼 호출에 없는 사람에게는 취소다
    retried = copy_call("CHANGE_OF_PLAN", "민지")
    link(retried)
    assert list_canceled("민지") == {changed, retried}


def test_policy_is_the_one_at_the_call(api, ride, operator):  # noqa: F811
    trip, op = ride(), operator("ADMIN")["access_token"]
    call = trip.people["민지"].call
    name = api.sql(
        "select policy_name from calls join fare_policies using (policy_id) where"
        " call_id = %s",
        call,
    )[0][0]
    api.sql(
        "insert into fare_policies (policy_name, version, region, valid_from,"
        " eligibility, fare_rule) values (%s, 2, '서울', now(), '{}', '{}')",
        name,
    )
    api.sql(
        "insert into call_conditions (call_id, ready_at, headcount, taxi_type,"
        " wait_limit) values (%s, now(), 1, 'MEDIUM', 15)",
        call,
    )
    used = api("GET", f"/admin/calls/{call}/fare-policy", op)
    assert used["version"] == 1
    assert (
        used["conditions"]["mode"],
        used["conditions"]["taxi_type"],
        used["conditions"]["wait_limit_minutes"],
        used["conditions"]["walk_limit_minutes"],
    ) == ("EXTERNAL_POOL", "MEDIUM", 15, None)
    api.sql(
        "update fare_policies set discount_rate = 0.1 where policy_id = %s",
        used["policy_id"],
    )
    assert api("GET", f"/admin/policies/{used['policy_id']}", op) == {
        "policy_id": used["policy_id"],
        "name": name,
        "version": 1,
        "region": "서울",
        "valid_from": used["valid_from"],
        "valid_to": None,
        "eligibility": {},
        "fare_rule": {},
        "discount_rate": 0.1,
        "driver_bonus_rate": None,
    }
