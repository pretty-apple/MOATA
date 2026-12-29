"""예약 작업 한 건을 견적·칸 확보에 넘겨도 되는지의 판정. DB와 저장 없이 돈다."""
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from core.http import utc_z
from dispatch.reservation_hold import Call, Facts, Fixed, Proposal, decide

NOW = datetime.fromisoformat("2026-12-29T04:10:00+00:00")
PICKUP = NOW + timedelta(minutes=5)
FIXED = Fixed("C1", call_version=1, job_id="rsv-C1-v1", scheduled_at=PICKUP, search_from=PICKUP - timedelta(minutes=10),
              search_until=PICKUP, headcount=2, taxi_type="MEDIUM", generation=0)
CALL = Call(job_id="rsv-C1-v1", status="REQUESTED", version=1, route_version=1, policy_id="FARE-12", participant_id="P1", proposal=None,
            generation=1, scheduled_at=PICKUP)
FACTS = Facts(seats=4, has_route=True, cost_valid_until=NOW + timedelta(minutes=5), is_zone_open=True, is_bay_free=True)


def candidate(**changed):
    return {"candidate_id": "S-1", "route_plan_id": "SR-1", "route_plan_version": 1, "seat_count": 2,
            "calls": [{"call_id": "C1", "version": 1, "party_route_version": 1}],
            "route_plan": {"pickup_at": utc_z(PICKUP), "legs": [{}]}} | changed


def quote(**changed):
    fare = {"call_id": "C1", "policy_id": "FARE-12", "solo_estimate_krw": 9000, "pooled_estimate_krw": 9000, "saving_krw": 0,
            "offered_cap_krw": 9000, "shares": [{"participant_id": "P1", "estimate_krw": 9000}]}
    return {"quote_id": "q1", "candidate_id": "S-1", "route_plan_id": "SR-1", "route_plan_version": 1, "leg_fares_krw": [9000],
            "estimated_income_krw": 9000, "valid_until": utc_z(NOW + timedelta(minutes=3)), "parties": [fare]} | changed


def said(call=CALL, facts=FACTS, built=None, priced=None, fixed=FIXED, now=NOW):
    done = decide(fixed, call, facts, built or candidate(), priced, now=now)
    return done.action, done.reason, done.should_release


def held(status, call_status="PROVISIONAL", expires_at=NOW + timedelta(seconds=30), job="rsv-C1-v1", accepted=None):
    accepted = status == "CONFIRMED" if accepted is None else accepted
    return replace(CALL, job_id=None, status=call_status, generation=2, proposal=Proposal(job, status, expires_at, accepted))


def test_quote_is_asked_then_the_bay_is_secured():
    assert said() == ("ASK_QUOTE", None, False)
    assert said(priced=quote()) == ("SECURE", None, False)


@pytest.mark.parametrize("call", [held("DRIVER_PENDING"), held("CONFIRMED", "CONFIRMED"), held("CONFIRMED", "BOARDED"),
                                  held("CONFIRMED", "COMPLETED")])
def test_running_again_does_not_hold_twice(call):
    assert said(call) == ("REPLAY", None, False)


@pytest.mark.parametrize("call, reason", [
    (held("CLOSED", "REQUESTED"), "PROPOSAL_CLOSED"),
    (held("DRIVER_PENDING", expires_at=NOW), "PROPOSAL_EXPIRED"),
    (held("DRIVER_PENDING", "CANCELED"), "STATE_MISMATCH"),
    (held("REP_PENDING"), "STATE_MISMATCH"),
    (held("DRIVER_PENDING", job="rsv-C1-v0"), "CALL_OWNED"),
])
def test_finished_or_foreign_hold_is_not_held_again(call, reason):
    assert said(call, priced=quote())[:2] == ("REJECT", reason)


@pytest.mark.parametrize("changed, reason", [({"version": 2}, "CALL_CHANGED"), ({"status": "CANCELED"}, "CALL_CHANGED"),
                                             ({"job_id": None}, "STALE_JOB"), ({"job_id": "rsv-C1-v2"}, "STALE_JOB")])
def test_old_conditions_are_never_secured(changed, reason):
    assert said(replace(CALL, **changed), priced=quote()) == ("REJECT", reason, False)


@pytest.mark.parametrize("facts, reason", [
    ({"has_route": False}, "NO_ROUTE"), ({"cost_valid_until": NOW}, "COST_STALE"),
    ({"is_zone_open": False}, "ZONE_BLOCKED"), ({"is_bay_free": False}, "BAY_TAKEN")])
def test_passing_obstacles_keep_the_job_for_another_try(facts, reason):
    assert said(facts=replace(FACTS, **facts), priced=quote()) == ("REJECT", reason, False)


@pytest.mark.parametrize("fixed, facts, now, reason", [
    ({}, {}, PICKUP, "PICKUP_PASSED"),
    ({"taxi_type": "LARGE"}, {}, NOW, "UNSUPPORTED_VEHICLE"),
    ({}, {"seats": 1}, NOW, "OVER_CAPACITY")])
