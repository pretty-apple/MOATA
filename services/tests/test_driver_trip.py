"""#93 기사 운행 상세. 실제 도착·탑승 경로와 동일한 테스트 운행을 사용한다."""
from itertools import count

import pytest
from psycopg.types.json import Jsonb
from test_boarding import add, make_shift
from test_trips import VERSION, arrive, make_solo, make_trip, snapshot

from core.http import utc_z

_numbers = count(930000)


@pytest.fixture(autouse=True)
def separate_accounts(monkeypatch):
    monkeypatch.setattr("test_boarding.numbers", _numbers)


def detail(api, trip):
    return api("GET", f"/driver/trips/{trip.id}", trip.driver.token)


def save_quote(api, trip, income):
    """배차가 확보할 때 남기는 견적 기록."""
    zone = api.sql("select zone_id from bays where bay_id = %s", trip.bay)[0][0]
    add(api, "dispatch_pickup_policy", zone_id=zone, pickup_point_id=f"P-{zone}", stop_seconds=60, cutoff_lead_seconds=60, revision=1)
    job = add(api, "dispatch_jobs", job_id=f"J-{trip.id}", request_body="{}")
    api.sql("insert into dispatch_context (proposal_id, job_id, candidate_id, zone_id, held_at, secure_by, quote_id, quote_until, snapshot)"
            " values (%s, %s, 'C1', %s, now(), now() + interval '90 seconds', 'Q1', now() + interval '90 seconds', %s)",
            trip.proposal, job, zone, Jsonb({"quote": {"estimated_income_krw": income}}))


def test_only_assigned_driver_can_read(api):
    trip, other = make_trip(api, [2]), make_trip(api, [2])
    path = f"/driver/trips/{trip.id}"
    before = snapshot(api, trip)
    for token in ("", trip.people[0].token):
        api("GET", path, token, 401, "UNAUTHORIZED")
    assert api("GET", path, other.driver.token, 403, "NOT_ASSIGNED_DRIVER") is None
    assert api("GET", "/driver/trips/trip_unknown", trip.driver.token, 404, "TRIP_NOT_FOUND") is None
    assert snapshot(api, trip) == before


def test_stops_and_reconnect(api):
    trip = make_trip(api, [2, 2], [3])
    before = snapshot(api, trip)
    data = detail(api, trip)
    assert detail(api, trip) == data
    assert snapshot(api, trip) == before
    assert data["trip_id"] == trip.id and data["status"] == "ASSIGNED"
    assert data["state_version"] == VERSION and data["boarding_deadline_at"] is None
    assert (data["passenger_count"], data["party_count"]) == (3, 2)
    assert data["estimated_income_krw"] is data["meter_total_krw"] is None
    assert (data["pickup"]["bay_id"], data["pickup"]["bay_name"], data["entrance_name"]) == (trip.bay, "3번 칸", "동문")
    stops = data["stops"]
    assert [(s["stop_id"], s["sequence"], s["kind"]) for s in stops] == [
        (trip.stops[n], n, "PICKUP" if n == 1 else "DROPOFF") for n in (1, 2, 3)]
    assert stops[0]["arrive_at"] == data["pickup_at"]
    assert all((s["lat"], s["lng"]) == (37.5154, 127.0731) for s in stops)
    assert {p["participant_id"] for p in stops[1]["passengers"]} == {p.participant for p in trip.calls[0].people}
    assert len(stops[0]["passengers"]) == 3 and len(stops[2]["passengers"]) == 1
    for p in stops[0]["passengers"]:
        assert set(p) == {"participant_id", "call_id", "display_name", "status", "alighted_at"}
        assert p["display_name"] == "김*" and p["status"] == "WAITING"
    assert "김윤서" not in str(data) and all(c.pin_ref not in str(data) for c in trip.calls)
    arrive(api, trip)
    deadline = api.sql("select boarding_deadline_at from trips where trip_id = %s", trip.id)[0][0]
    assert deadline is not None
    after = snapshot(api, trip)
    reconnected = detail(api, trip)
    assert reconnected["boarding_deadline_at"] == utc_z(deadline)
    assert reconnected["state_version"] == VERSION + 1
    assert snapshot(api, trip) == after


