"""기사 앱의 운행 API가 남긴 기록을 그대로 정산한다. 두 담당의 약속이 맞는지 본다."""

import pytest
from test_boarding import key
from test_payment_calls import add_card, get_wallet, prepare, run
from test_payments import fake_pg, give, party_fares, work  # noqa: F401
from test_trips import (  # noqa: F401
    alight,
    arrive,
    board,
    complete,
    interrupt,
    make_trip,
    own_numbers,
    riding,
    start,
)


def settled(api, trip):
    """{사람 번호: (분담금, 청구 보류)}. 번호는 trip.people의 순서다."""
    rides = [p.ride for p in trip.people]
    return {
        rides.index(ride): (amount, is_held)
        for ride, amount, is_held in api.sql(
            "select ride_id, s.amount, s.billing_hold from order_shares s join orders"
            " using (order_id) join trip_parties using (trip_party_id) where trip_id ="
            " %s",
            trip.id,
        )
    }


def test_completed_trip(api, work):  # noqa: F811
    trip = riding(api, [2, 3], [4])
    alight(api, trip, trip.people[:1], 2, 9000)
    alight(api, trip, trip.people[1:2], 3, 15000)
    alight(api, trip, trip.people[2:], 4, 16000)
    done = complete(api, trip, 16000)
    work()
    assert settled(api, trip) == {0: (3000, False), 1: (6000, False), 2: (7000, False)}
    assert {p["call_id"]: p["fare_krw"] for p in done["parties"]} == {
        trip.calls[0].id: 9000,
        trip.calls[1].id: 7000,
    }


def test_completion_without_a_fare(api):
    trip = riding(api, [2])
    alight(api, trip, trip.people, 2, 9000)
    api.sql("update trip_segments set rider_count = 2 where trip_id = %s", trip.id)
    done = complete(api, trip, 9000)
    assert (done["status"], done["parties"][0]["fare_krw"]) == ("COMPLETED", None)


@pytest.mark.parametrize("is_on", [False, True])
def test_early_exit(api, work, monkeypatch, is_on):  # noqa: F811
    """둘째가 4번에서 내릴 예정이었는데 2번에서 내렸고, 차는 4번에도 들렀다."""
    from fares import service

    monkeypatch.setattr(service, "EARLY_EXIT_FARE", is_on)
    trip = riding(api, [2], [4], [4])
    alight(api, trip, trip.people[:1], 2, 9000)
    alight(api, trip, trip.people[1:2], 2, 9000)
    alight(api, trip, trip.people[2:], 4, 15000)
    complete(api, trip, 15000)
    work()
    second, third = (6000, 6000) if is_on else (3000, 9000)
    assert settled(api, trip) == {
        0: (3000, False),
        1: (second, False),
        2: (third, False),
    }


def test_interruption_holds_those_on_board(api, work):  # noqa: F811
    trip = riding(api, [2, 3], [4])
    alight(api, trip, trip.people[:1], 2, 9000)
    interrupt(api, trip, 9500)
    work()
    assert settled(api, trip) == {0: (3000, False), 1: (3250, True), 2: (3250, True)}


def test_interruption_after_everyone_got_off_holds_nobody(api, work):  # noqa: F811
    trip = riding(api, [2], [3])
    alight(api, trip, trip.people[:1], 2, 9000)
    alight(api, trip, trip.people[1:], 3, 12000)
    interrupt(api, trip, 12000, reason="ETC")
    work()
    assert settled(api, trip) == {0: (4500, False), 1: (7500, False)}


def test_party_moved_to_another_trip_is_left_alone(api, work):  # noqa: F811
    """출발 전에 빠진 일행은 이 운행의 요금을 내지 않고, 예약한 혜택도 그대로다."""
    trip = make_trip(api, [3], [3])
    moved, stayed = trip.calls
    who = moved.people[0]
    api.sql(
        "update parties set mode = 'EXTERNAL_POOL' where party_id = (select party_id"
        " from calls where call_id = %s)",
        moved.id,
    )
    coupon = give(api, who.id, point=1500, coupon=2000)
    prepare(api, who.id, who.participant, add_card(api, who.id), coupon, 1000)
    arrive(api, trip)
    board(api, trip, moved)
    api.sql(
        "update trip_parties set left_at = now() where trip_party_id = %s", moved.party
    )
    board(api, trip, stayed)
    start(api, trip)
    alight(api, trip, stayed.people, 3, 12000)
    complete(api, trip, 12000)
    assert party_fares(api, trip) == {stayed.id: 12000}
    work()
    assert settled(api, trip) == {1: (12000, False)}
    assert get_wallet(api, who.id) == (500, ["RESERVED"])


