import json
from datetime import datetime, timedelta, timezone
from itertools import count
from types import SimpleNamespace

import psycopg
import pytest
from test_boarding import events, key, make_call, make_shift
from test_customer_boarding import change_pickup, check_in, read, status_of
from test_trip_recovery import body_of as choice
from test_trip_recovery import choose, leave, queued
from test_trips import absent, arrive, assert_versions_match_events, board, make_solo, make_trip, place, start, together, version
from test_trips import snapshot as trip_snapshot

numbers = count(970000)
SECOND = timedelta(seconds=1)


@pytest.fixture(autouse=True)
def own_numbers(monkeypatch):
    monkeypatch.setattr("test_boarding.numbers", numbers)


def make(api, *parties, arrived=True):
    x = make_trip(api, *(parties or ([2, 3], [4])))
    x.code = api.sql("select boarding_code from vehicles where driver_id = %s", x.driver.id)[0][0]
    if arrived:
        arrive(api, x)
    return x


def scan_body(x, **kw):
    return {"trip_id": x.id, "proposal_id": x.proposal, "vehicle_code": x.code, "is_all_on_board": True, "lat": 37.5154, "lng": 127.0731,
            "accuracy_meters": 8, "located_at": datetime.now(timezone.utc).isoformat(), **kw}


def path_of(call):
    return f"/customer/calls/{call.id}/boarding"


def scan(api, x, call, who=None, status=200, error=None, **kw):
    return api("POST", path_of(call), (who or call.people[0]).token, status, error, json=scan_body(x, **kw))


def snapshot(api, x):
    return [*trip_snapshot(api, x),
            api.sql("select y::text from trip_parties y where trip_id = %s order by trip_party_id", x.id),
            api.sql("select count(*) from call_events where call_id = any(%s)", [c.id for c in x.calls])]


def refuse(api, x, call, who, status, error, **kw):
    before = snapshot(api, x)
    scan(api, x, call, who, status, error, **kw)
    assert snapshot(api, x) == before


def boardings(api, x):
    return dict(api.sql("select ride_id, actor from trip_events where trip_id = %s and event_type = 'BOARDED'", x.id))


def call_changes(api, call):
    return api.sql("select before_status, after_status, actor from call_events where call_id = %s", call.id)


def boarding_events(api, *ids):
    return [e for e in events(api, *ids) if e[0] == "boarding.updated"]


def statuses(api, call):
    return [status_of(api, p) for p in call.people]


def pin_checked(api, call):
    return api.sql("select pin_checked_at from trip_parties where trip_party_id = %s", call.party)[0][0]


def fix_clock(monkeypatch, at):
    from dispatch import repository

    async def clock(conn):
        return at
    monkeypatch.setattr(repository, "clock", clock)


def test_one_scan_boards_only_my_party(api):
    x = make(api)
    ours, theirs = x.calls
    call_version = api.sql("select state_version from calls where call_id = %s", ours.id)[0][0]
    shift_version, others = version(api, x), api.sql("select c::text from calls c where call_id = %s", theirs.id)
    data = scan(api, x, ours)
    assert (data["call_status"], data["state_version"], data["is_pin_checked"], data["boarded_count"], data["total_count"]) == (
        "BOARDED", call_version + 1, True, 2, 3)
    assert [(p["status"], p["is_my_party"]) for p in data["passengers"]] == [("BOARDED", True), ("BOARDED", True), ("WAITING", False)]
    assert data["passengers"][2]["display_name"] == "김*" and all(p["boarded_at"] for p in data["passengers"][:2])
    assert data == read(api, ours, ours.people[0], "boarding")
    assert pin_checked(api, ours) and not pin_checked(api, theirs)
    assert boardings(api, x) == {p.ride: "CUSTOMER" for p in ours.people}
    assert call_changes(api, ours) == [("CONFIRMED", "BOARDED", "CUSTOMER")] and call_changes(api, theirs) == []
    told = boarding_events(api, ours.id, theirs.id, x.driver.shift)
    assert [e[1:3] for e in told] == [("CALL", call_version + 1), ("SHIFT", shift_version + 1)]
    assert told[0][3] == told[1][3] and told[0][3]["call_id"] == ours.id
    assert version(api, x) == shift_version + 1 and api.sql("select c::text from calls c where call_id = %s", theirs.id) == others
    assert_versions_match_events(api, x)


