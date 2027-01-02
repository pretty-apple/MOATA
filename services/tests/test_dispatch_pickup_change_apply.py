import asyncio
import os
import uuid
from datetime import datetime
from types import SimpleNamespace

import pytest
from test_dispatch_customer_api import alternatives, ask, client, post  # noqa: F401
from test_dispatch_driver_api import call
from test_dispatch_pickup_change import answer, changes, close_zone, drive, held_bays, make_dearer, proposed, ride, sweep  # noqa: F401
from test_dispatch_pipeline import connect, w  # noqa: F401
from test_dispatch_store import dsn, race  # noqa: F401

from boarding import contacts, riders, shares, voice
from boarding.schemas import CheckInIn, ContactIn, ScanIn
from core.http import ApiError
from dispatch import pickup_change
from dispatch import repository as repo
from trips import service as trips
from trips.schemas import ArrivalIn

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def asked(ride):
    make_dearer(ride)
    proposal, _ = proposed(ride)
    ride.w.sql("update proposals set route_plan = jsonb_set(route_plan, '{change,reasons,C-1043}', '[]') where kind = 'CHANGE'")
    answer(ride, "P2", proposal)
    return proposal


def confirmed(ride):
    proposal = asked(ride)
    assert drive(ride, proposal)["result"] == "CONFIRMED"
    return proposal


def test_the_ride_moves_to_the_new_bay_at_once(ride):
    old_bay = ride.w.one("select r.bay_id from trips t join reservations r on r.proposal_id = t.final_proposal_id")
    version = ride.w.one("select version from trips")
    proposal = confirmed(ride)
    assert ride.w.sql("select final_proposal_id, version, status, boarding_deadline_at from trips") == [(proposal, version + 1, "ASSIGNED", None)]
    assert ride.w.one("select count(*) from trip_parties where accepted_proposal_id <> %s", proposal) == 0
    new_bay, pickup_at = ride.w.sql("select bay_id, start_at from reservations where proposal_id = %s", proposal)[0]
    assert new_bay != old_bay
    assert ride.w.sql("select s.eta, s.arrived_at from trip_stops s where s.kind = 'PICKUP'") == [(pickup_at, None)]
    assert ride.w.count("dispatch_context", "proposal_id = %s", proposal) == 1
    assert ride.w.sql("select entity_kind, count(*) from outbox where event_type = 'pickup.changed' group by 1 order by 1") == [("CALL", 2), ("SHIFT", 1)]


def test_the_old_pin_and_checkin_cannot_be_used(ride):
    pins = ride.w.sql("select call_id, pin_ref from trip_parties order by call_id")
    ride.w.sql("update trip_parties set pin_checked_at = clock_timestamp()")
    ride.w.sql("update trip_passengers set status = 'CHECKED_IN'")
    ride.w.sql("insert into check_ins (call_id, proposal_id) select call_id, accepted_proposal_id from trip_parties")
    confirmed(ride)
    fresh = ride.w.sql("select call_id, pin_ref from trip_parties order by call_id")
    assert all(old != new for old, new in zip(pins, fresh))
    assert ride.w.count("trip_parties", "pin_checked_at is not null") == 0
    assert ride.w.sql("select distinct status from trip_passengers") == [("WAITING",)]
    assert ride.w.count("check_ins", "invalidated_at is null") == 0


def check_in(ride, person, proposal):
    return asyncio.run(riders.check_in(ride.w.member(person), "C-1042", CheckInIn(proposal_id=proposal)))


def test_passengers_check_in_again_at_the_new_pickup(ride, monkeypatch):
    monkeypatch.setattr(riders, "db", SimpleNamespace(connection=ride.connect))
    old = ride.w.one("select final_proposal_id from trips")
    first = check_in(ride, "P1", old)
    assert first["arrived_count"] == 1
    proposal = confirmed(ride)
    now = asyncio.run(riders.read_check_ins(ride.w.member("P1"), "C-1042"))
    assert (now["check_in_id"], now["proposal_id"], now["arrived_count"]) == (None, proposal, 0)
    with pytest.raises(ApiError) as refused:
        check_in(ride, "P1", old)
    assert refused.value.error == "PICKUP_CHANGED"
    again = check_in(ride, "P1", proposal)
    assert again["check_in_id"] != first["check_in_id"] and (again["proposal_id"], again["arrived_count"]) == (proposal, 1)
    assert ride.w.sql("select proposal_id from check_ins where invalidated_at is null") == [(proposal,)]
    assert ride.w.one("select status from trip_passengers where participant_id = 'P1'") == "CHECKED_IN"


