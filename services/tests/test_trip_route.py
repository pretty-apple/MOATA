from itertools import count

import pytest
from test_boarding import make_shift
from test_trips import absent, alight, arrive, board, boarded, complete, make_trip, riding, snapshot, start, utc

from core.db import db
from navigation.schemas import RouteOut

HERE = {"lat": 37.5088, "lng": 127.0631, "heading_degrees": 90}
_numbers = count(800000)


@pytest.fixture(autouse=True)
def separate_accounts(monkeypatch):
    monkeypatch.setattr("test_boarding.numbers", _numbers)


@pytest.fixture
def asked(monkeypatch):
    seen = []

    async def calculate(body, now=None):
        stats = db.get_stats()
        assert stats["pool_available"] == stats["pool_size"]
        seen.append(body)
        return RouteOut(status="OK", distance_meters=1200, duration_seconds=300)
    monkeypatch.setattr("navigation.service.calculate_route", calculate)
    return seen


def route(api, x, status=200, error=None, token=None, json=HERE):
    return api("POST", f"/driver/trips/{x.id}/route", token or x.driver.token, status, error, json=json)


def goals(api, x, asked):
    route(api, x)
    body = asked[-1]
    return [p.point_id for p in (*body.waypoints, body.destination)]


def detail(api, x):
    return api("GET", f"/driver/trips/{x.id}", x.driver.token)


def set_status(api, x, status):
    api.sql("update trips set status = %s, ended_at = now() where trip_id = %s", status, x.id)


def test_route_before_and_after_arrival(api, asked):
    x = make_trip(api, [3, 2], [4])
    before = snapshot(api, x)
    data = route(api, x)
    assert data == RouteOut(status="OK", distance_meters=1200, duration_seconds=300).model_dump(by_alias=True)
    origin = asked[-1].origin
    assert (origin.lat, origin.lng, origin.heading_degrees) == (37.5088, 127.0631, 90)
    assert (asked[-1].destination.lat, asked[-1].destination.lng) == (37.5154, 127.0731)
    assert goals(api, x, asked) == [x.stops[n] for n in (1, 2, 3, 4)]
    assert snapshot(api, x) == before
    arrive(api, x)
    assert goals(api, x, asked) == [x.stops[n] for n in (2, 3, 4)]


def test_route_follows_who_is_still_riding(api, asked):
    x = make_trip(api, [2, 3], [3], [4])
    arrive(api, x)
    one, two, three = x.calls
    board(api, x, one)
    board(api, x, two)
    absent(api, x, three, three.people)
    assert goals(api, x, asked) == [x.stops[2], x.stops[3]]
    start(api, x)
    alight(api, x, one.people[:1], 2, 9000)
    assert goals(api, x, asked) == [x.stops[3]]
    alight(api, x, one.people[1:], 3, 13000)
    assert goals(api, x, asked) == [x.stops[3]]
    alight(api, x, two.people, 3, 13000)
    route(api, x, 409, "INVALID_TRIP_STATUS")


def test_route_skips_a_party_that_left(api, asked):
    x = make_trip(api, [2], [3])
    api.sql("update trip_parties set left_at = now() where trip_party_id = %s", x.calls[0].party)
    assert goals(api, x, asked) == [x.stops[1], x.stops[3]]


def test_route_without_anyone_left(api, asked):
    x = make_trip(api, [2])
    arrive(api, x)
    absent(api, x, x.calls[0], x.people)
    route(api, x, 409, "INVALID_TRIP_STATUS")
    assert asked == []


@pytest.mark.parametrize("status", ["COMPLETED", "CANCELED", "INTERRUPTED"])
def test_route_of_a_finished_trip(api, asked, status):
    x = make_trip(api, [2])
    set_status(api, x, status)
    route(api, x, 409, "INVALID_TRIP_STATUS")
    assert asked == []


def test_route_is_only_for_the_assigned_driver(api, asked):
    x = make_trip(api, [2])
    path = f"/driver/trips/{x.id}/route"
    for token in ("", x.people[0].token):
        api("POST", path, token, 401, "UNAUTHORIZED", json=HERE)
    route(api, x, 403, "NOT_ASSIGNED_DRIVER", token=make_shift(api).token)
    api("POST", "/driver/trips/trip_x/route", x.driver.token, 404, "TRIP_NOT_FOUND", json=HERE)
    assert asked == []


@pytest.mark.parametrize("bad", [{"lat": 90.1}, {"lng": -180.1}, {"lat": None}, {"heading_degrees": 361}, {"heading_degrees": -1}])
def test_route_refuses_bad_positions(api, asked, caplog, bad):
    x = make_trip(api, [2])
    route(api, x, 400, "INVALID_REQUEST", json={**HERE, **bad})
    route(api, x, json={**HERE, "heading_degrees": None})
    assert asked[-1].origin.heading_degrees is None
    assert "37.5088" not in caplog.text and "127.0631" not in caplog.text


def test_route_reads_one_moment(api, asked, monkeypatch):
    from dispatch import repository
    x = make_trip(api, [2])
    read = repository.rows

    async def rows(conn, query, *args):
        found = await read(conn, query, *args)
        api.sql("update trip_parties set left_at = now() where trip_party_id = %s", x.calls[0].party)
        return found
    monkeypatch.setattr(repository, "rows", rows)
    assert goals(api, x, asked) == [x.stops[1], x.stops[2]]


def test_times_are_empty_until_they_happen(api):
    x = boarded(api, [2, 3])
    a, b = x.people

    def times():
        data = detail(api, x)
        return data["started_at"], {p["participant_id"]: p["alighted_at"] for s in data["stops"] for p in s["passengers"]}
    assert times() == (None, {a.participant: None, b.participant: None})
    start(api, x)
    started = utc(api.sql("select started_at from trips where trip_id = %s", x.id)[0][0])
    assert times() == (started, {a.participant: None, b.participant: None})
    alight(api, x, [a], 2, 9000)
    alighted = utc(api.sql("select alighted_at from trip_passengers where ride_id = %s", a.ride)[0][0])
    assert times() == (started, {a.participant: alighted, b.participant: None})


def test_canceled_trip_does_not_show_the_new_times(api):
    x = riding(api, [2])
    set_status(api, x, "CANCELED")
    data = detail(api, x)
    assert data["started_at"] is None and data["stops"] == [] and "alighted_at" not in str(data)


def test_a_new_key_does_not_repeat_what_is_done(api):
    x = riding(api, [2], [2])
    one, two = x.calls
    alight(api, x, one.people, 2, 9000)
    before = snapshot(api, x)
    alight(api, x, one.people, 2, 9000, 409, "PASSENGER_NOT_ON_BOARD")
    assert snapshot(api, x) == before
    alight(api, x, two.people, 2, 9000)
    complete(api, x, 9000)
    before = snapshot(api, x)
    alight(api, x, two.people, 2, 9000, 409, "INVALID_STOP_SEQUENCE")
    complete(api, x, 9000, 409, "STATE_VERSION_CONFLICT")
    assert snapshot(api, x) == before