def test_a_party_of_one_and_a_solo_call(api):
    x = make(api, [2])
    assert scan(api, x, x.calls[0])["boarded_count"] == 1
    solo = make(api, [2])
    make_solo(api, solo.calls[0].id, 3)
    data = scan(api, solo, solo.calls[0])
    assert (data["call_status"], data["boarded_count"], data["total_count"]) == ("BOARDED", 1, 1)
    start(api, solo)


@pytest.mark.parametrize("status", ["CHECKED_IN", "PIN_VERIFIED", "RECHECK"])
def test_every_waiting_status_is_boarded(api, status):
    x = make(api)
    api.sql("update trip_passengers set status = %s where ride_id = any(%s)", status, [p.ride for p in x.calls[0].people])
    scan(api, x, x.calls[0])
    assert statuses(api, x.calls[0]) == ["BOARDED", "BOARDED"]


def test_after_the_driver_boarded_some(api):
    x = make(api)
    call = x.calls[0]
    a, b = call.people
    board(api, x, call, [a])
    checked, boarded = pin_checked(api, call), api.sql("select boarded_at from trip_passengers where ride_id = %s", a.ride)
    sent = len(boarding_events(api, call.id, x.driver.shift))
    data = scan(api, x, call)
    assert [p["status"] for p in data["passengers"][:2]] == ["BOARDED", "BOARDED"]
    assert boardings(api, x) == {a.ride: "DRIVER", b.ride: "CUSTOMER"}
    assert call_changes(api, call) == [("CONFIRMED", "BOARDED", "DRIVER")]
    assert pin_checked(api, call) == checked and api.sql("select boarded_at from trip_passengers where ride_id = %s", a.ride) == boarded
    assert len(boarding_events(api, call.id, x.driver.shift)) == sent + 2
    assert_versions_match_events(api, x)


@pytest.mark.parametrize("by", ["스캔", "기사"])
def test_scanning_again_changes_nothing(api, by):
    x = make(api)
    call = x.calls[0]
    done = scan(api, x, call) if by == "스캔" else board(api, x, call) and read(api, call, call.people[0], "boarding")
    before = snapshot(api, x)
    far = {**place(api, 5000), "accuracy_meters": 900, "located_at": "2020-01-01T00:00:00Z"}
    assert scan(api, x, call) == scan(api, x, call, **far) == done
    assert snapshot(api, x) == before


def test_the_absent_and_the_alighted_stay(api):
    x = make(api, [2, 3, 4, 5])
    call = x.calls[0]
    api.sql("update trip_passengers set status = 'NO_SHOW' where ride_id = %s", call.people[1].ride)
    api.sql("update trip_passengers set status = 'ALIGHTED' where ride_id = %s", call.people[2].ride)
    scan(api, x, call)
    assert statuses(api, call) == ["BOARDED", "NO_SHOW", "ALIGHTED", "BOARDED"]
    assert set(boardings(api, x)) == {call.people[0].ride, call.people[3].ride}


def test_an_absent_representative_cannot_board_the_rest(api):
    x = make(api)
    call = x.calls[0]
    a, b = call.people
    absent(api, x, call, [a])
    refuse(api, x, call, a, 409, "REPRESENTATIVE_NOT_CONFIRMED")
    board(api, x, call, [b])
    before = snapshot(api, x)
    assert scan(api, x, call) == read(api, call, a, "boarding")
    assert snapshot(api, x) == before
    choose(api, call, b)
    refuse(api, x, call, a, 403, "NOT_REPRESENTATIVE")
    assert scan(api, x, call, b)["call_status"] == "BOARDED"


