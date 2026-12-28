from datetime import datetime, timedelta, timezone

import pytest

from dispatch import bay_change

NOW = datetime(2026, 12, 24, 13, 4, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)
ZONE = {"zone_id": "B", "status": "OPEN", "blocked": []}


def bay(n, **changes):
    return {"bay_id": f"B-{n}", "zone_id": "B", "status": "OPEN", "blocked": [], **changes}


def held(n, status="RESERVED", start=0, end=5, expires=10):
    return {"bay_id": f"B-{n}", "status": status, "start_at": NOW + start * MINUTE, "end_at": NOW + end * MINUTE,
            "expires_at": NOW + expires * MINUTE}


def found(bays=None, reservations=(), zone=ZONE):
    return bay_change.replacement_bays("B-1", zone, bays or [bay(1), bay(2)], reservations if reservations is None else list(reservations),
                                       start_at=NOW, end_at=NOW + 5 * MINUTE, now=NOW)


def test_open_bay_of_the_same_zone():
    assert found([bay(1), bay(3), bay(2), bay(4, zone_id="A"), bay(5, status="CLOSED"), bay(6, blocked=None),
                  bay(7, blocked=[(NOW, None)])]) == ["B-2", "B-3"]


@pytest.mark.parametrize("reservation", [held(2), held(2, "HELD"), held(2, "OCCUPIED", -30, -20)])
def test_taken(reservation):
    assert found(reservations=[reservation]) == []


@pytest.mark.parametrize("reservation", [held(2, "RELEASED"), held(2, "HELD", expires=0), held(2, start=5, end=9)])
def test_free(reservation):
    assert found(reservations=[reservation]) == ["B-2"]


@pytest.mark.parametrize("zone", [{**ZONE, "status": "CLOSED"}, {**ZONE, "blocked": [(NOW - MINUTE, NOW + MINUTE)]},
                                  {"zone_id": "B", "status": "OPEN"}])
def test_zone_without_grounds(zone):
    assert found(zone=zone) == []


def test_unknown_reservations():
    assert found(reservations=None) == []


def test_unnamed_and_duplicate_bays():
    assert found([bay(2, bay_id=None), bay(3), bay(3)]) == ["B-3"]
    assert found([bay(2), bay(2, status="CLOSED")]) == []


@pytest.mark.parametrize("reservation", [
    {"bay_id": "B-2", "status": "HELD"}, held(2, "HELD") | {"expires_at": None}, held(2) | {"bay_id": None},
    held(3) | {"status": None}, held(3) | {"end_at": None}])
def test_unreadable_reservation_holds_everything(reservation):
    assert found(reservations=[reservation]) == []


@pytest.mark.parametrize("zone", [{"status": "OPEN", "blocked": []}, {**ZONE, "zone_id": None}, {**ZONE, "blocked": [(None, None)]}])
def test_zone_without_identity_or_readable_control(zone):
    assert found([bay(2, zone_id=None)], zone=zone) == []
    assert found(zone=zone) == []


def test_bay_with_unreadable_control():
    assert found([bay(2, blocked=[(None, NOW)])]) == []