def test_job_that_can_never_be_held_is_released(fixed, facts, now, reason):
    assert said(fixed=replace(FIXED, **fixed), facts=replace(FACTS, **facts), now=now) == ("REJECT", reason, True)


@pytest.mark.parametrize("changed", [{"seat_count": 1}, {"calls": [{"call_id": "C1", "version": 2, "party_route_version": 1}]},
                                     {"route_plan": {"pickup_at": utc_z(PICKUP - timedelta(seconds=1)), "legs": [{}]}}, {"route_plan": {}}])
def test_candidate_must_match_the_reserved_ride(changed):
    assert said(built=candidate(**changed))[:2] == ("REJECT", "CANDIDATE_MISMATCH")


@pytest.mark.parametrize("changed", [{"valid_until": utc_z(NOW)}, {"route_plan_version": 2}])
def test_quote_for_other_conditions_is_asked_again(changed):
    assert said(priced=quote(**changed))[:2] == ("REJECT", "REQUOTE")


@pytest.mark.parametrize("now", [PICKUP, PICKUP + timedelta(seconds=1)])
def test_unaccepted_request_does_not_continue_from_the_scheduled_time(now):
    waiting = held("DRIVER_PENDING", expires_at=PICKUP + timedelta(seconds=30))
    assert said(waiting, now=now) == ("REJECT", "PICKUP_PASSED", True)


def test_request_is_still_open_until_just_before_the_scheduled_time():
    waiting = held("DRIVER_PENDING", expires_at=PICKUP + timedelta(seconds=30))
    assert said(waiting, now=PICKUP - timedelta(seconds=1)) == ("REPLAY", None, False)


def test_confirmed_ride_is_kept_after_the_scheduled_time():
    assert said(held("CONFIRMED", "CONFIRMED"), now=PICKUP + timedelta(minutes=5)) == ("REPLAY", None, False)


@pytest.mark.parametrize("changed", [{"generation": 2}, {"scheduled_at": PICKUP + timedelta(minutes=1)}])
def test_job_of_another_generation_or_time_is_neither_secured_nor_released(changed):
    assert said(replace(CALL, **changed), priced=quote()) == ("REJECT", "CALL_CHANGED", False)


@pytest.mark.parametrize("call", [replace(held("DRIVER_PENDING"), version=2), replace(held("CONFIRMED", "CONFIRMED"), scheduled_at=NOW)])
def test_hold_of_changed_conditions_is_not_resumed(call):
    assert said(call) == ("REJECT", "STATE_MISMATCH", False)


@pytest.mark.parametrize("call, now", [
    (held("CONFIRMED", "CONFIRMED", accepted=False), NOW),
    (held("CLOSED", "REQUESTED", accepted=True), NOW),
    (held("DRIVER_PENDING", accepted=True), PICKUP),
])
def test_acceptance_record_that_contradicts_the_state_is_left_alone(call, now):
    assert said(call, now=now) == ("REJECT", "STATE_MISMATCH", False)


@pytest.mark.parametrize("window", [
    {"search_from": PICKUP - timedelta(minutes=20)}, {"search_from": PICKUP - timedelta(minutes=5)},
    {"search_until": PICKUP - timedelta(minutes=5)}, {"search_until": PICKUP + timedelta(minutes=1)}])
def test_window_other_than_the_last_ten_minutes_holds_without_release(window):
    fixed = replace(FIXED, **window)
    for now in (NOW, PICKUP - timedelta(minutes=1), PICKUP):
        assert said(fixed=fixed, now=now) == ("REJECT", "STALE_WINDOW", False)
    waiting = held("DRIVER_PENDING", expires_at=PICKUP + timedelta(seconds=30))
    assert said(waiting, fixed=fixed, now=PICKUP) == ("REJECT", "STALE_WINDOW", False)


@pytest.mark.parametrize("now, expected", [
    (PICKUP - timedelta(minutes=20), ("REJECT", "SEARCH_NOT_OPEN", False)),
    (PICKUP - timedelta(minutes=10), ("ASK_QUOTE", None, False))])
def test_quote_opens_ten_minutes_before_the_scheduled_time(now, expected):
    later = replace(FACTS, cost_valid_until=PICKUP)
    assert said(facts=later, now=now) == expected


@pytest.mark.parametrize("accepted", [None, 0, 0.0, 1, "no"])
@pytest.mark.parametrize("status, call_status", [("DRIVER_PENDING", "PROVISIONAL"), ("CONFIRMED", "CONFIRMED")])
def test_only_a_real_boolean_counts_as_acceptance_evidence(accepted, status, call_status):
    call = held(status, call_status, expires_at=PICKUP + timedelta(seconds=30))
    call = replace(call, proposal=replace(call.proposal, has_acceptance=accepted))
    for now in (NOW, PICKUP):
        assert said(call, now=now) == ("REJECT", "STATE_MISMATCH", False)
