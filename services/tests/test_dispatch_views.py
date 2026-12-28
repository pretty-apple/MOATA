import asyncio
import json
import os

import psycopg
import pytest
from dispatch_world import World, install_clock
from test_dispatch_store import EMPTY

from core.pin import boarding_pin
from dispatch import views

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


@pytest.fixture(scope="module")
def dsn():
    from conftest import temp_db
    with temp_db() as url:
        with psycopg.connect(url, autocommit=True) as conn:
            install_clock(conn)
        yield url


@pytest.fixture
def w(dsn, monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "test-secret-test-secret-test-secret")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(EMPTY)
        world = World(conn).build()
        world.dsn = dsn
        world.set("13:04:02")
        world.proposal = world.add("proposals", shift_id="S-V1", pickup_at=world.at("13:14:00"), expires_at=world.at("13:05:00"),
                                   status="DRIVER_PENDING", route_plan="{}", entrance="동문")
        for call in ("C-1042", "C-1043"):
            world.add("offer_parties", proposal_id=world.proposal, call_id=call, solo_est=1, pooled_est=1, detour=0, wait=0)
        world.add("reservations", bay_id="B-3", proposal_id=world.proposal, start_at=world.at("13:14:00"),
                  end_at=world.at("13:15:00"), seat_count=3, status="HELD", expires_at=world.at("13:05:00"))
        yield world


def ask(w, until="13:04:15"):
    w.add("driver_requests", proposal_id=w.proposal, attempt_no=1, shift_id="S-V1", driver_id="D-V1", vehicle_id="V1",
          requested_at=w.at("13:04:00"), expires_at=w.at(until))


def confirm(w):
    w.sql("update proposals set status = 'CONFIRMED'")
    w.sql("update calls set status = 'CONFIRMED'")
    w.sql("update shifts set duty_status = 'ASSIGNED'")
    trip = w.add("trips", shift_id="S-V1", final_proposal_id=w.proposal, plate_shown="서울 배차 V1")
    for call, people in (("C-1042", ("P1", "P2")), ("C-1043", ("P3",))):
        party = w.add("trip_parties", trip_id=trip, accepted_proposal_id=w.proposal, call_id=call, pin_ref=f"pin-{call}")
        for person in people:
            w.add("trip_passengers", trip_party_id=party, participant_id=person)
    return trip


def run(w, function, *args):
    async def main():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            return await function(conn, *args)
    return asyncio.run(main())


async def request_view(conn, proposal_id, attempt_no):
    return {"proposal_id": proposal_id, "attempt_no": attempt_no}


async def trip_view(conn, driver_id, trip_id):
    return {"trip_id": trip_id}


def current(w, driver="D-V1"):
    return run(w, views.driver_current, driver, request_view, trip_view)


def test_pending_request(w):
    ask(w)
    out = current(w)
    assert (out["shift_id"], out["duty_status"], out["trip"]) == ("S-V1", "ONLINE", None)
    assert out["pending_request"] == {"proposal_id": w.proposal, "attempt_no": 1, "can_respond": True, "is_pickup_blocked": False}


@pytest.mark.parametrize("clock, change, blocked", [
    ("13:04:15", None, False), ("13:04:02", "update shifts set duty_status = 'ON_TRIP'", False),
    ("13:04:02", "update bays set status = 'CLOSED'", True), ("13:04:02", "update zones set status = 'CLOSED'", True)])
def test_cannot_respond(w, clock, change, blocked):
    ask(w)
    w.set(clock)
    if change:
        w.sql(change)
    pending = current(w)["pending_request"]
    assert (pending["can_respond"], pending["is_pickup_blocked"]) == (False, blocked)


@pytest.mark.parametrize("change", [
    "update reservations set status = 'RELEASED'", "update reservations set status = 'RESERVED'",
    "update reservations set status = 'OCCUPIED'", "update reservations set expires_at = '2026-12-24T13:04:02Z'"])
def test_cannot_respond_without_the_hold(w, change):
    ask(w)
    w.sql(change)
    assert current(w)["pending_request"]["can_respond"] is False


def test_closed_shift_shows_no_trip(w):
    confirm(w)
    w.sql("update shifts set duty_status = 'OFFLINE', offline_at = '2026-12-24T13:04:00Z'")
    out = current(w)
    assert (out["shift_id"], out["trip"], out["pending_request"]) == (None, None, None)


def test_trip_is_restored_and_others_see_nothing(w):
    trip = confirm(w)
    assert current(w)["trip"] == {"trip_id": trip, "is_pickup_blocked": False}
    w.driver("V2")
    other = current(w, "D-V2")
    assert (other["trip"], other["pending_request"]) == (None, None)
    w.sql("update trips set status = 'CANCELED'")
    assert current(w)["trip"] is None


def test_read_changes_nothing(w):
    ask(w)
    before = w.sql("select * from shifts"), w.count("outbox"), w.sql("select * from driver_requests")
    current(w)
    assert (w.sql("select * from shifts"), w.count("outbox"), w.sql("select * from driver_requests")) == before


def test_assignment_of_my_party_only(w):
    confirm(w)
    w.sql("update trip_passengers set seat_no = case participant_id when 'P1' then 'A' else 'B' end")
    out = run(w, views.assignment, "M-P1", "C-1042")
    assert out["party_pin"] == boarding_pin("pin-C-1042") and out["driver"] == {"display_name": "김*", "rating": None}
    assert (out["driver_eta_seconds"], out["leave_at"], out["seat_no"]) == (None, None, "A")
    text = json.dumps(out, ensure_ascii=False)
    assert "C-1043" not in text and "김도현" not in text and "문정" not in text


@pytest.mark.parametrize("status", ["NO_SHOW", "ALIGHTED"])
def test_member_who_left_the_ride_gets_no_pin(w, status):
    confirm(w)
    w.sql("update trip_passengers set status = %s where participant_id = 'P1'", status)
    with pytest.raises(views.ViewError) as e:
        run(w, views.assignment, "M-P1", "C-1042")
    assert e.value.reason == "ASSIGNMENT_NOT_READY"
    assert run(w, views.assignment, "M-P2", "C-1042")["party_pin"] == boarding_pin("pin-C-1042")


def test_member_without_a_ride_gets_no_pin(w, monkeypatch):
    confirm(w)
    w.sql("delete from trip_passengers where participant_id = 'P1'")
    made = []
    monkeypatch.setattr(views, "boarding_pin", made.append)
    with pytest.raises(views.ViewError) as e:
        run(w, views.assignment, "M-P1", "C-1042")
    assert (e.value.reason, made) == ("ASSIGNMENT_NOT_READY", [])


@pytest.mark.parametrize("member, call, reason", [
    ("M-P1", "없음", "CALL_NOT_FOUND"), ("M-P3", "C-1042", "NOT_CALL_MEMBER")])
def test_assignment_refused(w, member, call, reason):
    confirm(w)
    with pytest.raises(views.ViewError) as e:
        run(w, views.assignment, member, call)
    assert e.value.reason == reason


@pytest.mark.parametrize("change", [
    None, "update trip_parties set left_at = '2026-12-24T13:04:00Z'", "update trips set status = 'CANCELED'",
    "update calls set status = 'CANCELED'"])
def test_assignment_not_ready(w, change):
    if change:
        confirm(w)
        w.sql(change)
    with pytest.raises(views.ViewError) as e:
        run(w, views.assignment, "M-P1", "C-1042")
    assert e.value.reason == "ASSIGNMENT_NOT_READY"
