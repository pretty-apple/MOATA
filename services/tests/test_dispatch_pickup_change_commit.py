"""#363 승차장 변경안을 확정해도 되는지와 확정 때 거둘 권한. DB를 쓰지 않는다."""
import copy
from datetime import datetime, timedelta, timezone

import pytest

from dispatch.pickup_change_commit import judge

NOW = datetime(2026, 12, 29, 9, 0, tzinfo=timezone.utc)
NEW = {"zone_id": "Z-1", "pickup_point_id": "PP-2", "bay_id": "B-2", "pickup_at": NOW + timedelta(minutes=5),
       "end_at": NOW + timedelta(minutes=6)}


def proposal(**changes):
    return {"change_id": "PC-1", "version": 2, "trip_id": "T-1", "trip_version": 7, "driver_id": "D-1",
            "expires_at": NOW + timedelta(minutes=1), "affected_calls": ["C-1"], "consent_calls": ["C-1"], "new": NEW,
            "driver_decision": "ACCEPTED", "rep_decisions": {"C-1": "ACCEPTED"}} | changes


def current(**changes):
    return {"latest_version": 2, "committed_version": None,
            "trip": {"trip_id": "T-1", "version": 7, "status": "ASSIGNED", "driver_id": "D-1"},
            "passengers": {"C-1": {"P-1": "CHECKED_IN", "P-2": "PIN_VERIFIED"}, "C-2": {"P-3": "CHECKED_IN"}},
            "seats": 4, "headcounts": {"C-1": 2, "C-2": 1}, "is_blocked": False, "is_bay_free": True, "is_driver_available": True,
            "is_fare_kept": {"C-1": True}, "has_boarding": False} | changes


def ask(p=None, c=None, now=NOW):
    got = judge(proposal() if p is None else p, current() if c is None else c, now)
    return got.action, got.reason


def test_a_fully_accepted_change_moves_only_the_affected_party():
    got = judge(proposal(), current(), NOW)
    assert (got.action, got.reason) == ("COMMIT", None)
    assert got.plan == {"change_id": "PC-1", "version": 2, "trip_id": "T-1", "new": NEW,
                        "revoke_participants": ["P-1", "P-2"], "kept_calls": ["C-2"]}


def test_no_consent_is_needed_when_nothing_gets_worse():
    assert ask(proposal(consent_calls=[], rep_decisions={})) == ("COMMIT", None)


def test_a_committed_change_is_replayed_without_a_second_plan():
    got = judge(proposal(), current(committed_version=2), NOW + timedelta(hours=1))
    assert (got.action, got.reason, got.plan) == ("REPLAY", None, None)


@pytest.mark.parametrize("changes, reason", [
    ({"driver_decision": None}, "AWAITING_DRIVER"), ({"rep_decisions": {}}, "AWAITING_REP"),
    ({"consent_calls": ["C-1", "C-2"], "affected_calls": ["C-1", "C-2"]}, "AWAITING_REP"),
], ids=["기사", "대표", "한 일행만"])
def test_it_waits_until_every_required_answer_is_in(changes, reason):
    assert ask(proposal(**changes)) == ("WAIT", reason)


@pytest.mark.parametrize("p, c, reason", [
    (proposal(), current(latest_version=3), "SUPERSEDED"),
    (proposal(driver_decision="REJECTED"), current(), "DRIVER_REJECTED"),
    (proposal(rep_decisions={"C-1": "DECLINED"}), current(), "REP_REJECTED"),
    (proposal(), current(trip={"trip_id": "T-1", "version": 7, "status": "CANCELED", "driver_id": "D-1"}), "TRIP_ENDED"),
    (proposal(), current(trip={"trip_id": "T-1", "version": 8, "status": "ASSIGNED", "driver_id": "D-1"}), "TRIP_CHANGED"),
    (proposal(), current(trip={"trip_id": "T-1", "version": 7, "status": "ASSIGNED", "driver_id": "D-2"}), "DRIVER_CHANGED"),
    (proposal(), current(passengers={"C-1": {"P-1": "BOARDED"}, "C-2": {"P-3": "WAITING"}}), "BOARDED"),
    (proposal(), current(seats=2), "NO_SEAT"),
    (proposal(), current(is_blocked=True), "CONTROLLED"),
    (proposal(), current(is_bay_free=False), "BAY_TAKEN"),
    (proposal(), current(is_driver_available=False), "DRIVER_UNAVAILABLE"),
    (proposal(), current(is_fare_kept={"C-1": False}), "FARE_CHANGED"),
    (proposal(new=NEW | {"pickup_at": NOW}), current(), "PICKUP_PASSED"),
], ids=["옛 버전", "기사 거절", "대표 거절", "운행 종료", "운행 변경", "기사 교체", "탑승", "좌석", "통제", "칸", "기사 불가", "요금", "시각"])
def test_any_changed_condition_stops_the_whole_change(p, c, reason):
    got = judge(p, c, NOW)
    assert (got.action, got.reason, got.plan) == ("REFUSE", reason, None)


@pytest.mark.parametrize("decision", ["ACCEPTED", None])
def test_the_deadline_instant_is_already_too_late(decision):
    assert ask(proposal(driver_decision=decision), now=NOW + timedelta(minutes=1)) == ("REFUSE", "EXPIRED")


