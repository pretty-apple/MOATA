"""운행 중 예상 요금. 길찾기만 대신하고 운행과 견적은 실제 DB에 둔다."""

import importlib
import uuid
from datetime import datetime, timedelta, timezone
from itertools import count

import pytest
from psycopg.types.json import Jsonb
from test_boarding import add
from test_payment_calls import run
from test_payments import save_quote
from test_trips import riding

from core.http import ApiError
from fares import quotes
from fares.estimates import FareRule, meter_fare
from navigation.schemas import Coordinate, Leg, RouteOut

RULE = importlib.import_module("migrations.versions.0015_seoul_fare").RULE
METER = FareRule.model_validate(RULE).meters["MEDIUM"]
PICKUP, HERE, HOME = (37.5154, 127.0731), (37.52, 127.06), (37.55, 127.01)
KOREA = timezone(timedelta(hours=9))
_numbers = count(870000)


@pytest.fixture(autouse=True)
def own_numbers(monkeypatch):
    monkeypatch.setattr("test_boarding.numbers", _numbers)


@pytest.fixture
def road(monkeypatch):
    """승차 지점 → 지금 위치 3km·300초, 지금 위치 → 새 목적지 7km·900초."""

    class Road:
        asked, status = [], "OK"

    async def calculate_route(req):
        Road.asked.append(req)
        if Road.status != "OK":
            return RouteOut(status=Road.status)
        legs = [
            Leg(from_="pickup", to="vehicle", distance_meters=3000, duration_seconds=300),
            Leg(
                from_="vehicle",
                to="destination",
                distance_meters=7000,
                duration_seconds=900,
            ),
        ]
        return RouteOut(
            status="OK",
            distance_meters=10000,
            duration_seconds=1200,
            legs=legs,
            polyline=[Coordinate(lat=HERE[0], lng=HERE[1])],
        )

    Road.asked = []
    monkeypatch.setattr(quotes, "calculate_route", calculate_route)
    return Road


def solo(api, started=None, fare_est=None, **conditions):
    trip = riding(api, [2])
    call = trip.calls[0].id
    api.sql(
        "update calls set mode = 'SOLO', fare_est = %s where call_id = %s", fare_est, call
    )
    api.sql(
        "update fare_policies set fare_rule = %s where policy_id = (select policy_id"
        " from calls where call_id = %s)",
        Jsonb(RULE),
        call,
    )
    now = datetime.now(timezone.utc)
    add(
        api,
        "call_conditions",
        **{"call_id": call, "ready_at": now, "headcount": 1, "taxi_type": "MEDIUM"},
        **conditions,
    )
    trip.started = started or now - timedelta(minutes=20)
    api.sql(
        "update trips set started_at = %s where trip_id = %s", trip.started, trip.id
    )
    return trip


def estimate(api, trip_id, here=HERE, to=HOME):
    from fares.trip_estimates import estimate_new_destination

    async def go():
        return await estimate_new_destination(trip_id, here, to)

    return api.client.portal.call(go)


def mine(api, trip, member):
    from fares.trip_estimates import read_my_estimate

    return run(api, lambda conn: read_my_estimate(conn, trip.id, member))


def give_quote(api, trip, *amounts):
    """일행마다 사람 순서대로 적은 예상 금액으로 견적을 남긴다."""
    parties = [
        {
            "call_id": call.id,
            "shares": [
                {"participant_id": who.participant, "estimate_krw": won}
                for who, won in zip(call.people, party)
            ],
        }
        for call, party in zip(trip.calls, amounts)
    ]
    save_quote(api, trip, {"quote_id": uuid.uuid4().hex, "parties": parties})


def test_new_destination_is_priced_as_one_ride(api, road):
    trip = solo(api)
    before = api.sql("select c::text from calls c where call_id = %s", trip.calls[0].id)
    found = estimate(api, trip.id)
    # 막혀서 20분 걸린 시간을 넣는다. 경로가 말하는 300초가 아니다
    expected = [
        meter_fare(METER, 10000, 1200 + 900 + late, trip.started) for late in (0, 30)
    ]
    assert expected[0] <= found.fare_estimate_krw <= expected[1]
    assert found.fare_estimate_krw > meter_fare(METER, 10000, 1200, trip.started)
    # 기본요금은 한 번만 들어간다
    apart = meter_fare(METER, 3000, 1200, trip.started) + meter_fare(
        METER, 7000, 900, trip.started
    )
    assert found.fare_estimate_krw < apart
    assert found[1:] == (7000, 900, [Coordinate(lat=HERE[0], lng=HERE[1])])
    [asked] = road.asked
    places = [asked.origin, *asked.waypoints, asked.destination]
    assert [(p.lat, p.lng) for p in places] == [
        pytest.approx(PICKUP),
        HERE,
        HOME,
    ]
    after = api.sql("select c::text from calls c where call_id = %s", trip.calls[0].id)
    assert after == before


