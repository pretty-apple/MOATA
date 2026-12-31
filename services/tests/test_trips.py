import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import count
from types import SimpleNamespace

import pytest
from test_boarding import POINT, add, events, key, make_call, make_shift
from test_drivers import operator  # noqa: F401

VERSION = 12
MINUTE = timedelta(minutes=1)
numbers = count(100000)


@pytest.fixture(autouse=True)
def own_numbers(monkeypatch):
    monkeypatch.setattr("test_boarding.numbers", numbers)


def make_trip(api, *parties, pickup_at=None, deadline=None, bay=None):
    now = datetime.now(timezone.utc)
    driver = make_shift(api)
    api.sql("update shifts set duty_status = 'ASSIGNED', state_version = %s where shift_id = %s", VERSION, driver.shift)
    proposal = add(api, "proposals", shift_id=driver.shift, pickup_at=pickup_at or now, expires_at=now, status="CONFIRMED", route_plan="{}", entrance="동문")
    if bay is None:
        zone = add(api, "zones", event_venue_id=add(api, "event_venues", name="잠실종합운동장"), name="B구역", location=POINT, status="OPEN", sign_text="동문")
        bay = add(api, "bays", zone_id=zone, bay_no="3", status="OPEN")
    add(api, "reservations", bay_id=bay, proposal_id=proposal, start_at=now, end_at=now + 5 * MINUTE, seat_count=3, status="RESERVED", expires_at=now)
    trip = add(api, "trips", shift_id=driver.shift, final_proposal_id=proposal, plate_shown=driver.plate, boarding_deadline_at=deadline)
    stops = {1: add(api, "trip_stops", trip_id=trip, sequence=1, kind="PICKUP", name="동문", location=POINT)}
    for n in sorted({n for party in parties for n in party}):
        stops[n] = add(api, "trip_stops", trip_id=trip, sequence=n, kind="DROPOFF", name=f"하차 {n}", location=POINT, eta=now + n * 10 * MINUTE)
    calls = []
    for party in parties:
        call = make_call(api, len(party))
        add(api, "offer_parties", proposal_id=proposal, call_id=call.id, solo_est=15000, pooled_est=9000, detour=0, wait=0)
        call.pin_ref = uuid.uuid4().hex
        call.party = add(api, "trip_parties", trip_id=trip, accepted_proposal_id=proposal, call_id=call.id, pin_ref=call.pin_ref,
                         current_rep_id=call.people[0].participant)
        for who, n in zip(call.people, party):
            who.ride = add(api, "trip_passengers", trip_party_id=call.party, participant_id=who.participant, pickup_stop_id=stops[1], dropoff_stop_id=stops[n])
        calls.append(call)
    return SimpleNamespace(id=trip, driver=driver, bay=bay, proposal=proposal, stops=stops, calls=calls, people=[p for c in calls for p in c.people])


def make_solo(api, call, headcount):
    """단독 호출은 대표 한 명만 저장하고 인원은 신청 조건에 둔다."""
    api.sql("update parties set mode = 'SOLO' where party_id = (select party_id from calls where call_id = %s)", call)
    api.sql("update calls set mode = 'SOLO' where call_id = %s", call)
    api.sql("insert into call_conditions (call_id, ready_at, headcount, taxi_type, wait_limit) values (%s, now(), %s, 'MEDIUM', 15)", call, headcount)


def version(api, x):
    return api.sql("select state_version from shifts where shift_id = %s", x.driver.shift)[0][0]


def place(api, meters):
    lat, lng = api.sql("select st_y(p::geometry), st_x(p::geometry) from st_project(%s::geography, %s, 0) p", POINT, meters)[0]
    return {"lat": lat, "lng": lng}


def arrive(api, x, status=200, error=None, token=None, **kw):
    return api("POST", f"/driver/trips/{x.id}/arrivals", token or x.driver.token, status, error,
               json={"state_version": version(api, x), "bay_id": x.bay, "lat": 37.5154, "lng": 127.0731, "accuracy_meters": 8, **kw})


def snapshot(api, x):
    ids = [c.id for c in x.calls]
    return [api.sql(q, *a) for q, a in (
        ("select t::text from trips t where trip_id = %s", (x.id,)),
        ("select s::text from shifts s where shift_id = %s", (x.driver.shift,)),
        ("select r::text from reservations r where proposal_id = %s", (x.proposal,)),
        ("select s::text from trip_stops s where trip_id = %s order by sequence", (x.id,)),
        ("select s::text from trip_segments s where trip_id = %s order by sequence", (x.id,)),
        ("select p::text from trip_passengers p join trip_parties using (trip_party_id) where trip_id = %s order by ride_id", (x.id,)),
        ("select e::text from trip_events e where trip_id = %s order by event_no", (x.id,)),
        ("select c::text from calls c where call_id = any(%s) order by call_id", (ids,)),
        ("select count(*) from outbox where entity_key = any(%s)", ([x.id, x.driver.shift, *ids],)))]


def together(api, *requests):
    def go(request):
        path, token, body = request
        res = api.client.post("/api/v1" + path, headers={"Authorization": f"Bearer {token}", **key()}, json=body)
        return res.status_code, res.json()
    with ThreadPoolExecutor(len(requests)) as pool:
        return list(pool.map(go, requests))


def sent(api, x):
    return [(e[0], e[2], e[3]) for e in events(api, *[c.id for c in x.calls], x.driver.shift)]


def assert_versions_match_events(api, x):
    for table, column, scope, start, ids in (("calls", "call_id", "CALL", 0, [c.id for c in x.calls]), ("shifts", "shift_id", "SHIFT", VERSION, [x.driver.shift])):
        for i in ids:
            now = api.sql(f"select state_version from {table} where {column} = %s", i)[0][0]
            saved = api.sql("select state_version from outbox where entity_kind = %s and entity_key = %s order by outbox_id", scope, i)
            assert [v for v, in saved] == list(range(start + 1, now + 1))


