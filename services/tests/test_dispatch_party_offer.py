"""일행 전용 한 호출을 견적·확보에 넘겨도 되는지의 판정. DB와 저장 없이 돈다."""
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from core.http import utc_z
from dispatch.party_dispatch import Call, Fixed, Proposal, decide, is_same_ride

NOW = datetime.fromisoformat("2026-12-29T05:00:00+00:00")
STOPS = (("P2",), ("P1", "P3"))
FIXED = Fixed("C1", call_version=1, route_version=2, stops=STOPS)
CALL = Call(job_id="J1", status="REQUESTED", mode="PARTY_ONLY", call_version=1, route_version=2, headcount=3,
            participants=frozenset({"P1", "P2", "P3"}), confirmed=frozenset({"P1", "P2", "P3"}), wait_limit_at=NOW + timedelta(minutes=10),
            policy_id="FARE-12", agreed_cap=None, is_reserved=False, proposal=None)


def candidate(stops=STOPS, **changed):
    plan = {"stops": [{"sequence": i, "stop_id": f"STOP-{i}", "alight": list(ids)} for i, ids in enumerate(stops, 1)],
            "legs": [{} for _ in stops]}
    return {"candidate_id": "S-1", "route_plan_id": "SR-1", "route_plan_version": 1, "seat_count": 3,
            "calls": [{"call_id": "C1", "version": 1, "party_route_version": 2}], "route_plan": plan} | changed


def quote(**changed):
    shares = [{"participant_id": p, "estimate_krw": 3000} for p in ("P1", "P2", "P3")]
    return {"quote_id": "q1", "candidate_id": "S-1", "route_plan_id": "SR-1", "route_plan_version": 1, "leg_fares_krw": [5000, 4000],
            "estimated_income_krw": 9000, "valid_until": utc_z(NOW + timedelta(minutes=3)),
            "parties": [{"call_id": "C1", "policy_id": "FARE-12", "solo_estimate_krw": 9000, "pooled_estimate_krw": 9000, "saving_krw": 0,
                         "offered_cap_krw": 9000, "shares": shares}]} | changed


def said(call=CALL, built=None, priced=None, fixed=FIXED, job="J1", cost_until=NOW + timedelta(minutes=5), now=NOW):
    done = decide(fixed, call, built or candidate(), priced, job_id=job, cost_valid_until=cost_until, now=now)
    return done.action, done.reason


def test_matching_party_asks_for_a_quote_then_is_secured():
    assert said() == ("ASK_QUOTE", None)
    assert said(priced=quote()) == ("SECURE", None)


def held(status, expires_at=NOW + timedelta(seconds=30), call_status="PROVISIONAL"):
    return replace(CALL, status=call_status, proposal=Proposal("J1", status, expires_at))


@pytest.mark.parametrize("call", [held("DRIVER_PENDING"), held("CONFIRMED", NOW, "CONFIRMED"),
                                  held("CONFIRMED", NOW - timedelta(minutes=5), "CONFIRMED")])
def test_resuming_a_live_hold_only_replays(call):
    assert said(call) == ("REPLAY", None)


@pytest.mark.parametrize("call_status", ["BOARDED", "NO_SHOW", "COMPLETED"])
def test_confirmed_hold_is_replayed_after_the_ride_moves_on(call_status):
    assert said(held("CONFIRMED", call_status=call_status)) == ("REPLAY", None)


@pytest.mark.parametrize("call, reason", [
    (held("CLOSED", call_status="REQUESTED"), "PROPOSAL_CLOSED"),
    (held("DRIVER_PENDING", NOW), "PROPOSAL_EXPIRED"),
    (held("DRIVER_PENDING", call_status="CANCELED"), "STATE_MISMATCH"),
    (held("CONFIRMED", call_status="CANCELED"), "STATE_MISMATCH"),
    (held("CONFIRMED", call_status="PROVISIONAL"), "STATE_MISMATCH"),
    (held("SOMETHING"), "STATE_MISMATCH"),
])
def test_finished_or_contradicting_hold_is_neither_replayed_nor_held_again(call, reason):
    assert said(call, priced=quote()) == ("REJECT", reason)


def test_party_never_waits_for_a_representative_reply():
    assert said(replace(CALL, proposal=Proposal("J1", "REP_PENDING", NOW + timedelta(minutes=1)))) == ("REJECT", "REP_STAGE_NOT_ALLOWED")


