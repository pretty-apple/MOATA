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
