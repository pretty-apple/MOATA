"""전환 이력을 최초 호출에 묶어 성과를 분류한다. 비율과 분모는 정하지 않는다."""
import asyncio
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from test_dispatch_store import dsn, run, w  # noqa: F401

from dispatch.mode_outcomes import Call, classify, read, summarize, summarize_period

needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
T = datetime(2026, 12, 29, 13, 0, tzinfo=timezone.utc)
PEOPLE = frozenset({"M1", "M2"})


def call(call_id, status="CONFIRMED", parent=None, minute=0, assigned=None, reason=None, members=PEOPLE, reserved=False, zone="A", ended=None):
    if status == "CONFIRMED" and assigned is None:
        assigned = minute + 3
    return Call(call_id, parent, status, reason, members, T + timedelta(minutes=minute), None if assigned is None else T + timedelta(minutes=assigned), reserved, zone,
                None if ended is None else T + timedelta(minutes=ended))


def switched(call_id, parent=None, minute=0, **kw):
    return call(call_id, "CANCELED", parent, minute, reason="MODE_CHANGED", **kw)


def one(*calls):
    [demand] = classify(calls)
    return demand


def flags(d):
    return d.outcome, d.switches, d.is_first_condition_success, d.is_final_assigned, d.is_success_after_switch, d.wait_seconds


def test_success_without_switching():
    assert flags(one(call("C1"))) == ("ASSIGNED", 0, True, True, False, 180)


def test_repeated_switches_are_one_demand_waiting_from_the_first_request():
    d = one(switched("C1"), switched("C2", "C1", 2), call("C3", parent="C2", minute=4))
    assert (d.first_call_id, d.call_ids, d.anomaly) == ("C1", ("C1", "C2", "C3"), None)
    assert flags(d) == ("ASSIGNED", 2, False, True, True, 7 * 60)


@pytest.mark.parametrize("last, outcome", [("UNMATCHED", "UNASSIGNED"), ("REQUESTED", "PENDING"), ("PROVISIONAL", "PENDING"),
                                           ("CANCELED", "CANCELED")])
def test_unassigned_demand_has_no_wait(last, outcome):
    assert flags(one(switched("C1"), call("C2", last, "C1", 2))) == (outcome, 1, False, False, False, None)


@pytest.mark.parametrize("status", ["BOARDED", "COMPLETED", "NO_SHOW"])
def test_assignment_survives_later_progress(status):
    assert flags(one(call("C1", status, assigned=3))) == ("ASSIGNED", 0, True, True, False, 180)


def test_canceled_after_assignment_is_kept_apart():
    assert flags(one(call("C1", "CANCELED", assigned=3))) == ("ASSIGNMENT_CANCELED", 0, False, False, False, None)


@pytest.mark.parametrize("first", [call("C1", "CANCELED", reason="CHANGE_OF_PLAN"), call("C1", "UNMATCHED")])
def test_ordinary_rebooking_is_a_new_demand(first):
    found = classify([first, call("C2", parent="C1", minute=5)])
    assert [(d.first_call_id, d.switches, d.wait_seconds) for d in found][1] == ("C2", 0, 180)
    assert [d.anomaly for d in found] == [None, None]


@pytest.mark.parametrize("calls, anomaly", [
    ([switched("C1"), call("C2", parent="C1", minute=2, members=frozenset({"M1", "M3"}))], "COMPOSITION_CHANGED"),
    ([switched("C1"), call("C2", parent="C1", minute=2, members=frozenset({"M1"}))], "COMPOSITION_CHANGED"),
    ([call("C2", parent="C9")], "LINK_MISSING"),
    ([switched("C1")], "LINK_MISSING"),
    ([switched("C1"), call("C2", parent="C1"), call("C3", parent="C1")], "LINK_AMBIGUOUS"),
    ([switched("C1", "C2"), switched("C2", "C1")], "CYCLE"),
    ([switched("C1", "C1")], "CYCLE"),
    ([switched("C1", reserved=True), call("C2", parent="C1", minute=2)], "RESERVED_SWITCH"),
    ([switched("C1", assigned=1), call("C2", parent="C1", minute=2)], "ASSIGNED_BEFORE_SWITCH"),
    ([call("C1"), call("C1", "UNMATCHED")], "CONFLICTING_HISTORY"),
    ([call("C1", members=frozenset())], "DATA_MISSING"),
    ([replace(call("C1"), assigned_at=None)], "DATA_MISSING"),
])
def test_anomalies_are_shown_and_never_scored(calls, anomaly):
    d = one(*calls)
    assert d.anomaly == anomaly
    assert flags(d) == (None, None, None, None, None, None)
    assert set(d.call_ids) == {c.call_id for c in calls}


