import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import count

import pytest
from test_boarding import events
from test_passenger_route import ago, locate, look, nav, set_boarded  # noqa: F401
from test_saved_places import names
from test_trip_estimates import solo
from test_trips import alight, assert_versions_match_events, complete, interrupt, snapshot

from core.db import db
from core.http import utc_z
from dispatch import repository
from fares import quotes
from navigation.schemas import Coordinate, Leg, RouteOut

_numbers = count(950000)
HERE = (37.52, 127.06)
OLD = {"name": "예전 집", "address": "서울 송파구 옛길 1", "lat": 37.5154, "lng": 127.0731}
NEW = {"name": "새 집", "address": "서울 마포구 새길 2", "lat": 37.5512, "lng": 127.0134}
OTHER = {"name": "회사", "address": "서울 중구 큰길 3", "lat": 37.5623, "lng": 126.9845}
SECRETS = ("새길", "옛길", "큰길", "37.55", "127.01", "37.56", "126.98", "37.52", "127.06", "37.5154", "127.0731")
CHANGED = "trip.destination_changed"
INVALID, LOCKED, BLOCKED = "INVALID_TRIP_STATUS", "POOL_DESTINATION_LOCKED", "DESTINATION_CHANGE_UNAVAILABLE"


@pytest.fixture(autouse=True)
def own_numbers(monkeypatch):
    monkeypatch.setattr("test_boarding.numbers", _numbers)


@pytest.fixture
def road(monkeypatch):
    class Road:
        asked, status, during, idle = [], "OK", None, []

    async def calculate_route(req):
        Road.asked.append(req)
        stats = db.get_stats()
        Road.idle.append(stats["pool_available"] == stats["pool_size"])
        if Road.during:
            await asyncio.to_thread(Road.during)
        if Road.status != "OK":
            return RouteOut(status=Road.status)
        meters = 7000 if req.destination.lat == NEW["lat"] else 9000
        return RouteOut(
            status="OK",
            distance_meters=3000 + meters,
            duration_seconds=1200,
            legs=[
                Leg(from_="pickup", to="vehicle", distance_meters=3000, duration_seconds=300),
                Leg(from_="vehicle", to="destination", distance_meters=meters, duration_seconds=900),
            ],
            polyline=[Coordinate(lat=38.5, lng=-120.2), Coordinate(lat=40.7, lng=-120.95), Coordinate(lat=43.252, lng=-126.453)],
        )

    Road.asked, Road.idle = [], []
    monkeypatch.setattr(quotes, "calculate_route", calculate_route)
    return Road


@pytest.fixture
def trip(api, road, monkeypatch):
    x = solo(api, fare_est=15000)
    x.me, x.call = x.people[0], x.calls[0].id
    api.sql(
        "update party_members set dropoff_name = %s, dropoff_address = %s, dropoff = st_setsrid(st_makepoint(%s, %s), 4326)::geography"
        " where participant_id = %s", OLD["name"], OLD["address"], OLD["lng"], OLD["lat"], x.me.participant)
    api.sql("update calls set agreed_cap = 14000 where call_id = %s", x.call)
    set_boarded(api, x, ago(600))
    locate(api, x, lat=HERE[0], lng=HERE[1])
    x.now = datetime.now(timezone.utc)

    async def clock(conn):
        return x.now

    monkeypatch.setattr(repository, "clock", clock)
    return x


def preview(api, x, status=200, error=None, to=NEW, token=None):
    return api("GET", f"/customer/trips/{x.id}/destination-estimate", token or x.me.token, status, error,
               params={"lat": to["lat"], "lng": to["lng"]})


def change(api, x, status=200, error=None, to=NEW, fare=1_000_000, token=None):
    return api("PATCH", f"/customer/trips/{x.id}/destination", token or x.me.token, status, error,
               json={"destination": to, "confirmed_fare_estimate_krw": fare})


def state(api, x):
    return snapshot(api, x), api.sql("select m::text from party_members m where participant_id = %s", x.me.participant)


def told(api, x):
    return [e for e in events(api, x.call, x.driver.shift) if e[0] == CHANGED]


def saved(api, x):
    return api.sql(
        "select s.name, st_y(s.location::geometry), st_x(s.location::geometry), s.eta, m.dropoff_name, m.dropoff_address,"
        " st_y(m.dropoff::geometry), st_x(m.dropoff::geometry), c.fare_est, c.agreed_cap, t.version"
        " from trips t join trip_parties y using (trip_id) join calls c using (call_id) join trip_passengers p using (trip_party_id)"
        " join party_members m using (participant_id) join trip_stops s on s.stop_id = p.dropoff_stop_id where t.trip_id = %s", x.id)[0]


