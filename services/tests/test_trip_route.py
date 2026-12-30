import asyncio
from itertools import count

import psycopg
import pytest
from test_boarding import make_shift
from test_trips import absent, alight, arrive, board, boarded, complete, make_solo, make_trip, riding, snapshot, start, utc

from core.db import db
from dispatch import via
from navigation.schemas import Leg, Maneuver, RouteOut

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


VIA = (37.51, 127.09)


def go_via(api, x):
    make_solo(api, x.calls[0].id, 3)
    api.sql("update calls set via = st_setsrid(st_makepoint(%s, %s), 4326)::geography, via_name = '잠실역' where call_id = %s", VIA[1], VIA[0], x.calls[0].id)


def report(api, x, lat=VIA[0], lng=VIA[1], accuracy=8, at=None):
    at = at or api.sql("select clock_timestamp()")[0][0]

    async def go():
        async with await psycopg.AsyncConnection.connect(api.conn.info.dsn, password=api.conn.info.password) as conn:
            await via.note_passed(conn, x.driver.shift, {"recorded_at": at, "lat": lat, "lng": lng, "accuracy_meters": accuracy})
    asyncio.run(go())
    return api.sql("select count(*) from trip_events where trip_id = %s and event_type = 'VIA_PASSED'", x.id)[0][0]


def test_route_goes_through_the_waypoint_only_until_it_is_passed(api, asked):
    x = make_trip(api, [2])
    go_via(api, x)
    assert goals(api, x, asked) == [x.stops[1], "via", x.stops[2]]
    arrive(api, x)
    assert goals(api, x, asked) == ["via", x.stops[2]]
    board(api, x, x.calls[0])
    assert report(api, x) == 0  # 출발하기 전에 지나간 것은 들른 것이 아니다
    start(api, x)
    assert report(api, x, lat=VIA[0] + 0.0011) == 0 and report(api, x, accuracy=51) == 0
    assert goals(api, x, asked) == ["via", x.stops[2]]
    assert report(api, x, lat=VIA[0] + 0.002) == 0  # 가까이 간 적이 없다
    assert report(api, x, lat=VIA[0] + 0.0008) == 0 and report(api, x, lat=VIA[0] + 0.0013) == 0
    assert goals(api, x, asked) == ["via", x.stops[2]]  # 도착 직전에 다시 찾아도 빠지지 않는다
    assert report(api, x, lat=VIA[0] - 0.002, accuracy=51) == 0
    assert report(api, x, lat=VIA[0] - 0.002) == 1 and report(api, x) == 1
    assert goals(api, x, asked) == [x.stops[2]]
    data = detail(api, x)
    assert data["via"] == {"name": "잠실역", "lat": VIA[0], "lng": VIA[1], "is_passed": True}
    assert (len(data["stops"]), data["passenger_count"]) == (2, 3)


def test_a_late_sample_from_before_the_approach_does_not_pass_the_waypoint(api):
    x = riding(api, [2])
    go_via(api, x)
    before = api.sql("select clock_timestamp()")[0][0]
    assert report(api, x) == 0
    assert report(api, x, lat=VIA[0] + 0.002, at=before) == 0
    assert report(api, x, lat=VIA[0] + 0.002) == 1


def test_driver_can_say_the_waypoint_is_passed(api, asked):
    x = make_trip(api, [2])
    path = f"/driver/trips/{x.id}/via-pass"
    go_via(api, x)
    arrive(api, x)
    board(api, x, x.calls[0])
    api("POST", path, x.driver.token, 409, "INVALID_TRIP_STATUS")
    start(api, x)
    api("POST", path, None, 401, "UNAUTHORIZED")
    api("POST", path, make_shift(api).token, 403, "NOT_ASSIGNED_DRIVER")
    api("POST", "/driver/trips/trip_x/via-pass", x.driver.token, 404, "TRIP_NOT_FOUND")
    assert detail(api, x)["via"]["is_passed"] is False and goals(api, x, asked) == ["via", x.stops[2]]
    done = {"trip_id": x.id, "via": {"name": "잠실역", "lat": VIA[0], "lng": VIA[1], "is_passed": True}}
    assert api("POST", path, x.driver.token) == api("POST", path, x.driver.token) == done
    assert report(api, x) == 1 and detail(api, x)["via"] == done["via"] and goals(api, x, asked) == [x.stops[2]]


def test_a_trip_without_a_waypoint_has_nothing_to_pass(api):
    x = riding(api, [2])
    api("POST", f"/driver/trips/{x.id}/via-pass", x.driver.token, 404, "VIA_NOT_FOUND")


def test_other_trips_have_no_waypoint(api, asked):
    x = make_trip(api, [2], [3])
    assert detail(api, x)["via"] is None and goals(api, x, asked) == [x.stops[1], x.stops[2], x.stops[3]]
    go_via(api, x)
    set_status(api, x, "CANCELED")
    assert detail(api, x)["via"] is None


def test_the_waypoint_is_not_shown_as_a_stop(api, monkeypatch):
    x = make_trip(api, [2])
    go_via(api, x)

    async def calculate(body, now=None):
        names = [p.point_id for p in (body.origin, *body.waypoints, body.destination)]
        return RouteOut(status="OK", distance_meters=600, duration_seconds=60,
                        legs=[Leg(from_=a, to=b, distance_meters=n * 100, duration_seconds=n * 10) for n, (a, b) in enumerate(zip(names, names[1:]), 1)],
                        maneuvers=[Maneuver(type="arrive", name="", lat=37.5, lng=127, along_meters=n, point_id=p) for n, p in enumerate(names[1:])])
    monkeypatch.setattr("navigation.service.calculate_route", calculate)
    data = route(api, x)
    assert data["legs"] == [{"from": "start", "to": x.stops[1], "distance_meters": 100, "duration_seconds": 10},
                            {"from": x.stops[1], "to": x.stops[2], "distance_meters": 500, "duration_seconds": 50}]
    assert [m["point_id"] for m in data["maneuvers"]] == [x.stops[1], x.stops[2]] and data["distance_meters"] == 600


def test_the_waypoint_is_passed_once_even_when_the_driver_says_so_meanwhile(api, monkeypatch):
    x = riding(api, [2])
    go_via(api, x)
    assert report(api, x) == 0
    row = via.repo.row

    async def slow(*args):
        found = await row(*args)
        api.sql("insert into trip_events (trip_id, event_type, actor) values (%s, 'VIA_PASSED', 'DRIVER')", x.id)
        return found
    monkeypatch.setattr(via.repo, "row", slow)
    assert report(api, x, lat=VIA[0] + 0.002) == 1