def test_duplicate_history_and_order_do_not_change_the_result():
    calls = [switched("C1"), call("C2", parent="C1", minute=2)]
    assert classify([calls[1], calls[0], calls[1]]) == classify(calls)


def test_reservation_wait_is_not_measured_from_the_request():
    d = one(call("C1", reserved=True))
    assert (d.outcome, d.is_reserved, d.wait_seconds) == ("ASSIGNED", True, None)


def test_member_ids_are_not_shown():
    assert "M1" not in repr(call("C1")) and "M1" not in repr(classify([call("C1")]))


def test_unassigned_wait_runs_to_the_real_end_and_is_kept_apart():
    d = one(switched("C1"), call("C2", "UNMATCHED", "C1", 2, ended=9))
    assert (d.wait_seconds, d.unassigned_wait_seconds) == (None, 9 * 60)
    for still in (call("C1", "REQUESTED"), call("C1", "UNMATCHED"), call("C1", "UNMATCHED", ended=9, reserved=True), call("C1", ended=9)):
        assert one(still).unassigned_wait_seconds is None


def test_a_ride_lost_after_assignment_is_not_an_unassigned_wait():
    d = one(call("C1", "UNMATCHED", assigned=3, ended=9))
    assert (d.outcome, d.is_final_assigned, d.unassigned_wait_seconds) == ("UNASSIGNED", False, None)


@pytest.mark.parametrize("since, until", [(T.replace(tzinfo=None), T), (T, T.replace(tzinfo=None))])
def test_a_period_without_a_time_zone_is_refused_before_reading(since, until):
    with pytest.raises(ValueError):
        asyncio.run(summarize_period(None, since, until))


def test_zone_change_is_reported_as_leaving_and_entering():
    same = one(switched("C1"), call("C2", parent="C1", minute=2))
    moved = one(switched("C1"), switched("C2", "C1", 2, zone="B"), call("C3", parent="C2", minute=4, zone="A"))
    assert same.zone_moves == ()
    assert moved.zone_moves == (("A", "B"), ("B", "A"))
    assert (moved.anomaly, moved.switches, moved.wait_seconds) == (None, 2, 7 * 60)


def test_rates_count_first_calls_and_leave_exceptions_out():
    three = frozenset({"M1", "M2", "M3"})
    found = classify([
        call("A"), switched("B1"), call("B2", parent="B1", minute=2), switched("C1", members=three), call("C2", "REQUESTED", "C1", 2, members=three),
        call("D", "UNMATCHED", ended=10), call("E", "CANCELED", assigned=3), call("X", parent="NONE"),
    ])
    assert summarize(found) == {
        "origins": 5, "people": 11, "first_condition_success": (1, 5), "final_assigned": (2, 5), "success_after_switch": (1, 2),
        "pending": 1, "exceptions": 1, "success_wait_seconds": [180, 300], "unassigned_wait_seconds": [600],
    }


def test_riders_who_are_not_members_are_counted():
    """혼자 타기의 동승자는 회원으로 저장되지 않는다."""
    solo = replace(call("C1", members=frozenset({"M1"})), headcount=3)
    assert summarize(classify([solo, call("C2")]))["people"] == 3 + 2
    fewer = [replace(switched("C1"), headcount=2), replace(call("C2", parent="C1", minute=2), headcount=1)]
    assert one(*fewer).anomaly == "COMPOSITION_CHANGED"


