from datetime import datetime, timedelta, timezone

import pytest

from dispatch import cancel_rules as rules

NOW = datetime(2026, 12, 24, 13, 4, tzinfo=timezone.utc)
SECOND = timedelta(seconds=1)
TRIP = {"driver_id": "d1", "state_version": 3, "status": "ASSIGNED", "started_at": None, "boarded_count": 0}


@pytest.mark.parametrize("reason, eligible, duty, rematch", [
    ("ETC", True, "ONLINE", True), ("CANNOT_ARRIVE_ON_TIME", False, "OFFLINE", True), ("VEHICLE_BREAKDOWN", True, "OFFLINE", False)])
def test_driver_cancel(reason, eligible, duty, rematch):
    assert rules.driver_cancel(TRIP, "d1", 3, reason, eligible) == {"error": None, "duty_status": duty, "can_rematch": rematch}


@pytest.mark.parametrize("changes, driver, version, reason, error", [
    ({}, "d2", 3, "ETC", "NOT_ASSIGNED_DRIVER"), ({}, "d1", 2, "ETC", "STATE_VERSION_CONFLICT"),
    ({"started_at": NOW}, "d1", 3, "ETC", "TRIP_NOT_CANCELABLE"), ({"boarded_count": 1}, "d1", 3, "ETC", "TRIP_NOT_CANCELABLE"),
    ({"status": "CANCELED"}, "d1", 3, "ETC", "TRIP_NOT_CANCELABLE"), ({}, "d1", 3, "ACCIDENT", "INVALID_REASON")])
def test_driver_cancel_refused(changes, driver, version, reason, error):
    assert rules.driver_cancel({**TRIP, **changes}, driver, version, reason, True) == {"error": error}


@pytest.mark.parametrize("limit, can, expected", [
    (NOW + SECOND, True, "REMATCH"), (NOW, True, "UNMATCHED"), (None, True, "HOLD"), (NOW + SECOND, False, "UNMATCHED")])
def test_after_cancel(limit, can, expected):
    assert rules.after_cancel(limit, NOW, can) == expected


@pytest.mark.parametrize("count, clock, until", [
    (2, "22:04:00", None), (3, "00:00:00", "23:00:00"), (3, "22:59:59", "23:00:00"), (9, "22:59:59", "23:00:00"),
    (3, "23:00:00", None), (3, "23:59:59", None)])
def test_third_self_cancel_blocks_new_calls_until_eleven(count, clock, until):
    """시각은 모두 한국 시각이다. 23시가 지났으면 다음 날로 넘기지 않는다."""
    found = rules.restricted_until(count, datetime.fromisoformat(f"2026-12-24T{clock}+09:00").astimezone(timezone.utc))
    assert found == (until and datetime.fromisoformat(f"2026-12-24T{until}+09:00"))


def kept_pair(registered=("A", "B"), selected=("B", "A"), kept=(("A", "B"), ("C", "D")), latest=None, source="t1"):
    latest = latest or dict.fromkeys("ABCD", ("t1", "DRIVER_CANCELED"))
    return rules.is_same_kept_pair(list(registered), list(selected), [list(k) for k in kept], latest, source)


def test_kept_pair_in_any_order():
    assert kept_pair()


@pytest.mark.parametrize("changes", [
    {"selected": ("A", "C")}, {"selected": ("A",)}, {"selected": ("A", "A")}, {"selected": ("A", "B", "C")},
    {"registered": ("A", "C"), "selected": ("A", "C")},
    {"source": None, "latest": dict.fromkeys("AB", (None, "DRIVER_CANCELED"))},
    {"latest": {"A": ("t2", "DRIVER_CANCELED"), "B": ("t1", "DRIVER_CANCELED")}}])
def test_kept_pair_refused(changes):
    assert not kept_pair(**changes)


def absent(targets, now=NOW, arrived=NOW - 180 * SECOND, call=True, **statuses):
    people = [{"participant_id": i, "status": s} for i, s in ({"p1": "WAITING", "p2": "WAITING"} | statuses).items()]
    return rules.no_show(people, targets, arrived_at=arrived, deadline=NOW, has_server_call=call, now=now)


def test_partial_then_last_no_show():
    assert absent(["p1"]) == {"error": None, "no_show": ["p1"], "ends_trip": False}
    assert absent(["p2"], p1="NO_SHOW")["ends_trip"] is True
    assert absent(["p2"], p1="BOARDED")["ends_trip"] is False


@pytest.mark.parametrize("kw, error", [
    ({"arrived": None}, "NOT_ARRIVED"), ({"arrived": NOW + SECOND}, "NOT_ARRIVED"), ({"now": NOW - SECOND}, "DEADLINE_NOT_PASSED"), ({"call": False}, "CONTACT_NOT_CONFIRMED"),
    ({"p1": "BOARDED"}, "PASSENGER_NOT_ELIGIBLE")])
def test_no_show_refused(kw, error):
    assert absent(["p1"], **kw) == {"error": error}
