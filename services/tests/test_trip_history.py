import pytest
from test_boarding import ride as assigned  # noqa: F401
from test_payments import (  # noqa: F401
    fake_pg,
    give,
    my_share,
    pay,
    ride,
    together,
    work,
)


def look(api, trip, who, status=200, error=None):
    return api("GET", f"/customer/trips/{trip.id}", trip.token[who], status, error)


def rate(api, trip, who, status=201, error=None, **body):
    return api(
        "POST",
        f"/customer/trips/{trip.id}/reviews",
        trip.token[who],
        status,
        error,
        json={"rating": 5, "tags": ["SAFE_DRIVING"], "comment": "편했어요", **body},
    )


def test_trip_detail(api, ride, work):  # noqa: F811
    trip = ride()
    before = look(api, trip, "윤서")
    assert before["my_paid_amount_krw"] == 0
    pay(api, trip, "윤서")
    work()
    seen = look(api, trip, "윤서")
    plate = api.sql("select plate_shown from trips where trip_id = %s", trip.id)[0][0]
    assert seen["trip_no"].startswith("T-")
    order, share = api.sql(
        "select order_id, share_id from order_shares where ride_id = %s",
        trip.people["윤서"].ride,
    )[0]
    assert {k: v for k, v in seen.items() if k != "trip_no"} == {
        "trip_id": trip.id,
        "trip_status": "COMPLETED",
        "mode": "EXTERNAL_POOL",
        "boarded_at": None,
        "alighted_at": None,
        "driver": {"driver_id": trip.driver, "display_name": "가**", "rating": None},
        "vehicle": {
            "plate_number": plate,
            "model": "카니발",
            "taxi_type": "LARGE",
            "color": "검은색",
        },
        "order_id": order,
        "share_id": share,
        "solo_fare_estimate_krw": 15000,
        "party_final_fare_krw": 9000,
        "my_share_amount_krw": 9000,
        "my_paid_amount_krw": 9000,
        "review": None,
    }


def test_discount_is_not_paid_but_is_my_share(api, ride, work):  # noqa: F811
    trip = ride()
    give(api, trip.people["윤서"].member, point=1000)
    pay(api, trip, "윤서", point_krw=1000)
    work()
    seen = look(api, trip, "윤서")
    assert (seen["my_share_amount_krw"], seen["my_paid_amount_krw"]) == (9000, 8000)


def test_on_site_payment_counts_as_paid(api, ride):  # noqa: F811
    trip = ride(payment_type="ON_SITE")
    assert look(api, trip, "윤서")["my_paid_amount_krw"] == 9000


def test_trip_before_settlement(api, assigned):  # noqa: F811
    x = assigned()
    seen = api("GET", f"/customer/trips/{x.trip.id}", x.people[1].token)
    assert (seen["trip_status"], seen["mode"]) == ("ASSIGNED", "PARTY_ONLY")
    empty = ("order_id", "share_id", "party_final_fare_krw", "my_share_amount_krw")
    assert [seen[name] for name in empty] == [None] * 4
    assert seen["my_paid_amount_krw"] == 0


def test_other_trips_are_refused(api, ride):  # noqa: F811
    trip, other = ride(), ride()
    token = other.token["윤서"]
    api("GET", f"/customer/trips/{trip.id}", token, 403, "NOT_TRIP_PASSENGER")
    api("GET", "/customer/trips/trip_none", token, 404, "TRIP_NOT_FOUND")
    api("GET", f"/customer/trips/{trip.id}", None, 401, "UNAUTHORIZED")


def test_review_after_payment(api, ride, work):  # noqa: F811
    trip = ride()
    rate(api, trip, "윤서", 409, "PAYMENT_NOT_COMPLETED")
    pay(api, trip, "윤서")
    work()
    done = rate(api, trip, "윤서", rating=4, tags=["SAFE_DRIVING", "SAFE_DRIVING"])
    assert done.pop("created_at").endswith("Z")
    assert done == {
        "trip_id": trip.id,
        "rating": 4,
        "tags": ["SAFE_DRIVING"],
        "comment": "편했어요",
    }
    rate(api, trip, "윤서", 409, "REVIEW_ALREADY_EXISTS", rating=1)
    seen = look(api, trip, "윤서")
    assert seen["review"]["rating"] == 4 and seen["driver"]["rating"] == 4.0
    # 같이 탄 사람은 평균만 보고, 남의 평가 글은 보지 못한다
    friend = look(api, trip, "지호")
    assert friend["review"] is None and friend["driver"]["rating"] == 4.0


def test_simultaneous_reviews_leave_one(api, ride):  # noqa: F811
    trip = ride(payment_type="ON_SITE")

    def send(rating):
        return api.client.post(
            f"/api/v1/customer/trips/{trip.id}/reviews",
            headers={"Authorization": f"Bearer {trip.token['윤서']}"},
            json={"rating": rating},
        ).status_code

    assert sorted(together(*[lambda: send(3)] * 4)) == [201, 409, 409, 409]


@pytest.mark.parametrize(
    "body, error",
    [
        ({"rating": None}, "RATING_REQUIRED"),
        ({"rating": 0}, "INVALID_REQUEST"),
        ({"rating": 6}, "INVALID_REQUEST"),
        ({"comment": "가" * 301}, "INVALID_REQUEST"),
        ({"tags": ["좋아요"]}, "INVALID_REQUEST"),
    ],
)
def test_wrong_reviews(api, ride, body, error):  # noqa: F811
    trip = ride(payment_type="ON_SITE")
    rate(api, trip, "윤서", 400, error, **body)
    assert look(api, trip, "윤서")["review"] is None


def test_only_people_who_rode_can_review(api, ride):  # noqa: F811
    trip, other = ride(payment_type="ON_SITE", absent=("민지",)), ride()
    rate(api, trip, "민지", 404, "TRIP_NOT_FOUND")
    trip.token["남"] = other.token["윤서"]
    rate(api, trip, "남", 404, "TRIP_NOT_FOUND")
