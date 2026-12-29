"""#364 확정하지 못한 승차장 변경안을 어떻게 정리할지. DB를 쓰지 않는다."""
import copy
from datetime import datetime, timedelta, timezone

import pytest

from dispatch.pickup_change_recovery import judge

NOW = datetime(2026, 12, 29, 9, 0, tzinfo=timezone.utc)
DEADLINE = NOW + timedelta(minutes=1)


def proposal(**changes):
    return {"change_id": "PC-1", "version": 2, "trip_id": "T-1", "driver_id": "D-1", "expires_at": DEADLINE,
            "affected_calls": ["C-1"], "consent_calls": ["C-1"], "driver_decision": None, "rep_decisions": {}} | changes


def current(**changes):
    return {"latest_version": 2, "committed_version": None, "recovered_version": None,
            "trip": {"trip_id": "T-1", "status": "ASSIGNED", "driver_id": "D-1"},
            "passengers": {"C-1": {"P-1": "CHECKED_IN"}, "C-2": {"P-2": "WAITING"}},
            "change_holds": ["H-2"], "is_old_point_blocked": True} | changes


def ask(p=None, c=None, now=NOW):
    got = judge(proposal() if p is None else p, current() if c is None else c, now)
    return got.action, got.reason


def test_a_driver_refusal_keeps_the_request_and_looks_for_another_car():
    got = judge(proposal(driver_decision="DECLINED"), current(), NOW)
    assert (got.action, got.reason) == ("FIND_OTHER_CAR", "DRIVER_REJECTED")
    assert got.plan == {"change_id": "PC-1", "version": 2, "release_holds": ["H-2"], "excluded_driver": "D-1",
                        "calls": ["C-1"], "stop_old_guidance": True}


@pytest.mark.parametrize("p, now, reason", [
    (proposal(rep_decisions={"C-1": "DECLINED"}), NOW, "REP_REJECTED"),
    (proposal(), DEADLINE, "EXPIRED"),
    (proposal(driver_decision="ACCEPTED", rep_decisions={"C-1": "ACCEPTED"}), DEADLINE, "EXPIRED"),
], ids=["대표 거절", "마감 정각", "마감에 닿은 마지막 수락"])
def test_a_rep_refusal_or_the_deadline_offers_reassignment_or_free_cancel(p, now, reason):
    got = judge(p, current(is_old_point_blocked=False), now)
    assert (got.action, got.reason) == ("OFFER_REASSIGN_OR_CANCEL", reason)
    assert got.plan["excluded_driver"] is None and got.plan["release_holds"] == ["H-2"] and got.plan["stop_old_guidance"] is False


@pytest.mark.parametrize("p", [proposal(), proposal(driver_decision="ACCEPTED"),
                               proposal(driver_decision="ACCEPTED", rep_decisions={"C-1": "ACCEPTED"})],
                         ids=["답 없음", "대표 대기", "확정 대기"])
def test_an_open_change_is_left_alone_before_its_deadline(p):
    got = judge(p, current(), NOW)
    assert (got.action, got.plan) == ("WAIT", None)


@pytest.mark.parametrize("changes, action", [({"committed_version": 2}, "NONE"), ({"recovered_version": 2}, "REPLAY")],
                         ids=["확정이 먼저", "이미 정리"])
def test_a_settled_change_is_not_recovered_again(changes, action):
    got = judge(proposal(driver_decision="DECLINED"), current(**changes), DEADLINE)
    assert (got.action, got.plan) == (action, None)