@pytest.mark.parametrize("p, c", [
    (proposal(affected_calls=[]), current()), (proposal(consent_calls=["C-9"]), current()),
    (proposal(affected_calls=["C-9"], consent_calls=[]), current()), (proposal(new={"bay_id": "B-2"}), current()),
    (proposal(expires_at=NOW.replace(tzinfo=None)), current()), (proposal(), current(is_blocked="false")),
    (proposal(), current(is_bay_free=1)), (proposal(), current(is_fare_kept={})), (proposal(), current(seats=None)),
    (proposal(), current(passengers={"C-1": {}})), ({}, current()), (proposal(), {}),
], ids=["대상 없음", "대상 밖 동의", "없는 일행", "새 지점 부족", "시간대 없음", "문자 참거짓", "숫자 참거짓", "요금 근거 없음",
        "좌석 없음", "승객 없음", "빈 변경안", "빈 현재값"])
def test_missing_or_malformed_facts_never_commit(p, c):
    assert ask(p, c) == ("REFUSE", "BASIS_INSUFFICIENT")


def test_the_inputs_are_not_modified():
    p, c = proposal(), current()
    before = copy.deepcopy((p, c))
    judge(p, c, NOW)
    assert (p, c) == before


def test_seats_are_counted_by_the_booked_headcount_not_by_passenger_rows():
    one_row = current(passengers={"C-1": {"P-1": "CHECKED_IN"}}, headcounts={"C-1": 2}, seats=1)
    assert ask(c=one_row) == ("REFUSE", "NO_SEAT")
    assert ask(c=one_row | {"seats": 2}) == ("COMMIT", None)


@pytest.mark.parametrize("headcounts", [{}, {"C-1": 2}, {"C-1": 2, "C-2": None}, {"C-1": True, "C-2": 1}, {"C-1": 1, "C-2": 1}, None],
                         ids=["없음", "일행 누락", "값 없음", "불리언", "승객 행보다 적음", "모양 다름"])
def test_an_unknown_headcount_never_commits(headcounts):
    assert ask(c=current(headcounts=headcounts)) == ("REFUSE", "BASIS_INSUFFICIENT")


@pytest.mark.parametrize("status", ["WAITING", "CHECKED_IN", "PIN_VERIFIED", "RECHECK"])
def test_a_rider_who_has_not_boarded_can_be_moved(status):
    assert ask(c=current(passengers={"C-1": {"P-1": status}, "C-2": {"P-3": "WAITING"}})) == ("COMMIT", None)


@pytest.mark.parametrize("status, reason", [("NO_SHOW", "PASSENGER_STATE"), ("CANCELED", "BASIS_INSUFFICIENT"),
                                            ("UNKNOWN", "BASIS_INSUFFICIENT"), (None, "BASIS_INSUFFICIENT")])
def test_an_ended_or_unknown_rider_is_not_moved(status, reason):
    got = judge(proposal(), current(passengers={"C-1": {"P-1": status}, "C-2": {"P-3": "WAITING"}}), NOW)
    assert (got.action, got.reason, got.plan) == ("REFUSE", reason, None)


@pytest.mark.parametrize("p", [
    proposal(change_id=""), proposal(change_id=" "), proposal(change_id=None), proposal(new=NEW | {"bay_id": None}),
    proposal(new=NEW | {"pickup_point_id": " "}), proposal(new=NEW | {"zone_id": 1}),
], ids=["변경 ID 빈값", "변경 ID 공백", "변경 ID 없음", "칸 없음", "지점 공백", "구역 모양"])
def test_blank_identifiers_never_make_a_plan(p):
    assert ask(p) == ("REFUSE", "BASIS_INSUFFICIENT")


def test_a_call_missing_from_the_passenger_list_never_commits():
    got = judge(proposal(), current(passengers={"C-1": {"P-1": "CHECKED_IN"}}, headcounts={"C-1": 2, "C-2": 2}, seats=2), NOW)
    assert (got.action, got.reason, got.plan) == ("REFUSE", "BASIS_INSUFFICIENT", None)


WAITING_ANSWERS = [proposal(driver_decision=None), proposal(rep_decisions={}), proposal()]
ON_ANOTHER_PARTY = [current(passengers={"C-1": {"P-1": "WAITING"}, "C-2": {"P-3": "BOARDED"}}), current(has_boarding=True)]


@pytest.mark.parametrize("p", WAITING_ANSWERS, ids=["기사 대기", "대표 대기", "확정 직전"])
@pytest.mark.parametrize("c", ON_ANOTHER_PARTY, ids=["다른 일행 탑승", "탑승 이력"])
def test_boarding_anywhere_on_the_trip_stops_the_change_even_while_waiting(p, c):
    got = judge(p, c, NOW)
    assert (got.action, got.reason, got.plan) == ("REFUSE", "BOARDED", None)


@pytest.mark.parametrize("c", [current(has_boarding=None), current(passengers={"C-1": {"P-1": "WAITING"}, "C-2": {"P-3": "?"}})],
                         ids=["이력 불명", "다른 일행 상태 불명"])
def test_unknown_boarding_evidence_never_commits(c):
    assert ask(c=c) == ("REFUSE", "BASIS_INSUFFICIENT")