@pytest.mark.parametrize("is_scan_first", [True, False])
def test_scan_and_pickup_change_at_the_same_time(ride, monkeypatch, is_scan_first):
    monkeypatch.setattr(riders, "db", SimpleNamespace(connection=ride.connect))
    w, new = ride.w, asked(ride)
    w.sql("update trip_stops set arrived_at = clock_timestamp() where kind = 'PICKUP'")
    old, code, lat, lng, now = w.sql(
        "select t.final_proposal_id, v.boarding_code, st_y(s.location::geometry), st_x(s.location::geometry), clock_timestamp()"
        " from trips t join shifts using (shift_id) join vehicles v using (vehicle_id) join trip_stops s on s.trip_id = t.trip_id and s.kind = 'PICKUP'")[0]
    rep = w.one("select current_rep_id from trip_parties where call_id = 'C-1042'")
    body = ScanIn(trip_id=ride.trip, proposal_id=old, vehicle_code=code, is_all_on_board=True, lat=lat, lng=lng, accuracy_meters=8, located_at=now)

    def scan(_):
        return riders.scan_vehicle(w.member(rep), "C-1042", body)

    def accept(conn):
        return pickup_change.respond_as_driver(conn, "D-V1", new, {"version": 1, "attempt_no": 1, "decision": "ACCEPTED", "decline_reason": None}, uuid.uuid4(), "h")
    if is_scan_first:
        scanned, changed = race(w, scan, accept)
        assert scanned["call_status"] == "BOARDED" and (changed.status_code, changed.error) == (409, "PROPOSAL_ALREADY_CLOSED")
        assert w.one("select final_proposal_id from trips") == old
        assert w.count("trip_events", "event_type = 'BOARDED' and actor = 'CUSTOMER'") == w.count("trip_passengers", "status = 'BOARDED'") > 0
    else:
        changed, scanned = race(w, accept, scan)
        assert changed["result"] == "CONFIRMED" and (scanned.status_code, scanned.error) == (409, "ASSIGNMENT_CHANGED")
        assert w.one("select final_proposal_id from trips") == new
        assert w.count("trip_events", "event_type = 'BOARDED'") == w.count("trip_passengers", "status = 'BOARDED'") == 0
        assert w.count("trip_parties", "pin_checked_at is not null") == 0


def contact(ride, person, call_id):
    body = ContactIn(purpose="FIND_VEHICLE", message="어디에 계세요?", is_approved=True)
    return asyncio.run(contacts.request_contact(ride.w.member(person), call_id, body, uuid.uuid4(), "hash"))["request_id"]


def test_contact_opened_for_the_old_pickup_is_closed(ride, monkeypatch):
    monkeypatch.setattr(contacts, "db", SimpleNamespace(connection=ride.connect))
    monkeypatch.setattr(voice, "FAKE", True)
    open_one, done = contact(ride, "P1", "C-1042"), contact(ride, "P3", "C-1043")
    ride.w.sql("update contact_attempts set status = 'COMPLETED', ended_at = clock_timestamp() where request_id = %s", done)

    def questions():
        return [q["request_id"] for q in asyncio.run(contacts.read_questions("D-V1", "C-1042"))["items"]]
    assert questions() == [open_one]
    proposal = confirmed(ride)
    assert questions() == []
    assert dict(ride.w.sql("select request_id, status from contact_attempts where ended_at is not null")) == {open_one: "CANCELED", done: "COMPLETED"}
    assert ride.w.sql("select status, count(*) from meet_sessions where ended_at is not null group by 1") == [("CLOSED", 2)]
    with pytest.raises(ApiError) as refused:
        asyncio.run(contacts.read_speech("D-V1", open_one, "driver"))
    assert refused.value.error == "CONTACT_ALREADY_ENDED"
    # 새 승차장에서는 새 제안으로 다시 물을 수 있다
    fresh = contact(ride, "P1", "C-1042")
    assert questions() == [fresh]
    assert ride.w.sql("select proposal_id from meet_sessions where ended_at is null") == [(proposal,)]


