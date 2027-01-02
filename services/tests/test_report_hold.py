import pytest
from test_payments import fake_pg, work  # noqa: F401

from tools.payments_demo import make_trip


def report(api, trip, who, category="NO_SHOW", status="RECEIVED", ride_of=None):
    case_id = api.sql(
        "insert into cases (member_id, kind, category, original, status) values (%s,"
        " 'REPORT', %s, '타지 않았는데 운행이 시작됐어요.', %s) returning case_id",
        trip.people[who].member,
        category,
        status,
    )[0][0]
    for column, target in (
        ("trip_id", trip.id),
        ("ride_id", trip.people[ride_of or who].ride),
    ):
        api.sql(
            f"insert into case_links (case_id, {column}, relation) values (%s, %s,"
            " 'TRIP')",
            case_id,
            target,
        )
    return case_id


def shares(api, trip):
    names = {p.ride: n for n, p in trip.people.items()}
    return {
        names[ride_id]: tuple(rest)
        for ride_id, *rest in api.sql(
            "select ride_id, s.amount, s.status, settlement_status, billing_hold,"
            " hold_case_id from order_shares s join trip_passengers using (ride_id)"
            " join trip_parties using (trip_party_id) where trip_id = %s",
            trip.id,
        )
    }


@pytest.mark.parametrize("category", ["NO_SHOW", "EARLY_DROPOFF"])
def test_report_before_settlement_holds_only_the_reporter(api, work, category):  # noqa: F811
    trip = make_trip(api.conn, parties=[{"가": 1, "나": 1}], fares=(9000,))
    first = report(api, trip, "나", category)
    report(api, trip, "나", category)
    work()
    assert shares(api, trip) == {
        "가": (4500, "UNPAID", "BILLED", False, None),
        "나": (4500, "UNPAID", "ESTIMATED", True, first),
    }
    assert api.sql(
        "select status from orders join trip_parties using (trip_party_id) where"
        " trip_id = %s",
        trip.id,
    ) == [("BILLED",)]


@pytest.mark.parametrize(
    "case",
    [
        {"status": "RESOLVED"},
        {"category": "EARLY_DROPOFF", "status": "RESOLVED"},
        {"category": "VEHICLE_MISMATCH"},
        {"ride_of": "가"},
    ],
)
def test_other_cases_do_not_hold(api, work, case):  # noqa: F811
    trip = make_trip(api.conn, parties=[{"가": 1, "나": 1}], fares=(9000,))
    report(api, trip, "나", **case)
    work()
    billed = (4500, "UNPAID", "BILLED", False, None)
    assert shares(api, trip) == {"가": billed, "나": billed}


def test_on_site_and_free_rides(api, work):  # noqa: F811
    trip = make_trip(
        api.conn, parties=[{"가": 1}], fares=(9000,), payment_type="ON_SITE"
    )
    case_id = report(api, trip, "가")
    free = make_trip(api.conn, parties=[{"가": 1}], fares=(0,))
    report(api, free, "가")
    work()
    assert shares(api, trip) == {"가": (9000, "UNPAID", "ESTIMATED", True, case_id)}
    assert shares(api, free) == {"가": (0, "PAID", "BILLED", False, None)}