def test_a_party_that_never_came_gets_its_state(api):
    x = make(api)
    absent(api, x, x.calls[0], x.calls[0].people)
    before = snapshot(api, x)
    assert scan(api, x, x.calls[0])["call_status"] == "NO_SHOW"
    assert snapshot(api, x) == before


def test_starts_only_after_both_parties(api):
    x = make(api)
    scan(api, x, x.calls[0])
    start(api, x, 409, "BOARDING_NOT_COMPLETED")
    scan(api, x, x.calls[1])
    start(api, x)
    before = snapshot(api, x)
    assert scan(api, x, x.calls[0])["boarded_count"] == 3 and snapshot(api, x) == before


def test_who_can_scan(api):
    x = make(api)
    ours, theirs = x.calls
    refuse(api, x, ours, ours.people[1], 403, "NOT_REPRESENTATIVE")
    refuse(api, x, ours, theirs.people[0], 403, "NOT_CALL_MEMBER")
    refuse(api, x, SimpleNamespace(id="call_none"), ours.people[0], 404, "CALL_NOT_FOUND")
    refuse(api, x, ours, x.driver, 401, "UNAUTHORIZED")
    api("POST", path_of(ours), None, 401, "UNAUTHORIZED", json=scan_body(x))
    waiting = make_call(api)
    scan(api, x, waiting, status=409, error="ASSIGNMENT_NOT_READY")


def test_a_stranger_does_not_wait_for_the_lock(api):
    x = make(api)
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as holder:
        holder.execute("select pg_advisory_xact_lock(2, 1)")
        api.sql("set lock_timeout = '3s'")
        try:
            for call, who, status, error in ((x.calls[0], x.calls[1].people[0], 403, "NOT_CALL_MEMBER"),
                                             (SimpleNamespace(id="call_none"), x.people[0], 404, "CALL_NOT_FOUND")):
                scan(api, x, call, who, status, error)
        finally:
            api.sql("reset lock_timeout")
            holder.rollback()


def test_an_old_assignment_is_refused(api):
    x = make(api)
    call, other = x.calls[0], make(api)
    refuse(api, x, call, None, 409, "ASSIGNMENT_CHANGED", trip_id=other.id)
    refuse(api, x, call, None, 409, "ASSIGNMENT_CHANGED", proposal_id=other.proposal)
    old = x.proposal
    change_pickup(api, x)
    refuse(api, x, call, None, 409, "ASSIGNMENT_CHANGED", proposal_id=old)
    scan(api, x, call)


def test_after_a_new_driver_the_old_scan_is_refused(api):
    from test_boarding import assign
    x = make(api)
    call = x.calls[0]
    body = scan_body(x)
    api.sql("update trip_parties set left_at = now() where call_id = %s", call.id)
    refuse(api, x, call, None, 409, "ASSIGNMENT_NOT_READY")
    driver = make_shift(api)
    trip = assign(api, call, driver)
    api("POST", path_of(call), call.people[0].token, 409, "ASSIGNMENT_CHANGED", json=body)
    proposal, code = api.sql("select t.final_proposal_id, v.boarding_code from trips t join shifts using (shift_id) join vehicles v using (vehicle_id)"
                             " where trip_id = %s", trip.id)[0]
    now = {**body, "trip_id": trip.id, "proposal_id": proposal}
    api("POST", path_of(call), call.people[0].token, 409, "VEHICLE_MISMATCH", json=now)
    assert api("POST", path_of(call), call.people[0].token, json={**now, "vehicle_code": code})["call_status"] == "BOARDED"


def test_a_canceled_call_is_refused(api):
    x = make(api)
    leave(api, x.calls[0])
    refuse(api, x, x.calls[0], None, 409, "ASSIGNMENT_NOT_READY")