def both(api, x, status, error):
    before = state(api, x)
    preview(api, x, status, error)
    change(api, x, status, error)
    assert state(api, x) == before


def break_trip(api, x, query):
    api.conn.execute(query, {"trip": x.id, "call": x.call, "ride": x.me.ride, "me": x.me.participant, "party": x.calls[0].party, "shift": x.driver.shift})


def test_preview(api, trip, road):
    before = state(api, trip)
    data = preview(api, trip)
    fare = data.pop("fare_estimate_krw")
    assert type(fare) is int and fare > 4800
    assert data == {
        "trip_id": trip.id,
        "current_fare_estimate_krw": 15000,
        "remaining_distance_meters": 7000,
        "remaining_seconds": 900,
        "arrive_at": utc_z(trip.now + timedelta(seconds=900)),
        "polyline": "_p~iF~ps|U_ulLnnqC_mqNvxq`@",
    }
    [asked] = road.asked
    assert [(p.lat, p.lng) for p in (*asked.waypoints, asked.destination)] == [HERE, (NEW["lat"], NEW["lng"])]
    assert road.idle == [True]
    assert state(api, trip) == before


def test_preview_does_not_know_the_current_fare(api, trip):
    api.sql("update calls set fare_est = null where call_id = %s", trip.call)
    assert preview(api, trip)["current_fare_estimate_krw"] is None


def test_strangers_are_refused(api, trip, road):
    stranger = solo(api).people[0].token
    before = state(api, trip)
    for ask in (preview, change):
        ask(api, trip, 401, "UNAUTHORIZED", token=trip.driver.token)
        ask(api, trip, 403, "NOT_TRIP_PASSENGER", token=stranger)
    api("GET", "/customer/trips/trip_x/destination-estimate?lat=37.5&lng=127", trip.me.token, 404, "TRIP_NOT_FOUND")
    api("PATCH", "/customer/trips/trip_x/destination", trip.me.token, 404, "TRIP_NOT_FOUND",
        json={"destination": NEW, "confirmed_fare_estimate_krw": 1})
    assert state(api, trip) == before and not road.asked


POOL = "update calls set mode = 'EXTERNAL_POOL' where call_id = %(call)s;"
VIA = "update calls set via = origin, via_name = '들를 곳' where call_id = %(call)s;"
LARGE = "update call_conditions set taxi_type = 'LARGE' where call_id = %(call)s;"
NO_CAR = "delete from dispatch_presence where shift_id = %(shift)s;"
WAITING = "update trip_passengers set status = 'WAITING' where ride_id = %(ride)s;"
LEFT = "update trip_parties set left_at = now() where trip_id = %(trip)s;"


@pytest.mark.parametrize("query, status, error", [
    (LEFT, 403, "NOT_TRIP_PASSENGER"),
    ("update party_members set invite_status = 'PENDING' where participant_id = %(me)s", 403, "NOT_TRIP_PASSENGER"),
    ("update trips set status = 'ASSIGNED' where trip_id = %(trip)s", 409, INVALID),
    ("update trips set status = 'COMPLETED' where trip_id = %(trip)s", 409, INVALID),
    ("update trips set status = 'INTERRUPTED' where trip_id = %(trip)s", 409, INVALID),
    (WAITING, 409, INVALID),
    ("update trip_passengers set status = 'ALIGHTED' where ride_id = %(ride)s", 409, INVALID),
    ("update trip_passengers set dropoff_stop_id = null where ride_id = %(ride)s", 409, INVALID),
    (POOL, 403, LOCKED),
    ("update calls set mode = 'PARTY_ONLY' where call_id = %(call)s", 403, LOCKED),
    (LARGE, 409, BLOCKED),
    ("update call_conditions set taxi_type = 'DELUXE' where call_id = %(call)s", 409, BLOCKED),
    (VIA, 409, BLOCKED),
    (NO_CAR, 503, "ROUTE_UNAVAILABLE"),
    ("update dispatch_presence set recorded_at = now() - interval '61 seconds' where shift_id = %(shift)s", 503, "ROUTE_UNAVAILABLE"),
    ("update trip_passengers set boarded_at = now() where ride_id = %(ride)s", 503, "ROUTE_UNAVAILABLE"),
    (LEFT + WAITING, 403, "NOT_TRIP_PASSENGER"),
    (WAITING + POOL, 409, INVALID),
    (POOL + VIA, 403, LOCKED),
    (VIA + NO_CAR, 409, BLOCKED),
])
def test_refused_before_the_route_is_calculated(api, trip, road, query, status, error):
    for part in filter(None, query.split(";")):
        break_trip(api, trip, part)
    both(api, trip, status, error)
    assert not road.asked


