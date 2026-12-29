"""단독 호출은 대표 한 명·하차지 한 곳에 인원이 1~4명이다 (#345). DB 없이 돈다."""
from datetime import datetime, timezone

import pytest

from dispatch import rules

NOW = datetime(2026, 12, 29, 13, 0, tzinfo=timezone.utc)

REP = {"role": "REPRESENTATIVE", "status": "ACTIVE", "dropoff": "POINT(127 37)"}
FRIEND = {**REP, "role": "MEMBER"}


def solo(headcount, people=(REP,), taxi="MEDIUM", mode="SOLO", limits=True):
    saved = {"headcount": headcount, "taxi_type": taxi, "gender_rule": None, "max_size": None} if limits else None
    return {"C-1": {"mode": mode, "people": list(people), "limits": saved}}


@pytest.mark.parametrize("headcount", [1, 2, 3, 4])
def test_one_representative_takes_the_requested_seats(headcount):
    assert rules.check_group(solo(headcount), headcount) is None


@pytest.mark.parametrize("headcount, seats", [(2, 1), (2, 3), (4, 3), (1, 4)], ids=["부족", "초과", "4인 부족", "1인에 4석"])
def test_seats_other_than_the_saved_headcount_are_refused(headcount, seats):
    assert rules.check_group(solo(headcount), seats) == "PARTY_INELIGIBLE"


@pytest.mark.parametrize("headcount", [0, 5, -1])
def test_a_headcount_no_vehicle_takes_is_refused(headcount):
    assert rules.check_group(solo(headcount), headcount) == "PARTY_INELIGIBLE"


@pytest.mark.parametrize("headcount, seats", [(2.0, 2), (True, 1), ("2", "2"), (None, None), (2, 2.0)])
def test_counts_must_be_whole_numbers(headcount, seats):
    assert rules.check_group(solo(headcount), seats) in ("PARTY_CHANGED", "PARTY_INELIGIBLE")


@pytest.mark.parametrize("people", [
    (), (REP, FRIEND), (REP, REP), (FRIEND,), ({**REP, "status": "WITHDRAWN"},), ({**REP, "dropoff": None},),
], ids=["없음", "참여자 추가", "대표 복제", "대표 아님", "비활성", "하차지 없음"])
def test_a_solo_call_has_exactly_one_representative_with_a_dropoff(people):
    assert rules.check_group(solo(2, people), 2) == "PARTY_INELIGIBLE"


def test_missing_conditions_and_other_cars_are_refused():
    assert rules.check_group(solo(2, limits=False), 2) == "PARTY_CHANGED"
    assert rules.check_group(solo(2, taxi="LARGE"), 2) == "PARTY_INELIGIBLE"


def test_party_only_still_needs_every_rider_saved():
    assert rules.check_group(solo(2, mode="PARTY_ONLY"), 2) == "PARTY_CHANGED"
    assert rules.check_group(solo(2, (REP, FRIEND), mode="PARTY_ONLY"), 2) is None


@pytest.mark.parametrize("seats, reason", [(2, None), (4, None), (5, "INSUFFICIENT_SEATS")])
def test_the_car_must_still_have_the_seats(seats, reason):
    need = {"proposal_id": "p", "is_pool": False, "seat_count": seats}
    driver = {"approval_status": "APPROVED", "driver_status": "ACTIVE", "duty_status": "ONLINE", "has_trip": False, "asked_by": None,
              "vehicle_status": "ACTIVE", "taxi_type": "MEDIUM", "is_same_driver": True, "is_same_vehicle": True,
              "valid_from": NOW, "valid_to": None, "capacity": 4, "vehicle_capacity": 4, "recorded_at": NOW}
    assert rules.check_driver(need, driver, NOW) == reason