def test_the_code_must_be_read_and_match(api, monkeypatch):
    from dispatch import repository
    x, other = make(api), make(api)
    refuse(api, x, x.calls[0], None, 409, "VEHICLE_MISMATCH", vehicle_code=other.code)
    refuse(api, x, x.calls[0], None, 409, "VEHICLE_MISMATCH", vehicle_code=x.code.upper() + "x")
    row = repository.row
    for found in (None, {"boarding_code": None}):
        async def unread(conn, query, *values):
            return found if "boarding_code" in query else await row(conn, query, *values)
        monkeypatch.setattr(repository, "row", unread)
        refuse(api, x, x.calls[0], None, 409, "VEHICLE_MISMATCH")


def test_checks_come_in_order(api):
    x = make(api, arrived=False)
    call = x.calls[0]
    a, b = call.people
    bad = {"proposal_id": "prop_old", "vehicle_code": "old", "accuracy_meters": 51, **place(api, 5000)}
    refuse(api, x, call, b, 409, "ASSIGNMENT_CHANGED", **bad)
    bad.pop("proposal_id")
    refuse(api, x, call, b, 403, "NOT_REPRESENTATIVE", **bad)
    refuse(api, x, call, a, 409, "VEHICLE_MISMATCH", **bad)
    bad.pop("vehicle_code")
    refuse(api, x, call, a, 409, "DRIVER_NOT_ARRIVED", **bad)
    arrive(api, x)
    refuse(api, x, call, a, 422, "LOCATION_INACCURATE", **bad)
    bad.pop("accuracy_meters")
    refuse(api, x, call, a, 422, "TOO_FAR_FROM_PICKUP", **bad)
    absent(api, x, call, [a])
    refuse(api, x, call, a, 409, "REPRESENTATIVE_NOT_CONFIRMED", **bad)
    refuse(api, x, call, a, 409, "VEHICLE_MISMATCH", **bad, vehicle_code="old")


def test_the_edges_of_place_and_accuracy(api):
    x = make(api)
    refuse(api, x, x.calls[0], None, 422, "LOCATION_INACCURATE", accuracy_meters=50.01)
    refuse(api, x, x.calls[0], None, 422, "TOO_FAR_FROM_PICKUP", **place(api, 100.01))
    scan(api, x, x.calls[0], accuracy_meters=50, **place(api, 100))
    scan(api, x, x.calls[1], accuracy_meters=0)


@pytest.mark.parametrize("age", [15 * SECOND, -5 * SECOND])
def test_the_edges_of_time(api, monkeypatch, age):
    x = make(api)
    now = datetime(2027, 1, 5, 5, 20, tzinfo=timezone.utc)
    fix_clock(monkeypatch, now)
    over = age + (timedelta(milliseconds=1) if age > timedelta() else -timedelta(milliseconds=1))
    refuse(api, x, x.calls[0], None, 422, "LOCATION_INACCURATE", located_at=(now - over).isoformat())
    scan(api, x, x.calls[0], located_at=(now - age).astimezone(timezone(timedelta(hours=9))).isoformat())


def test_the_time_is_read_under_the_lock(api, monkeypatch):
    from dispatch import repository
    x, seen, clock = make(api), [], repository.clock

    async def watch(conn):
        seen.append((await (await conn.execute(
            "select count(*) from pg_locks where locktype = 'advisory' and granted and pid = pg_backend_pid()")).fetchone())[0])
        return await clock(conn)
    monkeypatch.setattr(repository, "clock", watch)
    scan(api, x, x.calls[0])
    assert seen == [1]


@pytest.mark.parametrize("field, bad", [
    *(("is_all_on_board", v) for v in ("false", "1", '"true"', "null")),
    *(("accuracy_meters", v) for v in ("-1", "-0.1", "NaN", "Infinity", "null")),
    *(("located_at", v) for v in ('"2027-01-05T05:20:00"', '"어제"', "null")),
    *(("vehicle_code", v) for v in ('""', '"' + "a" * 51 + '"', "null")),
    ("trip_id", '""'), ("proposal_id", '"' + "a" * 51 + '"'), ("lat", "90.1"), ("lat", "NaN"), ("lng", "-180.1")])