def test_can_go_back_to_where_the_ride_started(api, road):
    assert estimate(api, solo(api).id, to=PICKUP).fare_estimate_krw > 0


def test_surcharge_follows_the_start(api, road):
    """21시 50분에 출발했으면 22시가 지나 바꿔도 심야 할증이 없다."""
    evening = datetime(2026, 12, 24, 21, 50, tzinfo=KOREA)
    day, night = (
        solo(api, started=evening + timedelta(minutes=m)) for m in (0, 80)
    )
    for trip, percent in ((day, 0), (night, 40)):
        now = datetime.now(timezone.utc)
        seconds = round((now - trip.started).total_seconds()) + 900
        noon = trip.started.replace(hour=12)
        plain = meter_fare(METER, 10000, seconds, noon)
        fare = estimate(api, trip.id).fare_estimate_krw
        assert fare == pytest.approx(plain * (100 + percent) / 100, abs=300)


def test_uses_the_policy_of_the_call(api, road):
    trip = solo(api)
    usual = estimate(api, trip.id).fare_estimate_krw
    meters = {**RULE["meters"], "MEDIUM": {**RULE["meters"]["MEDIUM"], "base_krw": 9800}}
    api.sql(
        "update fare_policies set fare_rule = %s where policy_id = (select policy_id"
        " from calls where call_id = %s)",
        Jsonb({**RULE, "meters": meters}),
        trip.calls[0].id,
    )
    raised = estimate(api, trip.id).fare_estimate_krw - usual
    assert raised >= 5000


@pytest.mark.parametrize(
    "change",
    [
        "update calls set mode = 'EXTERNAL_POOL' where call_id = %(call)s",
        "update calls set mode = 'PARTY_ONLY' where call_id = %(call)s",
        "update trips set status = 'COMPLETED' where trip_id = %(trip)s",
        "update trips set status = 'ASSIGNED' where trip_id = %(trip)s",
        "update trip_parties set left_at = now() where trip_id = %(trip)s",
    ],
)
def test_only_a_solo_ride_on_the_way(api, road, change):
    trip = solo(api)
    api.conn.execute(change, {"call": trip.calls[0].id, "trip": trip.id})
    assert estimate(api, trip.id) is None
    assert estimate(api, "trip_x") is None
    assert not road.asked


@pytest.mark.parametrize(
    "status, code, error",
    [
        ("NO_ROUTE", 422, "OUT_OF_SERVICE_AREA"),
        ("TIMEOUT", 503, "ROUTE_UNAVAILABLE"),
        ("ERROR", 503, "ROUTE_UNAVAILABLE"),
    ],
)
def test_route_not_found(api, road, status, code, error):
    trip = solo(api)
    road.status = status
    with pytest.raises(ApiError) as e:
        estimate(api, trip.id)
    assert (e.value.status_code, e.value.error) == (code, error)


def test_everyone_sees_only_their_own_share(api):
    trip = riding(api, [2, 3], [4])
    give_quote(api, trip, (4100, 5200), (7300,))
    assert [mine(api, trip, p.id) for p in trip.people] == [4100, 5200, 7300]
    stranger = riding(api, [2]).people[0]
    assert mine(api, trip, stranger.id) is None
    api.sql(
        "update trip_parties set left_at = now() where trip_party_id = %s",
        trip.calls[1].party,
    )
    assert mine(api, trip, trip.people[2].id) is None


def test_solo_estimate_follows_the_new_destination(api):
    trip = solo(api)
    me = trip.people[0].id
    assert mine(api, trip, me) is None  # 견적도 없다
    give_quote(api, trip, (12000,))
    assert mine(api, trip, me) == 12000
    api.sql("update calls set fare_est = 15500 where call_id = %s", trip.calls[0].id)
    assert mine(api, trip, me) == 15500
    # 같이 타면 일행 전체 금액을 본인 몫으로 보여 주지 않는다
    api.sql("update calls set mode = 'PARTY_ONLY' where call_id = %s", trip.calls[0].id)
    assert mine(api, trip, me) == 12000