def test_the_passenger_and_driver_see_the_new_pickup(ride):
    confirmed(ride)
    shown = alternatives(ride.client, ride.w)
    assert shown["is_changed"] and shown["alternatives"] == []
    now = call(ride.client, ride.w, "GET", "/dispatch/current")
    assert now["pickup_change"] is None and now["trip"]["trip_id"] == ride.trip


def test_answering_again_does_not_apply_twice(ride):
    proposal = confirmed(ride)
    version, told = ride.w.one("select version from trips"), ride.w.count("outbox")
    drive(ride, proposal)
    answer(ride, "P2", proposal)
    assert (ride.w.one("select version from trips"), ride.w.count("outbox")) == (version, told)


@pytest.mark.parametrize("broken", [
    "update shifts set duty_status = 'ONLINE'",
    "update trips set version = version + 1",
    "update calls set agreed_cap = 0 where call_id = 'C-1042'",
    "update trip_passengers set boarded_at = clock_timestamp() where participant_id = 'P1'",
])
def test_a_basis_that_changed_keeps_the_old_ride(ride, broken):
    proposal = asked(ride)
    before = ride.w.one("select final_proposal_id from trips")
    pins = ride.w.sql("select pin_ref from trip_parties order by call_id")
    ride.w.sql(broken)
    assert drive(ride, proposal)["result"] == "CLOSED"
    assert changes(ride) == [("CLOSED", "RECHECK_FAILED")]
    assert held_bays(ride) == [("CHANGE", "RELEASED"), ("INITIAL", "RESERVED")]
    assert ride.w.one("select final_proposal_id from trips") == before
    assert ride.w.sql("select pin_ref from trip_parties order by call_id") == pins
    assert ride.w.count("outbox", "event_type = 'pickup.changed'") == 0


def test_a_failure_at_the_last_save_undoes_everything(ride, monkeypatch):
    proposal = asked(ride)
    final, pins = ride.w.one("select final_proposal_id from trips"), ride.w.sql("select pin_ref from trip_parties order by call_id")
    emit = repo.emit

    async def fail(conn, type, scope, *args):
        if (type, scope) == ("pickup.changed", "SHIFT"):
            raise RuntimeError("저장 실패")
        await emit(conn, type, scope, *args)
    monkeypatch.setattr(repo, "emit", fail)
    drive(ride, proposal, status=500, error="INTERNAL_SERVER_ERROR")
    assert changes(ride) == [("HELD", None)] and held_bays(ride) == [("CHANGE", "HELD"), ("INITIAL", "RESERVED")]
    assert ride.w.one("select decision from driver_requests where proposal_id = %s", proposal) is None
    assert ride.w.one("select final_proposal_id from trips") == final
    assert ride.w.sql("select pin_ref from trip_parties order by call_id") == pins
    assert ride.w.count("outbox", "event_type = 'pickup.changed'") == 0


@pytest.mark.parametrize("change", [
    "update bays set status = 'CLOSED' where bay_id = (select bay_id from reservations where proposal_id = %s)",
    "insert into zone_controls (zone_id, operator_id, starts_at, reason, status) select b.zone_id, (select min(operator_id) from operators),"
    " clock_timestamp(), '행사 통제', 'ACTIVE' from reservations r join bays b using (bay_id) where r.proposal_id = %s",
], ids=["bay", "control"])
def test_a_place_closed_while_waiting_stops_the_confirmation(ride, monkeypatch, change):
    proposal = asked(ride)
    lock_drivers = repo.lock_drivers

    async def block(conn, *args):
        await lock_drivers(conn, *args)
        await conn.execute(change, (proposal,))
    monkeypatch.setattr(repo, "lock_drivers", block)
    assert drive(ride, proposal)["result"] == "CLOSED"
    assert changes(ride) == [("CLOSED", "RECHECK_FAILED")] and held_bays(ride) == [("CHANGE", "RELEASED"), ("INITIAL", "RESERVED")]