def test_bad_input_is_refused(api, field, bad):
    x = make(api)
    before, body = snapshot(api, x), scan_body(x)
    text = json.dumps({**body, field: "BAD"}).replace('"BAD"', bad)
    api("POST", path_of(x.calls[0]), x.people[0].token, 400, "INVALID_REQUEST", headers={"Content-Type": "application/json"}, content=text)
    body.pop(field)
    api("POST", path_of(x.calls[0]), x.people[0].token, 400, "INVALID_REQUEST", json=body)
    assert snapshot(api, x) == before


def test_position_and_code_are_not_kept(api, caplog):
    caplog.set_level("DEBUG")
    x = make(api)
    data = scan(api, x, x.calls[0], lat=37.515412, lng=127.073123)
    scan(api, x, x.calls[1], status=422, error="TOO_FAR_FROM_PICKUP", lat=33.123456, lng=126.654321)
    kept = caplog.text + json.dumps([data, events(api, *[c.id for c in x.calls], x.driver.shift)], default=str)
    assert not [v for v in ("37.515412", "127.073123", "33.123456", "126.654321", x.code) if v in kept]


@pytest.mark.parametrize("broken", ["CALL", "SHIFT"])
def test_a_failure_leaves_nothing(api, monkeypatch, broken):
    from boarding import passengers
    x, add_event = make(api), passengers.add_event

    async def fail(conn, type, scope, *a, **kw):
        await add_event(conn, type, scope, *a, **kw)
        if scope == broken:
            raise RuntimeError("저장 실패")
    monkeypatch.setattr(passengers, "add_event", fail)
    refuse(api, x, x.calls[0], None, 500, "INTERNAL_SERVER_ERROR")
    assert pin_checked(api, x.calls[0]) is None and statuses(api, x.calls[0]) == ["WAITING", "WAITING"]
    monkeypatch.setattr(passengers, "add_event", add_event)
    scan(api, x, x.calls[0])


def in_order(api, first, second):
    """(경로, 토큰, 본문) 두 요청을 배차 잠금에 순서대로 줄 세운다."""
    with queued(api) as q:
        q.send("first", *first)
        q.send("second", *second)
    return q.done["first"], q.done["second"]


def ask_scan(x, call):
    return path_of(call), call.people[0].token, scan_body(x)


def assert_kept_once(api, x, call, sent=1):
    told = boarding_events(api, call.id)
    assert len(told) == sent and len(call_changes(api, call)) == 1
    assert_versions_match_events(api, x)


@pytest.mark.parametrize("is_scan_first", [True, False])
@pytest.mark.parametrize("size", [1, 2], ids=["일부", "전원"])
def test_scan_and_pin(api, is_scan_first, size):
    from core.pin import boarding_pin
    x = make(api)
    call = x.calls[0]
    a, b = call.people
    pin = (f"/driver/calls/{call.id}/boarding", x.driver.token,
           {"trip_id": x.id, "pin": boarding_pin(call.pin_ref), "participant_ids": [p.participant for p in call.people[:size]]})
    done = in_order(api, *((ask_scan(x, call), pin) if is_scan_first else (pin, ask_scan(x, call))))
    assert done[0][0] == 200 and done[1][:2] == ((409, "PASSENGER_ALREADY_PROCESSED") if is_scan_first else (200, None))
    assert statuses(api, call) == ["BOARDED", "BOARDED"]
    by_driver = [] if is_scan_first else call.people[:size]
    assert boardings(api, x) == {p.ride: "DRIVER" if p in by_driver else "CUSTOMER" for p in (a, b)}
    assert_kept_once(api, x, call, sent=2 if not is_scan_first and size == 1 else 1)