def test_messages_tell_why_it_is_blocked(api, trip):
    def message():
        res = api.client.get(f"/api/v1/customer/trips/{trip.id}/destination-estimate", params={"lat": 37.5, "lng": 127},
                             headers={"Authorization": f"Bearer {trip.me.token}"})
        return res.json()["message"]
    break_trip(api, trip, VIA)
    assert "경유지" in message()
    break_trip(api, trip, LARGE)
    assert "일반 택시" in message()


@pytest.mark.parametrize("found, status, error", [
    ("NO_ROUTE", 422, "OUT_OF_SERVICE_AREA"), ("TIMEOUT", 503, "ROUTE_UNAVAILABLE"), ("ERROR", 503, "ROUTE_UNAVAILABLE")])
def test_route_not_found(api, trip, road, found, status, error):
    road.status = found
    both(api, trip, status, error)


@pytest.mark.parametrize("lat, lng", [
    ("NaN", "127"), ("37.5", "NaN"), ("Infinity", "127"), ("37.5", "-Infinity"), ("90.1", "127"), ("37.5", "180.1"), ('"가"', "127"), ("null", "127")])
def test_bad_positions(api, trip, road, lat, lng):
    before = state(api, trip)
    for trip_id in (trip.id, "trip_x"):
        api("GET", f"/customer/trips/{trip_id}/destination-estimate?lat={lat}&lng={lng}", trip.me.token, 400, "INVALID_REQUEST")
        api("PATCH", f"/customer/trips/{trip_id}/destination", trip.me.token, 400, "INVALID_REQUEST", headers={"Content-Type": "application/json"},
            content=f'{{"destination": {{"name": "a", "address": "b", "lat": {lat}, "lng": {lng}}}, "confirmed_fare_estimate_krw": 9000}}')
    api("GET", f"/customer/trips/{trip.id}/destination-estimate?lat=37.5", trip.me.token, 400, "INVALID_REQUEST")
    assert state(api, trip) == before and not road.asked


@pytest.mark.parametrize("fare", ["-1", "NaN", "Infinity", "1.5", '"9000"', "null", "true", "99999999999"])
def test_bad_fares(api, trip, road, fare):
    before = state(api, trip)
    api("PATCH", f"/customer/trips/{trip.id}/destination", trip.me.token, 400, "INVALID_REQUEST", headers={"Content-Type": "application/json"},
        content=f'{{"destination": {json.dumps(NEW)}, "confirmed_fare_estimate_krw": {fare}}}')
    assert state(api, trip) == before and not road.asked


@pytest.mark.parametrize("empty", [{"name": " "}, {"address": ""}])
def test_a_place_needs_a_name_and_an_address(api, trip, empty):
    change(api, trip, 400, "INVALID_REQUEST", to={**NEW, **empty})


@pytest.mark.parametrize("over, is_changed", [(-300, True), (0, True), (1, True), (500, True), (501, False)])
def test_fare_may_rise_by_500(api, trip, over, is_changed):
    fare = preview(api, trip)["fare_estimate_krw"]
    before = state(api, trip)
    if not is_changed:
        change(api, trip, 409, "FARE_ESTIMATE_CHANGED", fare=fare - over)
        assert state(api, trip) == before
        return
    data = change(api, trip, fare=fare - over)
    assert data["fare_estimate_krw"] == min(fare, fare - over)
    assert saved(api, trip)[8] == min(fare, fare - over)