def test_arrival_is_recorded_once(api):
    x = make_trip(api, [2, 3], [4])
    data = arrive(api, x)
    stop, at = api.sql("select status, arrived_at from trip_stops where stop_id = %s", x.stops[1])[0]
    assert stop == "ARRIVED" and data["arrived_at"] == at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert (data["trip_id"], data["status"], data["state_version"]) == (x.id, "ASSIGNED", VERSION + 1)
    assert api.sql("select status, version from trips where trip_id = %s", x.id) == [("ASSIGNED", 1)]
    end_at = api.sql("select status, end_at - start_at from reservations where proposal_id = %s", x.proposal)
    assert end_at == [("OCCUPIED", 5 * MINUTE)]
    deadline = api.sql("select boarding_deadline_at from trips where trip_id = %s", x.id)[0][0]
    assert deadline == at + 3 * MINUTE
    want = {"trip_id": x.id, "arrived_at": data["arrived_at"], "boarding_deadline_at": deadline.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    assert sorted(e[:2] for e in sent(api, x)) == [("driver.arrived", 1), ("driver.arrived", 1), ("driver.arrived", VERSION + 1)]
    assert all(e[2] == want for e in sent(api, x))
    assert_versions_match_events(api, x)

    before = snapshot(api, x)
    assert arrive(api, x, state_version=VERSION, accuracy_meters=900, **place(api, 5000)) == data
    assert snapshot(api, x) == before
    api.sql("update shifts set state_version = 40 where shift_id = %s", x.driver.shift)
    assert arrive(api, x, state_version=VERSION) == {**data, "state_version": 40}


def test_arrival_needs_the_right_place(api):
    x, far = make_trip(api, [2]), make_trip(api, [2])
    before = snapshot(api, x)
    arrive(api, x, 422, "TOO_FAR_FROM_PICKUP", **place(api, 101))
    arrive(api, x, 422, "TOO_FAR_FROM_PICKUP", accuracy_meters=50.1)
    arrive(api, x, 409, "WRONG_PICKUP_BAY", bay_id=far.bay)
    arrive(api, x, 409, "STATE_VERSION_CONFLICT", state_version=VERSION - 1)
    arrive(api, x, 403, "NOT_ASSIGNED_DRIVER", token=far.driver.token)
    api("POST", "/driver/trips/trip_x/arrivals", x.driver.token, 404, "TRIP_NOT_FOUND",
        json={"state_version": 1, "bay_id": x.bay, "lat": 37.5, "lng": 127, "accuracy_meters": 8})
    assert snapshot(api, x) == before
    arrive(api, x, accuracy_meters=50, **place(api, 99))


NO_PLACE = {"lat": None, "lng": None, "accuracy_meters": None}


@pytest.mark.parametrize("where, reason", [(NO_PLACE, "MANUAL"), ({"accuracy_meters": 900}, "MANUAL"), ({}, None)])
def test_driver_confirms_arrival_without_gps(api, where, reason):
    x = make_trip(api, [2])
    data = arrive(api, x, is_manual=True, **where)
    assert api.sql("select reason from trip_events where trip_id = %s and event_type = 'ARRIVED'", x.id) == [(reason,)]
    assert arrive(api, x, is_manual=True, **where) == data
    board(api, x, x.calls[0])


def test_manual_arrival_does_not_skip_other_checks(api):
    x, other = make_trip(api, [2]), make_trip(api, [2])
    before = snapshot(api, x)
    arrive(api, x, 422, "TOO_FAR_FROM_PICKUP", is_manual=True, **place(api, 101))
    arrive(api, x, 409, "WRONG_PICKUP_BAY", is_manual=True, **NO_PLACE | {"bay_id": other.bay})
    arrive(api, x, 409, "STATE_VERSION_CONFLICT", is_manual=True, **NO_PLACE | {"state_version": VERSION - 1})
    arrive(api, x, 403, "NOT_ASSIGNED_DRIVER", token=other.driver.token, is_manual=True, **NO_PLACE)
    arrive(api, x, 400, "INVALID_REQUEST", **NO_PLACE)
    arrive(api, x, 400, "INVALID_REQUEST", is_manual=True, lat=None)
    assert snapshot(api, x) == before


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-1", '"가"'])
def test_arrival_refuses_bad_accuracy(api, bad):
    refuse_raw(api, f'"lat": 37.5154, "lng": 127.0731, "accuracy_meters": {bad}')


@pytest.mark.parametrize("bad", ['"lat": NaN, "lng": 127.0731', '"lat": 37.5154, "lng": NaN', '"lat": 90.1, "lng": 127.0731', '"lat": 37.5154, "lng": -180.1'])
def test_arrival_refuses_bad_position(api, bad):
    refuse_raw(api, bad + ', "accuracy_meters": 8')


def refuse_raw(api, position):
    x = make_trip(api, [2])
    before = snapshot(api, x)
    api("POST", f"/driver/trips/{x.id}/arrivals", x.driver.token, 400, "INVALID_REQUEST", headers={"Content-Type": "application/json"},
        content=f'{{"state_version": {VERSION}, "bay_id": "{x.bay}", {position}}}')
    assert snapshot(api, x) == before


@pytest.mark.parametrize("confirmed", [None, "2026-12-28T13:18:00Z"])
@pytest.mark.parametrize("arrived, deadline", [("22:14", "22:18"), ("22:16", "22:19")])
def test_boarding_deadline(api, monkeypatch, arrived, deadline, confirmed):
    def at(clock):
        return datetime.fromisoformat(f"2026-12-28T{clock}:00+09:00")

    async def clock(conn):
        return at(arrived)
    from dispatch import repository
    monkeypatch.setattr(repository, "clock", clock)
    x = make_trip(api, [2], pickup_at=at("22:15"), deadline=confirmed)
    arrive(api, x)
    assert api.sql("select boarding_deadline_at from trips where trip_id = %s", x.id) == [(at(deadline),)]

    async def later(conn):
        return at("22:17")
    monkeypatch.setattr(repository, "clock", later)
    arrive(api, x)
    assert api.sql("select boarding_deadline_at from trips where trip_id = %s", x.id) == [(at(deadline),)]


def test_arrival_waits_for_the_car_in_the_bay(api):
    first = make_trip(api, [2])
    arrive(api, first)
    api.sql("update reservations set start_at = now() - interval '9 minutes', end_at = now() - interval '4 minutes' where proposal_id = %s", first.proposal)
    x = make_trip(api, [2], bay=first.bay)
    before = snapshot(api, x)
    res = api.client.post(f"/api/v1/driver/trips/{x.id}/arrivals", headers={"Authorization": f"Bearer {x.driver.token}"},
                          json={"state_version": VERSION, "bay_id": x.bay, "lat": 37.5154, "lng": 127.0731, "accuracy_meters": 8})
    assert (res.status_code, res.json()["error"], res.json()["message"]) == (409, "WRONG_PICKUP_BAY", "다른 차량이 사용 중인 정차 칸입니다.")
    assert snapshot(api, x) == before
    api.sql("update reservations set status = 'RELEASED' where proposal_id = %s", first.proposal)
    arrive(api, x)


def test_arrivals_at_the_same_time(api):
    x = make_trip(api, [2], [3])
    body = {"state_version": VERSION, "bay_id": x.bay, "lat": 37.5154, "lng": 127.0731, "accuracy_meters": 8}
    done = together(api, *[(f"/driver/trips/{x.id}/arrivals", x.driver.token, body)] * 4)
    assert [s for s, _ in done] == [200] * 4 and len({str(b["data"]) for _, b in done}) == 1
    assert len(sent(api, x)) == 3
    assert_versions_match_events(api, x)


def test_two_cars_reach_one_bay_at_the_same_time(api):
    for _ in range(5):
        first = make_trip(api, [2])
        api.sql("update reservations set start_at = start_at - interval '9 minutes', end_at = end_at - interval '9 minutes' where proposal_id = %s", first.proposal)
        cars = [first, make_trip(api, [2], bay=first.bay)]
        body = {"state_version": VERSION, "bay_id": first.bay, "lat": 37.5154, "lng": 127.0731, "accuracy_meters": 8}
        done = together(api, *[(f"/driver/trips/{x.id}/arrivals", x.driver.token, body) for x in cars])
        assert sorted((s, b["error"]) for s, b in done) == [(200, None), (409, "WRONG_PICKUP_BAY")]
        assert api.sql("select count(*) from reservations where bay_id = %s and status = 'OCCUPIED'", first.bay) == [(1,)]


def test_boarding_opens_after_arrival(api):
    x = make_trip(api, [2])
    board(api, x, x.calls[0], status=409, error="DRIVER_NOT_ARRIVED")
    arrive(api, x)
    board(api, x, x.calls[0])


def board(api, x, call, people=None, status=200, error=None):
    from core.pin import boarding_pin
    return api("POST", f"/driver/calls/{call.id}/boarding", x.driver.token, status, error,
               json={"trip_id": x.id, "pin": boarding_pin(call.pin_ref), "participant_ids": [p.participant for p in people or call.people]})


def absent(api, x, call, people):
    api.sql("update trips set boarding_deadline_at = now() - interval '1 second' where trip_id = %s", x.id)
    api("POST", f"/driver/calls/{call.id}/no-show", x.driver.token,
        json={"trip_id": x.id, "participant_ids": [p.participant for p in people], "is_contact_attempted": True})


def start(api, x, status=200, error=None, token=None, **kw):
    return api("POST", f"/driver/trips/{x.id}/start", token or x.driver.token, status, error, json={"state_version": version(api, x), **kw})


def segments(api, x):
    return api.sql("select sequence, from_stop_id, to_stop_id, meter_fare, rider_count, status from trip_segments where trip_id = %s order by sequence", x.id)


def boarded(api, *parties, **kw):
    x = make_trip(api, *parties, **kw)
    arrive(api, x)
    for call in x.calls:
        board(api, x, call)
    return x


def test_start(api):
    x = boarded(api, [2, 3], [4])
    data = start(api, x)
    started_at, status = api.sql("select started_at, status from trips where trip_id = %s", x.id)[0]
    eta = api.sql("select eta from trip_stops where stop_id = %s", x.stops[2])[0][0]
    assert data == {"trip_id": x.id, "status": "IN_PROGRESS", "duty_status": "ON_TRIP", "started_at": utc(started_at),
                    "next_stop": {"sequence": 2, "name": "하차 2", "arrive_at": utc(eta)}, "state_version": version(api, x)}
    assert status == "IN_PROGRESS" and api.sql("select duty_status from shifts where shift_id = %s", x.driver.shift) == [("ON_TRIP",)]
    assert segments(api, x) == [(1, x.stops[1], None, None, 3, "OPEN")]
    assert api.sql("select status, end_at - start_at from reservations where proposal_id = %s", x.proposal) == [("RELEASED", 5 * MINUTE)]
    told = [e for e in events(api, *[c.id for c in x.calls], x.driver.shift) if e[0] == "trip.started"]
    assert sorted(e[1] for e in told) == ["CALL", "CALL", "SHIFT"]
    assert all(e[3] == {"trip_id": x.id, "status": "IN_PROGRESS", "started_at": utc(started_at)} for e in told if e[1] == "CALL")
    assert [e[3]["next_stop"] for e in told if e[1] == "SHIFT"] == [data["next_stop"]]
    assert_versions_match_events(api, x)
    before = snapshot(api, x)
    start(api, x, 409, "STATE_VERSION_CONFLICT")
    assert arrive(api, x)["status"] == "IN_PROGRESS"
    assert snapshot(api, x) == before


def utc(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_start_is_refused(api):
    x = make_trip(api, [2, 2], [3])
    first, second = x.calls
    start(api, x, 409, "BOARDING_NOT_COMPLETED")
    arrive(api, x)
    board(api, x, first)
    before = snapshot(api, x)
    start(api, x, 409, "BOARDING_NOT_COMPLETED")
    start(api, x, 409, "STATE_VERSION_CONFLICT", state_version=VERSION)
    start(api, x, 403, "NOT_ASSIGNED_DRIVER", token=make_shift(api).token)
    api("POST", "/driver/trips/trip_x/start", x.driver.token, 404, "TRIP_NOT_FOUND", json={"state_version": 1})
    api("POST", f"/driver/trips/{x.id}/start", x.driver.token, 400, "INVALID_REQUEST", json={})
    assert snapshot(api, x) == before
    board(api, x, second)
    start(api, x)


def test_start_needs_someone_and_a_representative(api):
    x = make_trip(api, [2, 2])
    arrive(api, x)
    absent(api, x, x.calls[0], x.people)
    before = snapshot(api, x)
    start(api, x, 409, "NO_PASSENGER_BOARDED")
    assert snapshot(api, x) == before

    x = make_trip(api, [2, 2])
    arrive(api, x)
    absent(api, x, x.calls[0], x.people[:1])
    board(api, x, x.calls[0], x.people[1:])
    before = snapshot(api, x)
    start(api, x, 409, "REPRESENTATIVE_NOT_CONFIRMED")
    assert snapshot(api, x) == before
    api.sql("update trip_parties set current_rep_id = %s where trip_party_id = %s", x.people[1].participant, x.calls[0].party)
    start(api, x)
    assert segments(api, x)[0][4] == 1


def test_start_skips_stops_nobody_rides_to(api):
    x = make_trip(api, [2], [3, 4])
    arrive(api, x)
    absent(api, x, x.calls[0], x.calls[0].people)
    board(api, x, x.calls[1])
    assert start(api, x)["next_stop"]["sequence"] == 3
    assert segments(api, x)[0][4] == 2
    assert api.sql("select status from calls where call_id = %s", x.calls[0].id) == [("NO_SHOW",)]


def test_start_ignores_a_party_that_left(api):
    x = make_trip(api, [2], [3])
    arrive(api, x)
    api.sql("update trip_parties set left_at = now() where trip_party_id = %s", x.calls[0].party)
    board(api, x, x.calls[1])
    before = events(api, x.calls[0].id)
    assert start(api, x)["next_stop"]["sequence"] == 3
    assert segments(api, x)[0][4] == 1 and events(api, x.calls[0].id) == before


def drop_pickup(api, x):
    api.sql("update trip_passengers set pickup_stop_id = null where pickup_stop_id = %s", x.stops[1])
    api.sql("delete from trip_stops where stop_id = %s", x.stops[1])


def test_arrival_needs_a_pickup_stop(api):
    x = make_trip(api, [2])
    drop_pickup(api, x)
    before = snapshot(api, x)
    arrive(api, x, 409, "STATE_VERSION_CONFLICT", state_version=VERSION - 1)
    arrive(api, x, 409, "ASSIGNMENT_NOT_READY")
    assert snapshot(api, x) == before


def test_start_needs_a_pickup_stop(api):
    x = boarded(api, [2])
    drop_pickup(api, x)
    before = snapshot(api, x)
    start(api, x, 409, "ASSIGNMENT_NOT_READY")
    assert snapshot(api, x) == before


@pytest.mark.parametrize("column, stop", [("dropoff_stop_id", "none"), ("dropoff_stop_id", "other"), ("dropoff_stop_id", "pickup"), ("pickup_stop_id", "other")])
def test_start_needs_stops_of_this_trip(api, column, stop):
    x, other = boarded(api, [2], [2, 3]), make_trip(api, [2])
    wrong = {"none": None, "pickup": x.stops[1], "other": other.stops[1 if column == "pickup_stop_id" else 2]}[stop]
    right = api.sql(f"select {column} from trip_passengers where ride_id = %s", x.people[2].ride)[0][0]
    api.sql(f"update trip_passengers set {column} = %s where ride_id = %s", wrong, x.people[2].ride)
    before = snapshot(api, x)
    start(api, x, 409, "ASSIGNMENT_NOT_READY")
    assert snapshot(api, x) == before
    api.sql(f"update trip_passengers set {column} = %s where ride_id = %s", right, x.people[2].ride)
    start(api, x)


def test_start_ignores_the_stop_of_someone_absent(api):
    x = make_trip(api, [2], [3])
    arrive(api, x)
    absent(api, x, x.calls[0], x.calls[0].people)
    board(api, x, x.calls[1])
    api.sql("update trip_passengers set dropoff_stop_id = null where ride_id = %s", x.people[0].ride)
    assert start(api, x)["next_stop"]["sequence"] == 3


def test_starts_at_the_same_time(api):
    x = boarded(api, [2])
    done = together(api, *[(f"/driver/trips/{x.id}/start", x.driver.token, {"state_version": version(api, x)})] * 4)
    assert sorted(s for s, _ in done) == [200, 409, 409, 409]
    assert len(segments(api, x)) == 1
    assert_versions_match_events(api, x)


def alight(api, x, people, stop, meter, status=200, error=None, call=None, token=None, headers=None, **kw):
    call = call or next(c for c in x.calls if people[0] in c.people)
    return api("POST", f"/driver/calls/{call.id}/alighting", token or x.driver.token, status, error, headers=headers or key(),
               json={"trip_id": x.id, "stop_sequence": stop, "participant_ids": [p.participant for p in people], "meter_total_krw": meter, **kw})


def riding(api, *parties):
    x = boarded(api, *parties)
    start(api, x)
    return x


def fares(api, x):
    return [(s[3], s[4], s[5]) for s in segments(api, x)]


def ride_rows(api, x):
    return api.sql("select p.participant_id, p.status, s.sequence, p.alighted_at is not null from trip_passengers p join trip_parties using (trip_party_id)"
                   " join trip_stops s on s.stop_id = p.dropoff_stop_id where s.trip_id = %s order by p.participant_id", x.id)


def early(api, x):
    return api.sql("select ride_id, reason from trip_events where trip_id = %s and event_type = 'EARLY_ALIGHTED' order by event_no", x.id)


def history(api, x):
    return api.sql("select event_type, ride_id, reason, actor from trip_events where trip_id = %s and event_type <> 'BOARDED' order by event_no", x.id)


def completed_stops(api, x, *ids):
    return [e for e in events(api, *ids) if e[0] == "trip.stop_completed"]


def test_alighting_one_by_one(api):
    x = riding(api, [2, 3, 4])
    a, b, c = x.people
    call = x.calls[0]
    data = alight(api, x, [a], 2, 18000)
    at = api.sql("select alighted_at from trip_passengers where ride_id = %s", a.ride)[0][0]
    eta = api.sql("select eta from trip_stops where stop_id = %s", x.stops[3])[0][0]
    assert data == {"call_id": call.id, "call_status": "BOARDED", "passengers": [{"participant_id": a.participant, "status": "ALIGHTED", "alighted_at": utc(at)}],
                    "next_stop": {"sequence": 3, "name": "하차 3", "arrive_at": utc(eta)}, "remaining_passenger_count": 2, "state_version": version(api, x)}
    alight(api, x, [b], 3, 24000)
    assert fares(api, x) == [(18000, 3, "CLOSED"), (6000, 2, "CLOSED"), (None, 1, "OPEN")]
    data = alight(api, x, [c], 4, 25000)
    assert (data["call_status"], data["next_stop"], data["remaining_passenger_count"]) == ("COMPLETED", None, 0)
    assert segments(api, x) == [(1, x.stops[1], x.stops[2], 18000, 3, "CLOSED"), (2, x.stops[2], x.stops[3], 6000, 2, "CLOSED"),
                                (3, x.stops[3], x.stops[4], 1000, 1, "CLOSED")]
    assert api.sql("select sequence, status, meter_total from trip_stops where trip_id = %s and arrived_at is not null order by sequence", x.id) == [
        (1, "ARRIVED", None), (2, "ARRIVED", 18000), (3, "ARRIVED", 24000), (4, "ARRIVED", 25000)]
    assert api.sql("select before_status, after_status, actor from call_events where call_id = %s order by event_no", call.id) == [
        ("CONFIRMED", "BOARDED", "DRIVER"), ("BOARDED", "COMPLETED", "DRIVER")]
    assert api.sql("select status from trips where trip_id = %s", x.id) == [("IN_PROGRESS",)]
    assert early(api, x) == []
    assert len(completed_stops(api, x, call.id)) == len(completed_stops(api, x, x.driver.shift)) == 3
    assert_versions_match_events(api, x)


def test_two_parties_get_off_at_the_same_stop(api):
    x = riding(api, [2, 2], [2, 3])
    one, two = x.calls
    assert alight(api, x, one.people, 2, 18000)["next_stop"]["sequence"] == 2
    assert fares(api, x) == [(18000, 4, "CLOSED"), (None, 2, "OPEN")]
    before = snapshot(api, x)
    alight(api, x, two.people[:1], 2, 18100, 422, "INVALID_METER_TOTAL")
    alight(api, x, two.people[1:], 3, 24000, 409, "INVALID_STOP_SEQUENCE")
    assert snapshot(api, x) == before
    assert alight(api, x, two.people[:1], 2, 18000)["next_stop"]["sequence"] == 3
    assert fares(api, x) == [(18000, 4, "CLOSED"), (None, 1, "OPEN")]
    alight(api, x, two.people[1:], 3, 24000)
    assert fares(api, x) == [(18000, 4, "CLOSED"), (6000, 1, "CLOSED")]
    assert_versions_match_events(api, x)


def test_two_parties_at_the_same_time(api):
    x = riding(api, [2], [2], [3])
    done = together(api, *[(f"/driver/calls/{c.id}/alighting", x.driver.token, {
        "trip_id": x.id, "stop_sequence": 2, "participant_ids": [c.people[0].participant], "meter_total_krw": 9000}) for c in x.calls[:2]])
    assert [s for s, _ in done] == [200, 200]
    assert fares(api, x) == [(9000, 3, "CLOSED"), (None, 1, "OPEN")]
    assert_versions_match_events(api, x)


def test_one_party_splits_at_one_stop(api):
    x = riding(api, [2, 2], [3])
    a, b = x.calls[0].people
    assert alight(api, x, [b], 2, 9000)["call_status"] == "BOARDED"
    assert alight(api, x, [a], 2, 9000)["call_status"] == "COMPLETED"
    told = completed_stops(api, x, x.calls[0].id)
    assert [e[3]["participant_ids"] for e in told] == [[b.participant], [a.participant]]
    assert len(completed_stops(api, x, x.driver.shift)) == 2
    assert fares(api, x) == [(9000, 3, "CLOSED"), (None, 1, "OPEN")]
    assert_versions_match_events(api, x)


def test_alighting_is_refused(api):
    x = riding(api, [2, 3], [4])
    a, b = x.calls[0].people
    other = riding(api, [2])
    before = snapshot(api, x)
    alight(api, x, [a], 3, 18000, 409, "INVALID_STOP_SEQUENCE")
    alight(api, x, [a], 1, 18000, 409, "INVALID_STOP_SEQUENCE")
    alight(api, x, x.calls[1].people, 2, 18000, 409, "PASSENGER_NOT_ON_BOARD", call=x.calls[0])
    alight(api, x, [a], 2, 18000, 403, "NOT_ASSIGNED_DRIVER", token=other.driver.token)
    alight(api, x, [a], 2, 18000, 403, "NOT_ASSIGNED_DRIVER", trip_id=other.id)
    alight(api, x, [a], 2, 18000, 403, "NOT_ASSIGNED_DRIVER", trip_id="trip_x")
    alight(api, x, [a], 2, 18000, 404, "CALL_NOT_FOUND", call=SimpleNamespace(id="call_x"))
    alight(api, x, [a], 2, -1, 400, "INVALID_REQUEST")
    alight(api, x, [a], 2, 2**31, 400, "INVALID_REQUEST")
    alight(api, x, [a], 2, 18000, 400, "INVALID_REQUEST", participant_ids=[])
    alight(api, x, [a], 2, 18000, 400, "INVALID_REQUEST", headers={"X": "1"})
    assert snapshot(api, x) == before
    alight(api, x, [a], 2, 18000)
    before = snapshot(api, x)
    alight(api, x, [a], 2, 18000, 409, "PASSENGER_NOT_ON_BOARD")
    alight(api, x, [b], 3, 17999, 422, "INVALID_METER_TOTAL")
    assert snapshot(api, x) == before


def test_getting_off_early(api):
    x = riding(api, [2, 3], [4])
    a, b = x.calls[0].people
    data = alight(api, x, [a, b], 2, 9000)
    assert (data["call_status"], data["next_stop"]["sequence"], data["remaining_passenger_count"]) == ("COMPLETED", 4, 1)
    assert early(api, x) == [(b.ride, x.stops[3])]
    assert {r[0]: r[2] for r in ride_rows(api, x)} == {a.participant: 2, b.participant: 2, x.people[2].participant: 4}
    alight(api, x, x.calls[1].people, 3, 9500, 409, "INVALID_STOP_SEQUENCE")
    alight(api, x, x.calls[1].people, 4, 12000)
    assert fares(api, x) == [(9000, 3, "CLOSED"), (3000, 1, "CLOSED")]


def test_getting_off_early_after_the_stop_is_closed(api):
    x = riding(api, [2], [3], [4])
    a, b, c = x.people
    alight(api, x, [a], 2, 9000)
    before = snapshot(api, x)
    alight(api, x, [b], 2, 9100, 422, "INVALID_METER_TOTAL")
    alight(api, x, [b], 1, 9000, 409, "INVALID_STOP_SEQUENCE")
    assert snapshot(api, x) == before
    data = alight(api, x, [b], 2, 9000)
    assert (data["next_stop"]["sequence"], data["remaining_passenger_count"]) == (4, 1)
    assert fares(api, x) == [(9000, 3, "CLOSED"), (None, 1, "OPEN")] and early(api, x) == [(b.ride, x.stops[3])]
    assert alight(api, x, [c], 2, 9000)["next_stop"] is None
    assert segments(api, x) == [(1, x.stops[1], x.stops[2], 9000, 3, "CLOSED")]
    assert_versions_match_events(api, x)


def test_an_older_stop_stays_closed(api):
    x = riding(api, [2], [3], [4])
    a, b, c = x.people
    alight(api, x, [a], 2, 9000)
    alight(api, x, [b], 3, 9000)
    before = snapshot(api, x)
    alight(api, x, [c], 2, 9000, 409, "INVALID_STOP_SEQUENCE")
    assert snapshot(api, x) == before


def test_stop_events_reach_only_riders_and_hide_the_others(api):
    x = riding(api, [2], [3], [4])
    a, b, c = x.calls
    alight(api, x, a.people, 2, 9000)
    alight(api, x, b.people, 3, 13000)
    assert [e[3] for e in completed_stops(api, x, a.id)] == [
        {"trip_id": x.id, "call_id": a.id, "call_status": "COMPLETED", "participant_ids": [a.people[0].participant]}]
    assert [e[3] for e in completed_stops(api, x, b.id)] == [
        {"trip_id": x.id, "call_id": b.id, "call_status": "BOARDED", "participant_ids": []},
        {"trip_id": x.id, "call_id": b.id, "call_status": "COMPLETED", "participant_ids": [b.people[0].participant]}]
    assert [e[3]["participant_ids"] for e in completed_stops(api, x, c.id)] == [[], []]
    assert [(e[3]["participant_ids"], e[3]["next_stop"]["sequence"]) for e in completed_stops(api, x, x.driver.shift)] == [
        ([a.people[0].participant], 3), ([b.people[0].participant], 4)]


def share(api, who):
    return add(api, "share_links", ride_id=who.ride, expires_at=datetime.now(timezone.utc) + timedelta(hours=1), scope=["VEHICLE"], link_ref=uuid.uuid4().hex)


def test_sharing_ends_with_the_ride(api):
    x = riding(api, [2, 3])
    a, b = share(api, x.people[0]), share(api, x.people[1])
    alight(api, x, x.people[:1], 2, 9000)
    assert api.sql("select link_id from share_links where revoked_at is not null and link_id = any(%s)", [a, b]) == [(a,)]


def test_alighting_is_repeated_safely(api):
    x = riding(api, [2, 3])
    a, b = x.people
    same = key()
    data = alight(api, x, [a], 2, 9000, headers=same)
    before = snapshot(api, x)
    assert alight(api, x, [a], 2, 9000, headers=same) == data
    alight(api, x, [a], 2, 9100, 409, "IDEMPOTENCY_KEY_REUSED", headers=same)
    assert snapshot(api, x) == before

    path, body, same = f"/api/v1/driver/calls/{x.calls[0].id}/alighting", {
        "trip_id": x.id, "stop_sequence": 3, "participant_ids": [b.participant], "meter_total_krw": 12000}, key()
    with ThreadPoolExecutor(4) as pool:
        done = list(pool.map(lambda _: api.client.post(path, headers={"Authorization": f"Bearer {x.driver.token}", **same}, json=body), range(4)))
    assert [r.status_code for r in done] == [200] * 4 and all(r.json()["data"] == done[0].json()["data"] for r in done)
    assert fares(api, x) == [(9000, 2, "CLOSED"), (3000, 1, "CLOSED")]
    assert_versions_match_events(api, x)


def complete(api, x, meter, status=200, error=None, token=None, headers=None, **kw):
    return api("POST", f"/driver/trips/{x.id}/completion", token or x.driver.token, status, error, headers=headers or key(),
               json={"state_version": version(api, x), "meter_total_krw": meter, **kw})


def interrupt(api, x, meter, status=200, error=None, token=None, headers=None, **kw):
    return api("POST", f"/driver/trips/{x.id}/interruption", token or x.driver.token, status, error, headers=headers or key(),
               json={"state_version": version(api, x), "reason": "ACCIDENT", "lat": 37.5101, "lng": 127.0634, "meter_total_krw": meter, **kw})


def ended(api, x):
    return api.sql("select entity_kind, state_version, payload from outbox where event_type = 'trip.ended' and entity_key = %s", x.id)


def test_completion(api):
    x = riding(api, [2, 3], [3], [4])
    a, b = x.calls[0].people
    c, d = x.people[2:]
    alight(api, x, [a], 2, 9000)
    alight(api, x, [b], 3, 13000)
    before = snapshot(api, x)
    complete(api, x, 13000, 409, "PASSENGER_STILL_ON_BOARD")
    assert snapshot(api, x) == before
    alight(api, x, [c], 3, 13000)
    alight(api, x, [d], 3, 13000)
    before = snapshot(api, x)
    complete(api, x, 13100, 422, "INVALID_METER_TOTAL")
    complete(api, x, 12900, 422, "INVALID_METER_TOTAL")
    complete(api, x, 13000, 409, "STATE_VERSION_CONFLICT", state_version=VERSION)
    complete(api, x, 13000, 403, "NOT_ASSIGNED_DRIVER", token=make_shift(api).token)
    api("POST", "/driver/trips/trip_x/completion", x.driver.token, 404, "TRIP_NOT_FOUND", headers=key(), json={"state_version": 1, "meter_total_krw": 1})
    complete(api, x, 13000, 400, "INVALID_REQUEST", headers={"X": "1"})
    assert snapshot(api, x) == before

    same, seen = key(), version(api, x)
    data = complete(api, x, 13000, headers=same)
    status, at = api.sql("select status, ended_at from trips where trip_id = %s", x.id)[0]
    assert status == "COMPLETED" and api.sql("select duty_status, offline_at from shifts where shift_id = %s", x.driver.shift) == [("ONLINE", None)]
    assert data == {"trip_id": x.id, "status": "COMPLETED", "duty_status": "ONLINE", "ended_at": utc(at), "total_fare_krw": 13000, "state_version": seen + 1,
                    "parties": sorted(({"call_id": k.id, "passenger_count": len(k.people), "fare_krw": fare} for k, fare in zip(x.calls, (5834, 3583, 3583))), key=lambda p: p["call_id"])}
    assert ended(api, x) == [("TRIP", None, {
        "trip_id": x.id, "status": "COMPLETED", "ended_at": utc(at), "meter_total_krw": 13000, "interruption_reason": None, "interrupted_participant_ids": [],
        "segments": [{"sequence": 1, "meter_fare_krw": 9000, "rider_count": 4, "participant_ids": sorted(p.participant for p in x.people)},
                     {"sequence": 2, "meter_fare_krw": 4000, "rider_count": 3, "participant_ids": sorted(p.participant for p in [b, c, d])}]})]
    told = [e for e in events(api, *[k.id for k in x.calls], x.driver.shift) if e[0] == "trip.completed"]
    assert [e[3] for e in told if e[1] == "CALL"] == [{"trip_id": x.id, "status": "COMPLETED", "ended_at": utc(at)}] * 3
    assert len(told) == 4
    assert_versions_match_events(api, x)
    assert history(api, x) == [
        ("ARRIVED", None, None, "DRIVER"), ("STARTED", None, None, "DRIVER"), ("ALIGHTED", a.ride, None, "DRIVER"), ("ALIGHTED", b.ride, None, "DRIVER"),
        ("ALIGHTED", c.ride, None, "DRIVER"), ("EARLY_ALIGHTED", d.ride, x.stops[4], "DRIVER"), ("COMPLETED", None, None, "DRIVER")]
    before = snapshot(api, x)
    assert complete(api, x, 13000, headers=same, state_version=seen) == data
    complete(api, x, 13000, 409, "STATE_VERSION_CONFLICT")
    interrupt(api, x, 13000, 409, "INVALID_TRIP_STATUS")
    assert snapshot(api, x) == before


def route_of(monkeypatch, *meters, status="OK"):
    from navigation.schemas import Leg, RouteOut
    asked = []

    async def calculate(body, now=None):
        asked.append([p.point_id for p in (body.origin, *body.waypoints, body.destination)])
        return RouteOut(status=status, legs=[Leg(from_="a", to="b", distance_meters=m, duration_seconds=1) for m in meters[:len(asked[-1]) - 1]] if status == "OK" else [])
    monkeypatch.setattr("navigation.service.calculate_route", calculate)
    return asked


def test_one_meter_reading_is_split_by_distance(api, monkeypatch):
    asked = route_of(monkeypatch, 3000, 1000, 2000)
    x = riding(api, [2], [3], [4])
    a, b, c = x.people
    alight(api, x, [a], 2, None)
    alight(api, x, [b], 3, 9000, 422, "INVALID_METER_TOTAL")
    alight(api, x, [b], 3, None)
    complete(api, x, 10001, 409, "PASSENGER_STILL_ON_BOARD")
    alight(api, x, [c], 4, None)
    before = snapshot(api, x)
    complete(api, x, 0, 422, "INVALID_METER_TOTAL")
    assert snapshot(api, x) == before
    same, seen = key(), version(api, x)
    data = complete(api, x, 10001, headers=same)
    assert data["total_fare_krw"] == 10001 and sum(p["fare_krw"] for p in data["parties"]) == 10001
    assert [s[3] for s in segments(api, x)] == [5000, 1667, 3334]
    assert [s["meter_fare_krw"] for s in ended(api, x)[0][2]["segments"]] == [5000, 1667, 3334]
    assert asked[-1] == [x.stops[n] for n in (1, 2, 3, 4)]
    assert api("GET", f"/driver/trips/{x.id}", x.driver.token)["meter_total_krw"] == 10001
    before = snapshot(api, x)
    assert complete(api, x, 10001, headers=same, state_version=seen) == data
    assert snapshot(api, x) == before


def test_split_uses_straight_distance_without_a_route(api, monkeypatch):
    route_of(monkeypatch, status="TIMEOUT")
    x = riding(api, [2], [3])
    for n, meters in ((2, 1000), (3, 4000)):
        at = place(api, meters)
        api.sql("update trip_stops set location = st_setsrid(st_makepoint(%s, %s), 4326)::geography where stop_id = %s", at["lng"], at["lat"], x.stops[n])
    alight(api, x, x.people[:1], 2, None)
    alight(api, x, x.people[1:], 3, None)
    complete(api, x, 12000)
    assert [s[3] for s in segments(api, x)] == [3000, 9000]


def test_interruption_splits_the_one_reading(api, monkeypatch):
    route_of(monkeypatch, 1000, 3000)
    x = riding(api, [2], [3])
    alight(api, x, x.people[:1], 2, None)
    interrupt(api, x, 8000)
    assert [s[3] for s in segments(api, x)] == [2000, 6000]
    y = riding(api, [2])
    route_of(monkeypatch, 1000, 0)
    alight(api, y, y.people, 2, None)
    interrupt(api, y, 7000)
    assert [s[3] for s in segments(api, y)] == [7000]


def test_settlement_skips_a_party_that_left(api):
    x = riding(api, [2], [3])
    first, second = x.people
    alight(api, x, [first], 2, 9000)
    alight(api, x, [second], 3, 12000)
    api.sql("update trip_parties set left_at = now() where trip_party_id = %s", x.calls[0].party)
    complete(api, x, 12000)
    assert [(s["meter_fare_krw"], s["participant_ids"]) for s in ended(api, x)[0][2]["segments"]] == [(9000, [second.participant]), (3000, [second.participant])]


def test_operator_sees_the_finished_trip(api, operator):  # noqa: F811
    x = make_trip(api, [2, 3], [4])
    arrive(api, x)
    board(api, x, x.calls[0])
    absent(api, x, x.calls[1], x.calls[1].people)
    start(api, x)
    alight(api, x, x.people[:1], 2, 9000)
    alight(api, x, x.people[1:2], 3, 12000)
    done = complete(api, x, 12000)
    seen = api("GET", f"/admin/trips/{x.id}", operator()["access_token"])
    started_at = api.sql("select started_at from trips where trip_id = %s", x.id)[0][0]
    assert (seen["trip_id"], seen["status"], seen["driver_id"], seen["shown_plate_number"]) == (x.id, "COMPLETED", x.driver.id, x.driver.plate)
    assert (seen["started_at"], seen["ended_at"], seen["interruption_reason"]) == (utc(started_at), done["ended_at"], None)
    assert seen["passenger_count"] == 2
    at = api.sql("select arrived_at from trip_stops where trip_id = %s order by sequence", x.id)
    assert at[3] == (None,) and all(a for a, in at[:3])
    assert seen["stops"] == [{"sequence": n, "kind": "DROPOFF" if n > 1 else "PICKUP", "name": f"하차 {n}" if n > 1 else "동문", "arrived_at": a and utc(a)}
                             for n, (a,) in enumerate(at, 1)]


def test_completion_tells_only_the_last_party(api):
    x = riding(api, [2], [3])
    alight(api, x, x.calls[0].people, 2, 9000)
    alight(api, x, x.calls[1].people, 3, 12000)
    complete(api, x, 12000)
    assert [e[0] for e in events(api, x.calls[0].id)][-1] == "trip.stop_completed"
    assert [e[0] for e in events(api, x.calls[1].id)][-1] == "trip.completed"


def test_completion_counts_everyone_on_a_solo_call(api):
    x = riding(api, [2])
    make_solo(api, x.calls[0].id, 3)
    alight(api, x, x.people, 2, 12000)
    [party] = complete(api, x, 12000)["parties"]
    assert (party["call_id"], party["passenger_count"]) == (x.calls[0].id, 3)


def test_completion_skips_a_party_that_did_not_ride(api):
    x = make_trip(api, [2], [3])
    arrive(api, x)
    absent(api, x, x.calls[0], x.calls[0].people)
    board(api, x, x.calls[1])
    start(api, x)
    alight(api, x, x.calls[1].people, 3, 12000)
    assert complete(api, x, 12000)["parties"] == [{"call_id": x.calls[1].id, "passenger_count": 1, "fare_krw": 12000}]
    assert api.sql("select status from calls where call_id = %s", x.calls[0].id) == [("NO_SHOW",)]


def test_interruption(api):
    x = riding(api, [2, 3], [4])
    a, b = x.calls[0].people
    c = x.people[2]
    links = [share(api, p) for p in x.people]
    alight(api, x, [a], 2, 9000)
    first = api.sql("select p::text from trip_passengers p where ride_id = %s", a.ride)
    before = snapshot(api, x)
    interrupt(api, x, 8999, 422, "INVALID_METER_TOTAL")
    interrupt(api, x, 9500, 409, "STATE_VERSION_CONFLICT", state_version=VERSION)
    interrupt(api, x, 9500, 400, "INVALID_REQUEST", reason="TIRED")
    interrupt(api, x, 9500, 400, "INVALID_REQUEST", lat=91)
    interrupt(api, x, 9500, 403, "NOT_ASSIGNED_DRIVER", token=make_shift(api).token)
    assert snapshot(api, x) == before

    same, seen = key(), version(api, x)
    data = interrupt(api, x, 9500, headers=same, detail="타이어가 터졌어요")
    status, at, reason, detail = api.sql("select status, ended_at, interruption_reason, reason_detail from trips where trip_id = %s", x.id)[0]
    assert (status, reason, detail) == ("INTERRUPTED", "ACCIDENT", "타이어가 터졌어요")
    assert data == {"trip_id": x.id, "status": "INTERRUPTED", "duty_status": "OFFLINE", "reason": "ACCIDENT", "interrupted_at": utc(at),
                    "alighted_participant_ids": sorted([b.participant, c.participant])}
    assert api.sql("select duty_status, offline_at from shifts where shift_id = %s", x.driver.shift) == [("OFFLINE", at)]
    stop = api.sql("select stop_id, sequence, kind, status, meter_total, arrived_at, st_y(location::geometry), st_x(location::geometry)"
                   " from trip_stops where trip_id = %s order by sequence desc limit 1", x.id)[0]
    assert stop[1:] == (5, "DROPOFF", "INTERRUPTED", 9500, at, 37.5101, 127.0634)
    assert api.sql("select p::text from trip_passengers p where ride_id = %s", a.ride) == first
    assert api.sql("select status, alighted_at, dropoff_stop_id from trip_passengers where ride_id = any(%s)", [b.ride, c.ride]) == [("ALIGHTED", at, stop[0])] * 2
    assert segments(api, x)[1:] == [(2, x.stops[2], stop[0], 500, 2, "CLOSED")]
    assert [s for s, in api.sql("select status from calls where call_id = any(%s)", [k.id for k in x.calls])] == ["COMPLETED"] * 2
    assert api.sql("select count(*) from share_links where revoked_at is null and link_id = any(%s)", links) == [(0,)]
    done = history(api, x)
    assert done[2] == ("ALIGHTED", a.ride, None, "DRIVER") and done[5:] == [("INTERRUPTED", None, "ACCIDENT", "DRIVER")]
    assert sorted(done[3:5]) == sorted(("ALIGHTED", p.ride, "INTERRUPTED", "DRIVER") for p in (b, c))
    assert ended(api, x) == [("TRIP", None, {
        "trip_id": x.id, "status": "INTERRUPTED", "ended_at": utc(at), "meter_total_krw": 9500, "interruption_reason": "ACCIDENT",
        "interrupted_participant_ids": data["alighted_participant_ids"],
        "segments": [{"sequence": 1, "meter_fare_krw": 9000, "rider_count": 3, "participant_ids": sorted(p.participant for p in x.people)},
                     {"sequence": 2, "meter_fare_krw": 500, "rider_count": 2, "participant_ids": sorted([b.participant, c.participant])}]})]
    told = {e[1]: [] for e in events(api, x.calls[0].id, x.driver.shift)}
    for e in events(api, *[k.id for k in x.calls], x.driver.shift):
        if e[0] == "trip.interrupted":
            told[e[1]].append(e[3])
    public = {"trip_id": x.id, "status": "INTERRUPTED", "reason": "ACCIDENT", "interrupted_at": utc(at)}
    assert sorted(p.pop("participant_ids")[0] for p in told["CALL"]) == data["alighted_participant_ids"] and told["CALL"] == [public] * 2
    assert len(told["SHIFT"]) == 1
    assert_versions_match_events(api, x)
    before = snapshot(api, x)
    assert interrupt(api, x, 9500, headers=same, detail="타이어가 터졌어요", state_version=seen) == data
    interrupt(api, x, 9500, 409, "INVALID_TRIP_STATUS")
    assert snapshot(api, x) == before


def test_interruption_after_everyone_got_off(api):
    x = riding(api, [2])
    alight(api, x, x.people, 2, 9000)
    interrupt(api, x, 9500, 422, "INVALID_METER_TOTAL")
    assert interrupt(api, x, 9000, reason="ETC")["alighted_participant_ids"] == []
    assert fares(api, x) == [(9000, 1, "CLOSED")] and len(ended(api, x)) == 1
    assert_versions_match_events(api, x)


def test_completion_and_interruption_at_the_same_time(api):
    for _ in range(5):
        x = riding(api, [2])
        alight(api, x, x.people, 2, 9000)
        seen = {"state_version": version(api, x), "meter_total_krw": 9000}
        done = together(api, (f"/driver/trips/{x.id}/completion", x.driver.token, seen),
                        (f"/driver/trips/{x.id}/interruption", x.driver.token, {**seen, "reason": "ETC", "lat": 37.5, "lng": 127}))
        assert sorted(s for s, _ in done) == [200, 409]
        assert len(ended(api, x)) == 1
        assert_versions_match_events(api, x)


@pytest.mark.parametrize("status", ["ASSIGNED", "IN_PROGRESS", "COMPLETED", "CANCELED", "INTERRUPTED"])
def test_wrong_status_changes_nothing(api, status):
    x = riding(api, [2])
    api.sql("update trips set status = %s where trip_id = %s", status, x.id)
    api.sql("update trip_stops set arrived_at = null where stop_id = %s", x.stops[1])
    before = snapshot(api, x)
    if status != "ASSIGNED":
        arrive(api, x, 409, "STATE_VERSION_CONFLICT")
        start(api, x, 409, "STATE_VERSION_CONFLICT")
    if status != "IN_PROGRESS":
        alight(api, x, x.people, 2, 9000, 409, "INVALID_STOP_SEQUENCE")
        complete(api, x, 9000, 409, "STATE_VERSION_CONFLICT")
        interrupt(api, x, 9000, 409, "INVALID_TRIP_STATUS")
    assert snapshot(api, x) == before


def test_driver_is_free_only_after_the_trip(api):
    from psycopg.rows import dict_row

    from dispatch import repository

    def driver(x):
        with api.conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(f"{repository.DRIVERS} where s.shift_id = %s", (x.driver.shift,)).fetchone()
        return row["duty_status"], row["has_trip"]
    x = riding(api, [2])
    alight(api, x, x.people, 2, 9000)
    assert driver(x) == ("ON_TRIP", True)
    complete(api, x, 9000)
    assert driver(x) == ("ONLINE", False)


@pytest.mark.parametrize("finish", [complete, interrupt])
def test_apps_never_receive_trip_ended(api, redis_, monkeypatch, finish):
    import asyncio
    import json
    import time

    import psycopg
    from fastapi.testclient import TestClient
    from psycopg_pool import AsyncConnectionPool

    import realtime
    from core.db import db
    from core.outbox import publish_pending
    from core.redis import STREAM_EVENTS
    x = riding(api, [2])
    if finish is complete:
        alight(api, x, x.people, 2, 9000)

    async def check(*_):
        pass
    monkeypatch.setattr(realtime, "check_session", check)
    monkeypatch.setattr(realtime, "db", AsyncConnectionPool(db.conninfo, min_size=1, open=False))

    async def publish():
        sent = []

        class Redis:
            async def publish(self, channel, text):
                redis_.publish(channel, text)
                sent.append(json.loads(text)["type"])
        async with await psycopg.AsyncConnection.connect(db.conninfo, autocommit=True) as conn:
            while await publish_pending(conn, Redis()):
                pass
        return sent
    asyncio.run(publish())

    with TestClient(realtime.app) as client:
        for _ in range(50):
            if client.get("/ws-health").status_code == 200:
                break
            time.sleep(0.1)
        with client.websocket_connect("/api/v1/customer/stream") as rider, client.websocket_connect("/api/v1/driver/stream") as driver:
            for ws, who in ((rider, x.people[0]), (driver, x.driver)):
                ws.send_json({"type": "auth", "data": {"access_token": who.token}})
                assert ws.receive_json()["type"] == "auth.ok"
            finish(api, x, 9000)
            assert "trip.ended" in asyncio.run(publish())
            for scope, scope_id in (("CALL", x.calls[0].id), ("SHIFT", x.driver.shift)):
                redis_.publish(STREAM_EVENTS, json.dumps({"type": "last", "scope": scope, "scope_id": scope_id}))
            want = "trip.completed" if finish is complete else "trip.interrupted"
            for ws in (rider, driver):
                assert [ws.receive_json()["type"] for _ in range(2)] == [want, "last"]
