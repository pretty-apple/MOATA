import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from test_boarding import POINT, add, events, key, make_call, make_shift

VERSION = 12
MINUTE = timedelta(minutes=1)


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


def test_starts_at_the_same_time(api):
    x = boarded(api, [2])
    done = together(api, *[(f"/driver/trips/{x.id}/start", x.driver.token, {"state_version": version(api, x)})] * 4)
    assert sorted(s for s, _ in done) == [200, 409, 409, 409]
    assert len(segments(api, x)) == 1
    assert_versions_match_events(api, x)