def test_what_is_saved(api, trip, road):
    stops = "select stop_id, sequence, kind, status, arrived_at, meter_total from trip_stops where trip_id = %s order by sequence"
    rides = "select r::text from trip_passengers r where trip_party_id = %s"
    pickup = "select s::text from trip_stops s where trip_id = %s and kind = 'PICKUP'"
    calls = "select to_jsonb(c) - 'fare_est' - 'agreed_cap' - 'state_version' from calls c where call_id = %s"
    asked = ((stops, trip.id), (rides, trip.calls[0].party), (pickup, trip.id), (calls, trip.call))
    before = [api.sql(q, i) for q, i in asked]
    old_version = saved(api, trip)[-1]
    fare = preview(api, trip)["fare_estimate_krw"]
    eta = trip.now + timedelta(seconds=900)
    road.idle.clear()
    assert change(api, trip, fare=fare) == {"trip_id": trip.id, "destination": NEW, "fare_estimate_krw": fare, "arrive_at": utc_z(eta)}
    assert road.idle == [True]
    place = (NEW["name"], NEW["lat"], NEW["lng"])
    assert saved(api, trip) == (*place, eta, NEW["name"], NEW["address"], *place[1:], fare, None, old_version + 1)
    assert [api.sql(q, i) for q, i in asked] == before
    assert api.sql("select ride_id, reason, actor, occurred_at from trip_events where trip_id = %s and event_type = 'DESTINATION_CHANGED'", trip.id) == [
        (trip.me.ride, None, "CUSTOMER", trip.now)]


def test_each_change_is_told_to_the_call_and_the_shift(api, trip):
    data = {"trip_id": trip.id, "arrive_at": utc_z(trip.now + timedelta(seconds=900))}
    want = []
    for place in (NEW, OTHER, NEW):
        change(api, trip, to=place)
        want += 2 * [{**data, "destination": {"sequence": 2, "name": place["name"], "lat": place["lat"], "lng": place["lng"]}}]
        assert [e[3] for e in told(api, trip)] == want
    assert [e[1] for e in told(api, trip)] == ["CALL", "SHIFT"] * 3
    assert_versions_match_events(api, trip)


@pytest.mark.parametrize("trouble", ["none", "no car", "no route", "fare rose"])
def test_the_same_request_again(api, trip, road, trouble):
    fare = preview(api, trip)["fare_estimate_krw"]
    first = change(api, trip, fare=fare)
    before = state(api, trip)
    road.asked.clear()
    if trouble == "no car":
        break_trip(api, trip, NO_CAR)
    if trouble == "no route":
        road.status = "ERROR"
    if trouble == "fare rose":
        trip.now += timedelta(hours=1)
    assert change(api, trip, fare=fare) == first
    assert state(api, trip) == before and not road.asked


@pytest.mark.parametrize("different", [{"address": "서울 마포구 새길 3"}, {"name": "새 집 앞"}, {"lat": 37.5513}, {"lng": 127.0135}])
def test_any_difference_is_a_change(api, trip, road, different):
    change(api, trip)
    road.asked.clear()
    assert change(api, trip, to={**NEW, **different})["destination"] == {**NEW, **different}
    assert len(road.asked) == 1 and len(told(api, trip)) == 4


@pytest.mark.parametrize("missing", [
    "update calls set fare_est = null where call_id = %(call)s",
    "update trip_stops set eta = null where trip_id = %(trip)s"])
def test_same_place_without_saved_values_is_calculated(api, trip, road, missing):
    break_trip(api, trip, missing)
    assert change(api, trip, to=OLD)["fare_estimate_krw"] > 0
    assert len(road.asked) == 1 and len(told(api, trip)) == 2


@pytest.mark.parametrize("ask", [preview, change])
@pytest.mark.parametrize("end", ["alight", "interrupt"])
def test_ride_ends_while_calculating(api, trip, road, ask, end):
    after = []

    def finish():
        if end == "alight":
            alight(api, trip, [trip.me], 2, 9000)
        else:
            interrupt(api, trip, 9000)
        after.append(state(api, trip))
    road.during = finish
    assert ask(api, trip, 409, INVALID) is None
    assert after == [state(api, trip)]


@pytest.mark.parametrize("ask", [preview, change])
@pytest.mark.parametrize("query, status, error", [(LEFT, 403, "NOT_TRIP_PASSENGER"), (POOL, 403, LOCKED), (VIA, 409, BLOCKED)])
def test_rules_are_checked_again(api, trip, road, ask, query, status, error):
    road.during = lambda: break_trip(api, trip, query)
    ask(api, trip, status, error)
    assert api.sql("select dropoff_name from party_members where participant_id = %s", trip.me.participant) == [(OLD["name"],)]
    assert told(api, trip) == []


def change_together(api, trip, road, *places):
    gate = threading.Barrier(len(places), timeout=20)
    road.during = gate.wait
    with ThreadPoolExecutor(len(places)) as pool:
        return list(pool.map(lambda place: change(api, trip, to=place), places))


def test_the_same_request_at_the_same_time(api, trip, road):
    old_version = saved(api, trip)[-1]
    one, two = change_together(api, trip, road, NEW, NEW)
    assert one == two and len(road.asked) == 2
    assert saved(api, trip)[-1] == old_version + 1 and len(told(api, trip)) == 2
    assert api.sql("select count(*) from trip_events where trip_id = %s and event_type = 'DESTINATION_CHANGED'", trip.id) == [(1,)]