def finish_after_cancel(api, fee=2000):
    """첫 일행이 출발 전에 취소하고 두 번째 일행만 탔다."""
    from fares.reservation_fees import save_cancel_fee

    trip = make_trip(api, [2], [2])
    left, stayed = trip.calls
    api.sql(
        "update parties set mode = 'EXTERNAL_POOL' where party_id in"
        " (select party_id from calls where call_id in (%s, %s))",
        left.id,
        stayed.id,
    )
    api.sql(
        "update calls set mode = 'EXTERNAL_POOL' where call_id in (%s, %s)",
        left.id,
        stayed.id,
    )
    [(policy,)] = api.sql(
        "update calls set status = 'CANCELED' where call_id = %s returning policy_id",
        left.id,
    )
    [(at,)] = api.sql(
        "update trip_parties set left_at = now() where trip_party_id = %s"
        " returning left_at",
        left.party,
    )
    if fee:
        run(
            api,
            lambda conn: save_cancel_fee(
                conn,
                trip_party_id=left.party,
                ride_id=left.people[0].ride,
                policy_id=policy,
                fee=fee,
                canceled_at=at,
            ),
        )
    arrive(api, trip)
    board(api, trip, stayed)
    start(api, trip)
    alight(api, trip, stayed.people, 2, 12000)
    complete(api, trip, 12000)
    return trip


def test_cancel_fee_does_not_block_or_repeat_settlement(api, work):  # noqa: F811
    from fares.service import settle_trip

    free = finish_after_cancel(api, 0)
    trip = finish_after_cancel(api)
    work()
    assert settled(api, free) == {1: (12000, False)}
    assert settled(api, trip) == {0: (2000, False), 1: (12000, False)}
    assert run(api, lambda conn: settle_trip(conn, trip.id)) is False
    assert api.sql(
        "select count(*) from orders join trip_parties using (trip_party_id)"
        " where trip_id = %s",
        trip.id,
    ) == [(2,)]


def test_cancel_fee_does_not_use_pool_coupon(api, work):  # noqa: F811
    trip = finish_after_cancel(api)
    left, rider = trip.people
    coupon = give(api, rider.id, coupon=2000)
    api.sql("update coupons set condition = 'POOL_ONLY' where coupon_id = %s", coupon)
    prepare(api, rider.id, rider.participant, add_card(api, rider.id), coupon)
    work()
    assert get_wallet(api, rider.id) == (0, ["AVAILABLE"])
    assert api.sql(
        "select effective_amount from order_shares where ride_id = %s", rider.ride
    ) == [(12000,)]
    api(
        "POST",
        "/customer/me/coupons",
        left.token,
        201,
        headers=key(),
        json={"coupon_code": "FIRST_POOL"},
    )


def test_driver_fares_exclude_cancel_fee(api, work):  # noqa: F811
    trip = finish_after_cancel(api)
    path = f"/driver/trips/{trip.id}/fares"
    before = api("GET", path, trip.driver.token)
    assert not before["is_settled"] and before["total_fare_krw"] == 0
    work()
    fares = api("GET", path, trip.driver.token)
    assert fares["is_settled"] and fares["total_fare_krw"] == 12000
    assert [(p["call_id"], p["fare_krw"]) for p in fares["parties"]] == [
        (trip.calls[1].id, 12000)
    ]


def test_cancel_fee_receipt_hides_the_other_party_trip(api, work):  # noqa: F811
    trip = finish_after_cancel(api)
    work()
    path = f"/customer/trips/{trip.id}/receipt"
    canceled = api("GET", path, trip.people[0].token)
    assert canceled["segments"] == [] and canceled["total_fare_krw"] == 0
    assert canceled["cancel_fee_krw"] == canceled["payable_krw"] == 2000
    rider = api("GET", path, trip.people[1].token)
    assert "cancel_fee_krw" not in rider and rider["total_fare_krw"] == 12000
    assert [s["my_krw"] for s in rider["segments"]] == [12000]