def test_the_dispatch_and_assignment_agree_on_the_new_proposal(ride):
    proposal = confirmed(ride)
    ride.w.sql("update proposals set expires_at = expires_at + interval '1 hour' where proposal_id <> %s", proposal)
    for path in ("/calls/C-1042/dispatch", "/calls/C-1042/assignment"):
        found = ask(ride.client, ride.w, "P1", "GET", path)
        assert (found.get("proposal") or found)["proposal_id"] == proposal


def test_the_changed_pickup_is_the_current_offer(ride):
    proposal = confirmed(ride)
    shown = alternatives(ride.client, ride.w)
    pickup_at = ride.w.one("select pickup_at from proposals where proposal_id = %s", proposal)
    assert datetime.fromisoformat(shown["current_offer"]["pickup_at"]) == pickup_at.replace(microsecond=0)
    fare = ride.w.one("select pooled_est from offer_parties where proposal_id = %s and call_id = 'C-1042'", proposal)
    assert shown["current_offer"]["estimate_krw"] == fare


def arrive(ride):
    bay, version = ride.w.one("select r.bay_id from trips t join reservations r on r.proposal_id = t.final_proposal_id"), ride.w.one("select state_version from shifts")
    lat, lng = ride.w.sql("select st_y(location::geometry), st_x(location::geometry) from trip_stops where kind = 'PICKUP'")[0]
    return asyncio.run(trips.arrive("D-V1", ride.trip, ArrivalIn(state_version=version, bay_id=bay, lat=lat, lng=lng, accuracy_meters=5)))


def test_arriving_at_the_new_pickup_is_told_again(ride, monkeypatch):
    monkeypatch.setattr(trips, "db", SimpleNamespace(connection=ride.connect))
    arrive(ride)
    confirmed(ride)
    arrive(ride)
    assert ride.w.sql("select entity_kind, count(*) from outbox where event_type = 'driver.arrived' group by 1 order by 1") == [("CALL", 4), ("SHIFT", 2)]


def test_the_ride_can_return_to_the_first_place(ride):
    first = ride.w.one("select b.zone_id from trips t join reservations r on r.proposal_id = t.final_proposal_id join bays b using (bay_id)")
    confirmed(ride)
    ride.w.sql("update zone_controls set status = 'CANCELED'")
    proposal, _ = proposed(ride)
    reasons = ride.w.one("select route_plan->'change'->'reasons' from proposals where proposal_id = %s", proposal)
    for person, call_id in (("P2", "C-1042"), ("P3", "C-1043")):
        if reasons[call_id]:
            path = f"/dispatch-proposals/{proposal}/responses"
            post(ride.client, ride.w, person, path, {"version": 1, "decision": "ACCEPTED"})
    assert drive(ride, proposal)["result"] == "CONFIRMED"
    assert ride.w.one("select zone_id from dispatch_context where proposal_id = %s", proposal) == first
    assert alternatives(ride.client, ride.w)["current_offer"]


def test_a_place_under_control_now_is_not_proposed(ride):
    close_zone(ride)
    ride.w.sql("insert into zone_controls (zone_id, operator_id, starts_at, ends_at, reason, status) select zone_id, (select min(operator_id) from operators),"
               " clock_timestamp(), clock_timestamp() + interval '1 minute', '행사 통제', 'ACTIVE' from zones"
               " where zone_id not in (select zone_id from zone_controls)")
    sweep(ride)
    assert changes(ride) == []


def share(ride):
    ride.w.sql("insert into location_shares (ride_id, location, shared_at) select x.ride_id,"
               " st_setsrid(st_makepoint(127.1, 37.5), 4326)::geography, clock_timestamp() from trip_passengers x")


def seen_locations(ride):
    call_id = ride.w.one("select call_id from trip_parties order by call_id limit 1")
    return asyncio.run(shares.read_locations("D-V1", call_id))["items"]


def test_a_location_shared_for_the_old_pickup_is_not_shown_after_the_change(ride, monkeypatch):
    monkeypatch.setattr(shares, "db", SimpleNamespace(connection=ride.connect))
    ride.w.set("13:04:29")  # 픽스처의 DB 시계는 고정돼 있다
    share(ride)
    assert seen_locations(ride)
    ride.w.set("13:04:30")
    confirmed(ride)
    assert seen_locations(ride) == []
    ride.w.set("13:04:31")
    share(ride)
    assert seen_locations(ride)