def test_two_destinations_at_the_same_time(api, trip, road):
    old_version = saved(api, trip)[-1]
    answers = change_together(api, trip, road, NEW, OTHER)
    stop, lat, lng, _, name, address, my_lat, my_lng, fare, cap, version = saved(api, trip)
    [last] = [a for a in answers if a["destination"]["name"] == name]
    assert last["destination"] == {"name": stop, "address": address, "lat": lat, "lng": lng}
    assert (my_lat, my_lng, fare, cap, version) == (lat, lng, last["fare_estimate_krw"], None, old_version + 2)
    assert len({a["fare_estimate_krw"] for a in answers}) == 2
    assert len(told(api, trip)) == 4 and told(api, trip)[-1][3]["destination"]["name"] == name


def test_nothing_is_left_when_an_event_fails(api, trip, monkeypatch):
    before, sent, add_event = state(api, trip), [], repository.add_event

    async def fail_on_shift(conn, type, scope, *rest):
        if scope == "SHIFT":
            raise RuntimeError("저장 실패")
        await add_event(conn, type, scope, *rest)
        sent.append((type, scope))
    monkeypatch.setattr(repository, "add_event", fail_on_shift)
    change(api, trip, 500, "INTERNAL_SERVER_ERROR")
    assert sent == [(CHANGED, "CALL")]
    assert state(api, trip) == before


def test_the_ride_goes_on_to_the_new_destination(api, trip, nav):  # noqa: F811
    look(api, trip, trip.me)
    fare = change(api, trip)["fare_estimate_krw"]

    seen = look(api, trip, trip.me)
    assert len(nav.asked) == 2 and (nav.asked[1].destination.lat, nav.asked[1].destination.lng) == (NEW["lat"], NEW["lng"])
    assert seen["polyline"] and (seen["stops"][-1]["name"], seen["my_provisional_fare_krw"]) == (NEW["name"], fare)

    [stop] = [s for s in api("GET", f"/driver/trips/{trip.id}", trip.driver.token)["stops"] if s["kind"] == "DROPOFF"]
    assert (stop["stop_id"], stop["sequence"], stop["name"], stop["lat"], stop["lng"]) == (trip.stops[2], 2, NEW["name"], NEW["lat"], NEW["lng"])
    assert stop["arrive_at"] == utc_z(trip.now + timedelta(seconds=900))
    api("POST", f"/driver/trips/{trip.id}/route", trip.driver.token, json={"lat": 37.52, "lng": 127.06})
    assert (nav.asked[2].destination.lat, nav.asked[2].destination.lng) == (NEW["lat"], NEW["lng"])

    alight(api, trip, [trip.me], 2, 12000)
    complete(api, trip, 12000)
    [past] = api("GET", "/customer/trips", trip.me.token)["items"]
    assert past["destination_name"] == NEW["name"]
    assert sorted(names(api, trip.me)) == sorted([NEW["name"], "잠실"])


def test_logs_and_errors_have_no_places(api, trip, road, caplog):
    texts = []

    def ask(method, path, **kw):
        res = api.client.request(method, f"/api/v1/customer/trips/{trip.id}/{path}", headers={"Authorization": f"Bearer {trip.me.token}"}, **kw)
        texts.append(res.text) if res.status_code != 200 else None
        return res.status_code

    def ask_both(place=NEW, fare=1_000_000):
        return (ask("GET", "destination-estimate", params={"lat": place["lat"], "lng": place["lng"]}),
                ask("PATCH", "destination", json={"destination": place, "confirmed_fare_estimate_krw": fare}))
    assert ask_both({**NEW, "lat": 137.5512}) == (400, 400)
    assert ask_both(fare=0) == (200, 409)
    for road.status, status in (("NO_ROUTE", 422), ("ERROR", 503)):
        assert ask_both() == (status, status)
    road.status = "OK"
    assert ask_both() == (200, 200)
    break_trip(api, trip, NO_CAR)
    assert ask_both(OTHER) == (503, 503)
    break_trip(api, trip, VIA)
    assert ask_both() == (409, 409)
    logged = [r.getMessage() for r in caplog.records if not r.name.startswith("httpx")]
    assert len(texts) == 11 and any("400" in line for line in logged)
    assert not [s for s in SECRETS for line in (*texts, *logged) if s in line]
