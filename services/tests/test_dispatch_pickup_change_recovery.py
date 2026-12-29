"""#364 통제된 승차 지점을 바꾸지 못한 운행의 정리. DB를 쓰지 않는다."""
import copy

import pytest

from dispatch.pickup_change_recovery import judge

KEY = {"trip_id": "T-1", "final_proposal_id": "PR-1", "control_id": "CT-1"}


def proposal(**changes):
    return {"change_id": "PC-1", "version": 2, "trip_id": "T-1", "prior_proposal_id": "PR-1", "driver_id": "D-1",
            "control_id": "CT-1", "close_reason": "NO_DRIVER"} | changes


def current(**changes):
    return {"latest_version": 2, "committed_version": None, "recovered_version": None,
            "control": {"control_id": "CT-1", "is_active": True},
            "trip": {"trip_id": "T-1", "status": "ASSIGNED", "driver_id": "D-1", "final_proposal_id": "PR-1"},
            "affected_calls": ["C-1", "C-2"],
            "passengers": {"C-1": {"P-1": "CHECKED_IN", "P-2": "WAITING"}, "C-2": {"P-3": "WAITING"}},
            "has_boarding": False, "boarded_calls": [], "change_holds": ["H-2"], "recovered_calls": []} | changes


def boarded(**changes):
    """2인이 타고 별도 1인이 기다린다."""
    return current(passengers={"C-1": {"P-1": "BOARDED", "P-2": "BOARDED"}, "C-2": {"P-3": "WAITING"}}, has_boarding=True, boarded_calls=["C-1"], **changes)


@pytest.mark.parametrize("reason, action, driver", [
    ("NO_DRIVER", "FIND_OTHER_CAR", "D-1"), ("REP_REJECTED", "OFFER_REASSIGN_OR_CANCEL", None),
    ("REP_TIMEOUT", "OFFER_REASSIGN_OR_CANCEL", None), ("RECHECK_FAILED", "OFFER_REASSIGN_OR_CANCEL", None),
])
def test_each_stored_ending_is_settled_on_its_own(reason, action, driver):
    got = judge(proposal(close_reason=reason), current())
    assert (got.action, got.reason) == (action, reason)
    assert got.plan == {"key": KEY, "change_id": "PC-1", "version": 2, "release_holds": ["H-2"], "calls": ["C-1", "C-2"],
                        "excluded_driver": driver, "stop_old_guidance": True}


def test_an_open_change_is_left_alone():
    got = judge(proposal(close_reason=None), current())
    assert (got.action, got.plan) == ("WAIT", None)


def test_without_a_change_only_the_waiting_party_is_offered_another_car():
    got = judge(None, boarded())
    assert (got.action, got.reason) == ("OFFER_REASSIGN_OR_CANCEL", "BOARDED")
    assert got.plan == {"key": KEY, "release_holds": [], "calls": ["C-2"], "excluded_driver": "D-1", "stop_old_guidance": True}


@pytest.mark.parametrize("reason", [None, "RECHECK_FAILED"], ids=["응답 대기 중 탑승", "재검사 실패"])
def test_boarding_returns_only_the_temporary_bay_and_keeps_those_on_board(reason):
    got = judge(proposal(close_reason=reason), boarded())
    assert (got.action, got.plan["release_holds"], got.plan["calls"]) == ("OFFER_REASSIGN_OR_CANCEL", ["H-2"], ["C-2"])


def test_a_partly_boarded_party_is_never_split():
    one = current(passengers={"C-1": {"P-1": "BOARDED", "P-2": "WAITING"}, "C-2": {"P-3": "BOARDED"}}, has_boarding=True, boarded_calls=["C-1", "C-2"])
    got = judge(None, one)
    assert (got.action, got.plan["calls"], got.plan["excluded_driver"], got.plan["stop_old_guidance"]) == ("STOP_GUIDANCE", [], None, True)
    assert judge(proposal(), one).action == "RELEASE_ONLY"


@pytest.mark.parametrize("c", [
    current(), boarded(control={"control_id": "CT-1", "is_active": False}),
    boarded(trip={"trip_id": "T-1", "status": "CANCELED", "driver_id": "D-1", "final_proposal_id": "PR-1"}),
], ids=["탑승 없는 단순 무제안", "통제 해제", "운행 종료"])
def test_the_missing_change_alone_recovers_nothing(c):
    got = judge(None, c)
    assert (got.action, got.plan) == ("NONE", None)


@pytest.mark.parametrize("p", [None, proposal()], ids=["무제안", "제안"])
def test_both_entries_settle_a_call_once_per_trip_confirmation_and_control(p):
    again = judge(p, boarded(recovered_calls=["C-2"]))
    assert (again.action, again.plan["calls"] if again.plan else []) == (("REPLAY", []) if p is None else ("RELEASE_ONLY", []))