@pytest.mark.parametrize("is_scan_first", [True, False])
@pytest.mark.parametrize("who", ["대표", "동행", "전원"])
def test_scan_and_no_show(api, is_scan_first, who):
    x = make(api)
    call = x.calls[0]
    api.sql("update trips set boarding_deadline_at = now() - interval '1 second' where trip_id = %s", x.id)
    gone = {"대표": call.people[:1], "동행": call.people[1:], "전원": call.people}[who]
    miss = (f"/driver/calls/{call.id}/no-show", x.driver.token,
            {"trip_id": x.id, "participant_ids": [p.participant for p in gone], "is_contact_attempted": True})
    done = in_order(api, *((ask_scan(x, call), miss) if is_scan_first else (miss, ask_scan(x, call))))
    assert done[0][0] == 200
    if is_scan_first:
        assert done[1][:2] == (409, "PASSENGER_ALREADY_PROCESSED") and statuses(api, call) == ["BOARDED", "BOARDED"]
        assert_kept_once(api, x, call)
        return
    assert done[1][:2] == ((409, "REPRESENTATIVE_NOT_CONFIRMED") if who == "대표" else (200, None))
    assert statuses(api, call) == {"대표": ["NO_SHOW", "WAITING"], "동행": ["BOARDED", "NO_SHOW"], "전원": ["NO_SHOW", "NO_SHOW"]}[who]
    assert set(boardings(api, x)) == ({call.people[0].ride} if who == "동행" else set())
    assert_versions_match_events(api, x)


@pytest.mark.parametrize("is_scan_first", [True, False])
@pytest.mark.parametrize("by", ["승객", "기사"])
def test_scan_and_cancel(api, is_scan_first, by):
    x = make(api)
    call = x.calls[0]
    leave(api, x.calls[1])
    if by == "승객":
        cancel = (f"/customer/calls/{call.id}/recovery-decisions", call.people[0].token, choice(api, call, "FREE_CANCEL"))
    else:
        cancel = (f"/driver/trips/{x.id}/cancellation", x.driver.token, {"state_version": version(api, x), "reason": "ETC"})
    done = in_order(api, *((ask_scan(x, call), cancel) if is_scan_first else (cancel, ask_scan(x, call))))
    assert done[0][0] == 200, done
    status, = api.sql("select status from calls where call_id = %s", call.id)[0]
    if is_scan_first:
        assert done[1][0] == 409 and status == "BOARDED" and statuses(api, call) == ["BOARDED", "BOARDED"]
        assert_kept_once(api, x, call)
    else:
        assert done[1][:2] == (409, "ASSIGNMENT_NOT_READY") and status != "BOARDED"
        assert statuses(api, call) == ["WAITING", "WAITING"] and boardings(api, x) == {}


@pytest.mark.parametrize("is_scan_first", [True, False])
def test_scan_and_takeover(api, is_scan_first):
    x = make(api)
    call = x.calls[0]
    board(api, x, call, call.people[1:])
    absent(api, x, call, call.people[:1])
    take = (f"/customer/calls/{call.id}/recovery-decisions", call.people[1].token, choice(api, call))
    before = boardings(api, x)
    done = in_order(api, *((ask_scan(x, call), take) if is_scan_first else (take, ask_scan(x, call))))
    assert [d[:2] for d in done] == [(200, None), (200, None) if is_scan_first else (403, "NOT_REPRESENTATIVE")]
    assert statuses(api, call) == ["NO_SHOW", "BOARDED"] and boardings(api, x) == before
    assert_versions_match_events(api, x)


def test_scans_at_the_same_time(api):
    x = make(api)
    ours, theirs = x.calls
    done = together(api, *[ask_scan(x, c) for c in (ours, theirs, ours, theirs, ours)])
    assert [s for s, _ in done] == [200] * 5
    assert statuses(api, ours) + statuses(api, theirs) == ["BOARDED"] * 3
    assert boardings(api, x) == {p.ride: "CUSTOMER" for p in x.people}
    for call in x.calls:
        assert_kept_once(api, x, call)
    assert len(boarding_events(api, x.driver.shift)) == 2


def test_check_in_then_scan(api):
    x = make(api)
    check_in(api, x, x.calls[0], x.people[0])
    data = scan(api, x, x.calls[0])
    assert data["passengers"][0]["arrived_at"] and data == read(api, x.calls[0], x.people[0], "boarding")