@pytest.mark.parametrize("changed, reason", [
    ({"proposal": Proposal("J9", "DRIVER_PENDING", NOW + timedelta(minutes=1))}, "CALL_OWNED"),
    ({"job_id": "J9"}, "STALE_JOB"),
    ({"job_id": None}, "STALE_JOB"),
    ({"status": "CANCELED"}, "CALL_CHANGED"),
    ({"mode": "EXTERNAL_POOL"}, "NOT_PARTY_ONLY"),
    ({"mode": "SOLO"}, "NOT_PARTY_ONLY"),
    ({"is_reserved": True}, "RESERVATION_CALL"),
    ({"call_version": 2}, "CALL_CHANGED"),
    ({"route_version": 3}, "CALL_CHANGED"),
    ({"participants": frozenset({"P1", "P2", "P4"}), "confirmed": frozenset({"P1", "P2", "P4"})}, "PARTY_CHANGED"),
    ({"headcount": 2}, "PARTY_CHANGED"),
    ({"confirmed": frozenset({"P1", "P2"})}, "CONFIRMATION_WITHDRAWN"),
])
def test_anything_that_moved_is_not_secured(changed, reason):
    assert said(replace(CALL, **changed), priced=quote()) == ("REJECT", reason)


@pytest.mark.parametrize("stops", [(("P1", "P3"), ("P2",)), (("P2",), ("P1",), ("P3",)), (("P2",), ("P1",)), (("P2", "P1", "P3"),)])
def test_candidate_must_keep_the_confirmed_order(stops):
    assert said(built=candidate(stops)) == ("REJECT", "ORDER_MISMATCH")


@pytest.mark.parametrize("changed", [{"seat_count": 2}, {"calls": [{"call_id": "C1", "version": 2, "party_route_version": 2}]},
                                     {"calls": [{"call_id": "C1", "version": 1, "party_route_version": 2}, {"call_id": "C2"}]},
                                     {"route_plan": {}}])
def test_candidate_for_something_else_is_refused(changed):
    assert said(built=candidate(**changed)) == ("REJECT", "ORDER_MISMATCH")


def test_more_riders_than_seats():
    stops = (("P1", "P2", "P3", "P4", "P5"),)
    people = frozenset(stops[0])
    call = replace(CALL, headcount=5, participants=people, confirmed=people)
    assert said(call, fixed=replace(FIXED, stops=stops)) == ("REJECT", "UNSUPPORTED_VEHICLE")


def test_same_rider_twice_in_the_fixed_order():
    assert said(fixed=replace(FIXED, stops=(("P1", "P2"), ("P1", "P3")))) == ("REJECT", "ORDER_MISMATCH")


@pytest.mark.parametrize("field, reason", [("wait", "WAIT_EXPIRED"), ("cost", "COST_STALE")])
def test_limits_are_exclusive(field, reason):
    at = NOW + timedelta(minutes=1)
    limits = {"call": replace(CALL, wait_limit_at=at)} if field == "wait" else {"cost_until": at}
    assert said(**limits, now=at - timedelta(microseconds=1))[0] == "ASK_QUOTE"
    assert said(**limits, now=at) == ("REJECT", reason)


@pytest.mark.parametrize("changed", [{"valid_until": utc_z(NOW)}, {"route_plan_version": 2}, {"leg_fares_krw": [9000]}])
def test_quote_for_other_conditions_is_asked_again(changed):
    assert said(priced=quote(**changed)) == ("REJECT", "REQUOTE")


@pytest.mark.parametrize("stops", [(("P2",), (), ("P1", "P3")), (("P2",), ("P1", "P3"), ()), ()])
def test_empty_stop_is_not_an_order(stops):
    assert said(built=candidate(stops), fixed=replace(FIXED, stops=stops))[0] == "REJECT"
    assert said(built=candidate(stops), fixed=replace(FIXED, stops=stops))[1] == "ORDER_MISMATCH"
    assert not is_same_ride(replace(FIXED, stops=stops), [list(x) for x in stops])


def test_ride_order_at_acceptance():
    assert is_same_ride(FIXED, [["P2"], ["P3", "P1"]])
    for ride in ([["P1", "P3"], ["P2"]], [["P2"], ["P1"], ["P3"]], [["P2"]], [["P2"], ["P1", "P3", "P3"]]):
        assert not is_same_ride(FIXED, ride)