@pytest.mark.parametrize("changes, action", [({"committed_version": 2}, "NONE"), ({"recovered_version": 2}, "REPLAY")],
                         ids=["확정이 먼저", "이미 정리"])
def test_a_settled_change_is_not_recovered_again(changes, action):
    got = judge(proposal(), current(**changes))
    assert (got.action, got.plan) == (action, None)


@pytest.mark.parametrize("p, c, reason", [
    (proposal(), current(latest_version=3), "SUPERSEDED"),
    (proposal(), current(trip={"trip_id": "T-1", "status": "CANCELED", "driver_id": "D-1", "final_proposal_id": "PR-1"}), "TRIP_ENDED"),
    (proposal(), current(trip={"trip_id": "T-1", "status": "ASSIGNED", "driver_id": "D-1", "final_proposal_id": "PR-9"}), "CONFIRMATION_CHANGED"),
    (proposal(), current(trip={"trip_id": "T-1", "status": "ASSIGNED", "driver_id": "D-2", "final_proposal_id": "PR-1"}), "DRIVER_CHANGED"),
    (proposal(), current(control={"control_id": "CT-1", "is_active": False}), "CONTROL_LIFTED"),
    (proposal(close_reason="CALL_CANCELED"), current(), "CALL_CANCELED"),
], ids=["새 변경안", "운행 종료", "원확정 교체", "기사 교체", "통제 해제", "호출 취소"])
def test_only_this_changes_holds_are_released_when_the_ride_moved_on(p, c, reason):
    got = judge(p, c)
    assert (got.action, got.reason, got.plan["release_holds"], got.plan["calls"]) == ("RELEASE_ONLY", reason, ["H-2"], [])


def test_a_no_show_party_is_not_asked_again():
    got = judge(proposal(), current(affected_calls=["C-2"], passengers={"C-2": {"P-3": "NO_SHOW"}}))
    assert (got.action, got.reason, got.plan["calls"]) == ("RELEASE_ONLY", "PASSENGER_STATE", [])


@pytest.mark.parametrize("p, c", [
    (None, boarded(control={"control_id": "CT-1", "is_active": None})), (None, boarded(control=None)),
    (None, boarded(control={"control_id": "", "is_active": True})), (None, boarded(affected_calls=[])),
    (None, boarded(affected_calls=["C-9"])), (None, current(has_boarding=None)), (None, boarded(recovered_calls=None)),
    (None, current(passengers={"C-1": {"P-1": "?"}, "C-2": {"P-3": "WAITING"}})), (proposal(control_id="CT-9"), current()),
    (proposal(close_reason="DECLINED"), current()), (proposal(change_id=""), current()), (proposal(), current(change_holds=None)),
    ({}, current()), (proposal(), {}),
], ids=["통제 불명", "통제 없음", "통제 ID 없음", "영향 일행 없음", "없는 일행", "이력 불명", "정리 기록 없음", "상태 불명",
        "다른 통제", "모르는 종료 사유", "변경 ID 없음", "점유 근거 없음", "빈 변경안", "빈 현재값"])
def test_missing_or_unknown_evidence_recovers_nothing(p, c):
    got = judge(p, c)
    assert (got.action, got.reason, got.plan) == ("BLOCKED", "BASIS_INSUFFICIENT", None)


def test_the_inputs_are_not_modified():
    p, c = proposal(), boarded()
    before = copy.deepcopy((p, c))
    judge(p, c)
    assert (p, c) == before


@pytest.mark.parametrize("p, action", [(None, "STOP_GUIDANCE"), (proposal(close_reason="RECHECK_FAILED"), "RELEASE_ONLY")],
                         ids=["무제안", "재검사 실패"])
def test_boarding_that_belongs_to_no_known_call_offers_nobody(p, action):
    got = judge(p, current(has_boarding=True))
    assert (got.action, got.reason, got.plan["calls"], got.plan["excluded_driver"]) == (action, "BOARDING_UNATTRIBUTED", [], None)
    assert (got.plan["stop_old_guidance"], got.plan["release_holds"]) == (True, [] if p is None else ["H-2"])


@pytest.mark.parametrize("p", [None, proposal(close_reason="RECHECK_FAILED")], ids=["무제안", "재검사 실패"])
def test_a_party_that_boarded_before_is_left_out_even_if_it_looks_waiting_now(p):
    got = judge(p, current(has_boarding=True, boarded_calls=["C-1"]))
    assert (got.action, got.plan["calls"]) == ("OFFER_REASSIGN_OR_CANCEL", ["C-2"])


@pytest.mark.parametrize("calls", [None, ["C-9"]], ids=["없음", "없는 호출"])
def test_a_broken_boarding_history_recovers_nothing(calls):
    got = judge(None, current(has_boarding=True, boarded_calls=calls))
    assert (got.action, got.plan) == ("BLOCKED", None)
