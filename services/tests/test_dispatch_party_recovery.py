from datetime import datetime, timedelta, timezone

import pytest

from dispatch import party_recovery as recovery

NOW = datetime(2026, 12, 24, 13, 4, tzinfo=timezone.utc)
SECOND, MINUTE = timedelta(seconds=1), timedelta(minutes=1)
STATE = {"is_representative": True, "is_trip_active": True, "has_boarded": False, "arrived_at": None, "canceled_at": NOW,
         "wait_limits": [NOW + 10 * MINUTE]}
BODY = {"decision": "REMATCH_WITH_CAP", "state_version": 4, "confirmed_headcount": 2, "confirmed_cap_krw": 15000}


def choices(now=NOW, **changes):
    return recovery.options({**STATE, **changes}, now)["choices"]


def test_window_is_the_earlier_of_five_minutes_and_each_limit():
    assert recovery.options(STATE, NOW)["decide_by"] == NOW + 5 * MINUTE
    assert recovery.options({**STATE, "wait_limits": [NOW + 10 * MINUTE, NOW + MINUTE]}, NOW)["decide_by"] == NOW + MINUTE


@pytest.mark.parametrize("now, changes", [
    (NOW + 5 * MINUTE, {}), (NOW, {"arrived_at": NOW}), (NOW, {"wait_limits": [None]}), (NOW, {"wait_limits": []})])
def test_rematch_closed(now, changes):
    assert choices(now, **changes) == ["DEPART_WITH_REMAINING", "CANCEL_FREE"]


@pytest.mark.parametrize("changes", [{"is_representative": False}, {"is_trip_active": False}, {"has_boarded": True}, {"canceled_at": NOW + SECOND}])
def test_nothing_to_choose(changes):
    assert choices(**changes) == []


def decide(now=NOW, state=STATE, **changes):
    return recovery.check_decision(state, now, {**BODY, **changes}, state_version=4, headcount=2, cap_krw=15000)


def test_decision():
    assert decide() is None
    assert decide(NOW + 5 * MINUTE - SECOND) is None
    assert decide(NOW + 5 * MINUTE) == "RECOVERY_OPTION_UNAVAILABLE"
    assert decide(state={**STATE, "is_representative": False}) == "NOT_CALL_REPRESENTATIVE"
    assert decide(state_version=3) == "STATE_VERSION_CONFLICT"
    assert decide(confirmed_cap_krw=16000) == decide(confirmed_headcount=1) == "RECOVERY_OPTION_UNAVAILABLE"


@pytest.mark.parametrize("field, value, error", [
    ("state_version", True, "STATE_VERSION_CONFLICT"), ("confirmed_headcount", True, "RECOVERY_OPTION_UNAVAILABLE"),
    ("confirmed_cap_krw", False, "RECOVERY_OPTION_UNAVAILABLE")])
def test_booleans_are_not_numbers(field, value, error):
    body = {**BODY, "state_version": 1, "confirmed_headcount": 1, "confirmed_cap_krw": 0, field: value}
    assert recovery.check_decision(STATE, NOW, body, state_version=1, headcount=1, cap_krw=0) == error
