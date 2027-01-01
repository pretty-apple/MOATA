"""예약 한 건이 등록 → 확보 → 기사 요청 → 수락 → 운행으로 이어지고, 네 화면의 조회가 같은 운행을 가리키는지 (#349). 길찾기 답만 대역이다."""
import asyncio
import os
from uuid import uuid4

import pytest
from test_dispatch_reservation_registration import CALL
from test_dispatch_reservation_worker import JOB, connector, cycle, prepare, venue
from test_dispatch_store import dsn, run, w  # noqa: F401

from core.http import ApiError, utc_z
from dispatch import admin, cancel, engine_adapter, expiry, pipeline, service, views
from reservations import service as reservations
from reservations.schemas import ReservationEdit

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def read_all(w, monkeypatch):  # noqa: F811
    """(승객의 예약 상세, 승객의 배정, 기사의 지금 배차, 운영자의 호출 상세)"""
    monkeypatch.setattr(reservations.db, "connection", connector(w))
    member, number = w.member("P1R"), w.one("select reservation_id from calls where call_id = %s", CALL)
    return (asyncio.run(reservations.get_reservation(member, number)),
            run(w, lambda c: views.assignment(c, member, CALL)) if w.count("trips") else None,
            run(w, lambda c: views.driver_current(c, "D-V1", engine_adapter.request_viewer(service.request_view), views.trip_view)),
            run(w, lambda c: admin.read_call(c, CALL)))


def accept(w):  # noqa: F811
    pid, body = w.one("select proposal_id from driver_requests"), {"version": 1, "attempt_no": 1, "decision": "ACCEPTED", "decline_reason": None}
    return run(w, lambda c: service.reply_driver(c, "D-V1", pid, body, uuid4(), "h", w.supply({("V1", "A"): "13:08:00"})))


@pytest.mark.parametrize("is_accepted", [False, True], ids=["기사에게 물은 뒤", "운행 확정 뒤"])
def test_a_reservation_already_offered_is_not_changed_under_the_driver(w, monkeypatch, is_accepted):  # noqa: F811
    """승객의 예약 변경은 거절되고, 기사가 본 시각 그대로 운행 한 건이 된다."""
    sources = prepare(w, monkeypatch)
    assert cycle(w, sources)[JOB]["outcome"] == "APPLIED"
    if is_accepted:
        accept(w)
    monkeypatch.setattr(reservations.db, "connection", connector(w))
    number = w.one("select reservation_id from calls where call_id = %s", CALL)
    edit = ReservationEdit(scheduled_at=w.at("13:40:00"), confirmed_fare_estimate_krw=9000)
    with pytest.raises(ApiError) as refused:
        asyncio.run(reservations.update_reservation(w.member("P1R"), number, edit))
    assert refused.value.error == "RESERVATION_CHANGE_FAILED"
    if not is_accepted:
        assert accept(w)["data"]["proposal_status"] == "CONFIRMED"
    assert w.sql("select status, version, scheduled_at from calls where call_id = %s", CALL) == [("CONFIRMED", 1, w.at("13:12:00"))]
    assert w.count("trips") == 1 and w.one("select start_at from reservations where status = 'RESERVED'") == w.at("13:12:00")


@pytest.mark.parametrize("taxi, via", [("MEDIUM", False), ("MEDIUM", True), ("DELUXE", False)], ids=["일반", "일반 경유", "모범"])
def test_one_reservation_becomes_one_ride_seen_the_same_everywhere(w, monkeypatch, taxi, via):  # noqa: F811
    monkeypatch.setenv("JWT_SECRET", "test-secret-test-secret-test-secret")
    prepare(w, monkeypatch, taxi)
    w.sql("update call_conditions set headcount = 2, zone_id = 'A' where call_id = %s", CALL)
    if via:
        w.sql("update calls set via = 'SRID=4326;POINT(127.09 37.51)', via_name = '모아빌딩', via_address = '서울 송파구 잠실동 27-1' where call_id = %s", CALL)
    sources, at = venue(), w.at("13:12:00")
    assert cycle(w, sources)[JOB]["outcome"] == "APPLIED"

    booked, _, driver, seen = read_all(w, monkeypatch)
    asked = driver["pending_request"]
    assert (booked["status"], booked["trip_id"], seen["call_status"], seen["trip_id"]) == ("PROVISIONAL", None, "PROVISIONAL", None)
    assert (asked["passenger_count"], asked["pickup_at"], asked["can_respond"]) == (2, utc_z(at), True)

    trip = accept(w)["data"]["trip_id"]
    cycle(w, sources)
    assert run(w, expiry.settle) == 0 and run(w, cancel.close_expired_waiting) == 0
    assert [w.count(t) for t in ("dispatch_jobs", "proposals", "driver_requests", "trips", "trip_passengers")] == [1] * 5

    booked, mine, driver, seen = read_all(w, monkeypatch)
    assert {booked["trip_id"], mine["trip_id"], driver["trip"]["trip_id"], seen["trip_id"]} == {trip}
    assert {booked["status"], mine["call_status"], seen["call_status"]} == {"CONFIRMED"}
    assert {booked["scheduled_at"], mine["pickup_at"], driver["trip"]["pickup_at"], seen["proposals"][0]["pickup_at"]} == {utc_z(at)}
    bay = asked["pickup"]["bay_id"]
    assert {mine["pickup"]["bay_id"], driver["trip"]["pickup"]["bay_id"], seen["final_pickup"]["bay_id"]} == {bay}
    vehicle, plate = w.sql("select vehicle_id, plate_number from vehicles where driver_id = 'D-V1'")[0]
    assert mine["vehicle"]["plate_number"] == plate and mine["vehicle"]["taxi_type"] == taxi
    assert [r["vehicle_id"] for r in seen["proposals"][0]["driver_requests"]] == [vehicle] and driver["duty_status"] == "ASSIGNED"
    assert driver["trip"]["parties"][0]["passenger_count"] == seen["headcount"] == booked["headcount"] == 2
    assert w.count("reservations", "status = 'RESERVED'") == 1 and w.count("reservations") == 1