def test_left_party_and_absent_riders_keep_original_sequence(api):
    trip = make_trip(api, [2], [3, 4])
    gone, remaining = trip.calls
    api.sql("update trip_parties set left_at = now() where trip_party_id = %s", gone.party)
    api.sql("update trip_passengers set status = 'NO_SHOW' where ride_id = %s", remaining.people[0].ride)
    data = detail(api, trip)
    assert (data["party_count"], data["passenger_count"]) == (1, 1)
    assert [s["sequence"] for s in data["stops"]] == [1, 4]
    assert gone.id not in str(data) and remaining.people[0].participant not in str(data)
    assert data["stops"][1]["passengers"][0]["participant_id"] == remaining.people[1].participant


def test_solo_call_shows_the_requested_headcount(api):
    trip = make_trip(api, [2])
    make_solo(api, trip.calls[0].id, 3)
    data = detail(api, trip)
    assert (data["party_count"], data["passenger_count"]) == (1, 3)
    assert [len(s["passengers"]) for s in data["stops"]] == [1, 1]


@pytest.mark.parametrize("reason", ["ALL_PARTIES_CANCELED", "ALL_NO_SHOW"])
def test_cancellation_visible_after_release_without_rider_data(api, reason):
    trip = make_trip(api, [2])
    save_quote(api, trip, 14000)
    arrive(api, trip)
    api.sql("update trip_stops set meter_total = 12300 where stop_id = %s", trip.stops[2])
    hidden = ("entrance_name", "pickup_at", "boarding_deadline_at", "estimated_income_krw", "meter_total_krw")
    assert all(detail(api, trip)[name] is not None for name in hidden)
    end = api.sql("update trips set status = 'CANCELED', cancel_reason = %s, ended_at = now() where trip_id = %s returning ended_at",
                  reason, trip.id)[0][0]
    api.sql("update shifts set duty_status = 'ONLINE', state_version = state_version + 1 where shift_id = %s", trip.driver.shift)
    api.sql("update reservations set status = 'RELEASED' where proposal_id = %s", trip.proposal)
    before = snapshot(api, trip)
    data = detail(api, trip)
    assert (data["status"], data["cancel_reason"], data["canceled_at"]) == ("CANCELED", reason, utc_z(end))
    assert data["state_version"] == VERSION + 2  # 도착과 취소
    assert data["stops"] == [] and data["pickup"] is None and [data[name] for name in hidden] == [None] * 5
    assert data["passenger_count"] == data["party_count"] == 0
    assert trip.people[0].participant not in str(data) and "'lat'" not in str(data)
    assert snapshot(api, trip) == before


def test_estimated_income_comes_from_the_saved_quote(api):
    trip = make_trip(api, [2])
    save_quote(api, trip, 14000)
    assert detail(api, trip)["estimated_income_krw"] == 14000


def test_past_trip_is_readable_from_the_next_shift(api):
    """지금 근무가 아니라 그 운행을 맡았던 기사로 확인한다."""
    trip = make_trip(api, [2])
    api.sql("update trips set status = 'COMPLETED', ended_at = now() where trip_id = %s", trip.id)
    api.sql("update shifts set duty_status = 'OFFLINE', offline_at = now() where shift_id = %s", trip.driver.shift)
    api.sql("insert into shifts (driver_id, vehicle_id, registration_id) select driver_id, vehicle_id, registration_id from shifts where shift_id = %s",
            trip.driver.shift)
    assert detail(api, trip)["status"] == "COMPLETED"
    api("GET", f"/driver/trips/{trip.id}", make_shift(api).token, 403, "NOT_ASSIGNED_DRIVER")


def test_completed_trip_keeps_meter_and_does_not_report_cancellation(api):
    trip = make_trip(api, [2])
    api.sql("update trip_stops set meter_total = 12300, eta = null where stop_id = %s", trip.stops[2])
    api.sql("update trips set status = 'COMPLETED', ended_at = now() where trip_id = %s", trip.id)
    api.sql("update trip_passengers set status = 'ALIGHTED' where ride_id = %s", trip.people[0].ride)
    data = detail(api, trip)
    assert data["status"] == "COMPLETED" and data["meter_total_krw"] == 12300
    assert data["stops"][1]["arrive_at"] is None
    assert data["cancel_reason"] is data["canceled_at"] is None