@pytest.mark.parametrize("c, reason", [
    (current(latest_version=3), "SUPERSEDED"),
    (current(trip={"trip_id": "T-1", "status": "CANCELED", "driver_id": "D-1"}), "TRIP_ENDED"),
    (current(trip={"trip_id": "T-1", "status": "ASSIGNED", "driver_id": "D-2"}), "DRIVER_CHANGED"),
    (current(passengers={"C-1": {"P-1": "BOARDED"}}), "BOARDED"),
], ids=["새 변경안", "운행 종료·고장", "기사 교체", "탑승"])
def test_only_this_changes_holds_are_released_when_the_ride_moved_on(c, reason):
    got = judge(proposal(driver_decision="DECLINED"), c, NOW)
    assert (got.action, got.reason) == ("RELEASE_ONLY", reason)
    assert got.plan["release_holds"] == ["H-2"] and got.plan["excluded_driver"] is None and got.plan["calls"] == []


@pytest.mark.parametrize("p, c", [
    (proposal(affected_calls=[]), current()), (proposal(consent_calls=["C-9"]), current()),
    (proposal(expires_at=DEADLINE.replace(tzinfo=None)), current()), (proposal(), current(change_holds=None)),
    (proposal(), current(is_old_point_blocked="true")), (proposal(), current(passengers={})), ({}, current()), (proposal(), {}),
], ids=["대상 없음", "대상 밖 동의", "시간대 없음", "점유 근거 없음", "문자 참거짓", "승객 없음", "빈 변경안", "빈 현재값"])
def test_missing_or_malformed_facts_release_nothing(p, c):
    got = judge(p, c, NOW)
    assert (got.action, got.reason, got.plan) == ("BLOCKED", "BASIS_INSUFFICIENT", None)


def test_the_inputs_are_not_modified():
    p, c = proposal(driver_decision="DECLINED"), current()
    before = copy.deepcopy((p, c))
    judge(p, c, NOW)
    assert (p, c) == before


@pytest.mark.parametrize("p, now, reason", [
    (proposal(driver_decision="DECLINED", rep_decisions={"C-1": "DECLINED"}), NOW, "REP_REJECTED"),
    (proposal(driver_decision="DECLINED"), DEADLINE, "EXPIRED"),
], ids=["동시 거절", "기한 지난 기사 거절"])
def test_a_rep_refusal_or_the_deadline_wins_over_a_driver_refusal(p, now, reason):
    got = judge(p, current(), now)
    assert (got.action, got.reason, got.plan["excluded_driver"]) == ("OFFER_REASSIGN_OR_CANCEL", reason, None)


ENDINGS = [{"driver_decision": "DECLINED"}, {"rep_decisions": {"C-1": "DECLINED"}}, {}]


@pytest.mark.parametrize("answers", ENDINGS, ids=["기사 거절", "대표 거절", "만료"])
def test_an_ended_rider_is_not_asked_again(answers):
    got = judge(proposal(**answers), current(passengers={"C-1": {"P-1": "NO_SHOW"}}), DEADLINE if not answers else NOW)
    assert (got.action, got.reason, got.plan["calls"], got.plan["release_holds"]) == ("RELEASE_ONLY", "PASSENGER_STATE", [], ["H-2"])


@pytest.mark.parametrize("status", ["CANCELED", "UNKNOWN", None])
def test_an_unknown_rider_state_releases_nothing(status):
    got = judge(proposal(driver_decision="DECLINED"), current(passengers={"C-1": {"P-1": status}}), NOW)
    assert (got.action, got.reason, got.plan) == ("BLOCKED", "BASIS_INSUFFICIENT", None)


def test_a_request_body_refusal_is_read_as_a_refusal():
    assert ask(proposal(driver_decision="REJECTED")) == ("FIND_OTHER_CAR", "DRIVER_REJECTED")


@pytest.mark.parametrize("answers", [{"driver_decision": "MAYBE"}, {"driver_decision": ""}, {"rep_decisions": {"C-1": "MAYBE"}},
                                     {"rep_decisions": {"C-1": False}}], ids=["기사 모르는 값", "기사 빈값", "대표 모르는 값", "대표 거짓"])
def test_only_an_explicit_refusal_releases_the_holds(answers):
    got = judge(proposal(**answers), current(), NOW)
    assert (got.action, got.reason, got.plan) == ("BLOCKED", "BASIS_INSUFFICIENT", None)