def test_empty_summary_has_empty_denominators():
    found = summarize([])
    assert (found["final_assigned"], found["success_after_switch"], found["success_wait_seconds"]) == ((0, 0), (0, 0), [])


def save(w, call_id, minute, status, parent=None, people=("P1", "P2"), events=()):
    at = w.at("10:00:00") + timedelta(minutes=minute)
    party = f"PA-{call_id}"
    w.add("parties", party_id=party, party_status="ACTIVE", mode="PARTY_ONLY")
    for seq, who in enumerate(people):
        w.person(f"{who}-{call_id}", party, seq, member=f"MB-{who}")
    w.add("calls", call_id=call_id, party_id=party, policy_id="FARE-12", origin="SRID=4326;POINT(127.0731 37.5154)", origin_name="잠실종합운동장",
          mode="PARTY_ONLY", requested_at=at, wait_limit_at=at + timedelta(minutes=30), payment_type="CARD", request_key=call_id,
          parent_call_id=parent, status=status)
    for after, reason, later in events:
        w.add("call_events", call_id=call_id, after_status=after, reason=reason, actor="SYSTEM", occurred_at=at + timedelta(minutes=later))


@needs_db
def test_reads_the_whole_chain_from_any_call_in_the_period(w):
    for n, who in enumerate(("P1", "P2"), 1):
        w.add("members", member_id=f"MB-{who}", phone=f"0107000000{n}", name="김윤서", gender="FEMALE", birth_date="2001-03-15", phone_verified=True)
    save(w, "H-1", 0, "CANCELED", events=[("CANCELED", "MODE_CHANGED", 2)])
    save(w, "H-2", 2, "COMPLETED", parent="H-1", events=[("CONFIRMED", None, 1), ("REQUESTED", None, 2), ("CONFIRMED", None, 4), ("COMPLETED", None, 20)])
    found = run(w, lambda conn: read(conn, w.at("10:01:00"), w.at("10:05:00")))
    assert [c.call_id for c in found] == ["H-1", "H-2"]
    [d] = classify(found)
    assert (d.first_call_id, d.switches, d.outcome, d.wait_seconds, d.anomaly) == ("H-1", 1, "ASSIGNED", 6 * 60, None)
    assert (d.people, d.zone_moves, found[0].ended_at) == (2, (), w.at("10:02:00"))
    assert run(w, lambda conn: read(conn, w.at("14:00:00"), w.at("15:00:00"))) == []


@needs_db
@pytest.mark.parametrize("reason, earlier, later", [("MODE_CHANGED", (1, [360]), (0, [])), ("CHANGE_OF_PLAN", (1, []), (1, [240]))])
def test_each_demand_is_counted_only_in_the_period_of_its_first_call(w, reason, earlier, later):
    for n, who in enumerate(("P1", "P2"), 1):
        w.add("members", member_id=f"MB-{who}", phone=f"0107000000{n}", name="김윤서", gender="FEMALE", birth_date="2001-03-15", phone_verified=True)
    save(w, "H-1", 0, "CANCELED", events=[("CANCELED", reason, 2)])
    save(w, "H-2", 2, "CONFIRMED", parent="H-1", events=[("CONFIRMED", None, 4)])
    start, edge, end = (w.at(clock) for clock in ("10:00:00", "10:02:00", "10:05:00"))
    for (since, until), expected in (((start, edge), earlier), ((edge, end), later)):
        found = run(w, lambda conn, a=since, b=until: summarize_period(conn, a, b))
        assert (found["origins"], found["success_wait_seconds"]) == expected


@needs_db
def test_people_are_the_riders_of_the_first_call(w):
    w.add("members", member_id="MB-P1", phone="01070000001", name="김윤서", gender="FEMALE", birth_date="2001-03-15", phone_verified=True)
    save(w, "H-1", 0, "REQUESTED", people=("P1",))
    w.add("call_conditions", call_id="H-1", ready_at=w.at("10:00:00"), headcount=3, taxi_type="MEDIUM", wait_limit=30)
    found = run(w, lambda conn: summarize_period(conn, w.at("10:00:00"), w.at("10:01:00")))
    assert (found["origins"], found["people"]) == (1, 3)
