from datetime import datetime

import pytest

from dispatch.research_eligibility import judge


def t(clock: str) -> datetime:
    return datetime.fromisoformat(f"2026-12-29T{clock}+00:00")


NOW = t("14:05:00")
A, B = "call_a", "call_b"


def closed(reason="REP_REJECTED", **over):
    return {"proposal_id": "prp_1", "version": 2, "status": "CLOSED", "close_reason": reason, "call_ids": [B, A],
            "canceled_call_id": None, "released": {A: 4, B: 7}} | over


def call(generation, deadline="14:15:00", **over):
    return {"status": "REQUESTED", "dispatch_generation": generation, "wait_limit_at": t(deadline), "active_proposal_id": None,
            "dispatch_job_id": None, "has_member_hold": False, "has_bay_hold": False, "has_assignment": False} | over


def calls(a=None, b=None):
    return {A: call(4, **(a or {})), B: call(7, "14:20:00", **(b or {}))}


GROUPS = {"open": [B, A, "call_x"], "kept": []}
EXCLUDED = [(A, B), (A, "call_x"), ("call_y", "call_z")]


def ask(proposal=None, state=None, excluded=EXCLUDED, groups=GROUPS, now=NOW):
    return judge(proposal or closed(), state or calls(), excluded, groups, now)


def ids(result):
    return [target.call_id for target in result.targets]


@pytest.mark.parametrize("reason", ["REP_REJECTED", "REP_TIMEOUT"])
def test_a_refusal_or_silence_looks_again_for_both_in_id_order(reason):
    result = ask(closed(reason))
    assert result.blocked is None and result.skipped == {}
    assert [tuple(target) for target in result.targets] == [
        (A, 4, t("14:15:00"), (B, "call_x")),
        (B, 7, t("14:20:00"), (A,)),
    ]


def test_a_cancelled_call_looks_again_only_for_the_partner():
    result = ask(closed("CALL_CANCELED", canceled_call_id=A), calls(a={"status": "CANCELED"}), excluded=[])
    assert [tuple(target) for target in result.targets] == [(B, 7, t("14:20:00"), ())]
    assert result.skipped == {}


@pytest.mark.parametrize("reason", ["NO_DRIVER", "DEADLINE_PASSED", "RECHECK_FAILED", "DRIVER_CANCELED", None])
def test_other_endings_are_not_registered_on_this_path(reason):
    assert ask(closed(reason)) == ("NOT_RESEARCH_REASON", [], {})


@pytest.mark.parametrize("over, reason", [
    ({"a": {"dispatch_generation": 3}}, "STALE_GENERATION"),
    ({"a": {"dispatch_generation": 5}}, "STALE_GENERATION"),
    ({"a": {"status": "PROVISIONAL"}}, "NOT_WAITING"),
    ({"a": {"status": "UNMATCHED"}}, "NOT_WAITING"),
    ({"a": {"active_proposal_id": "prp_2"}}, "OWNED"),
    ({"a": {"dispatch_job_id": "J-2"}}, "OWNED"),
    ({"a": {"has_member_hold": True}}, "HELD"),
    ({"a": {"has_bay_hold": True}}, "HELD"),
    ({"a": {"has_assignment": True}}, "HELD"),
    ({"a": {"wait_limit_at": NOW}}, "WAIT_EXPIRED"),
], ids=["과거 세대", "다음 세대", "확보 중", "미배정", "새 제안", "새 작업", "참여자 점유", "칸 점유", "배정", "마감 정각"])
def test_only_the_call_that_moved_on_is_left_out(over, reason):
    result = ask(state=calls(**over))
    assert (result.blocked, result.skipped, ids(result)) == (None, {A: reason}, [B])


def test_the_deadline_is_still_open_one_instant_before():
    assert ids(ask(state=calls(a={"wait_limit_at": t("14:05:00.000001")}))) == [A, B]


def test_a_kept_pair_goes_to_its_own_path_and_a_call_not_open_waits():
    assert ask(groups={"open": [], "kept": [[A, B]]}).skipped == {A: "KEPT", B: "KEPT"}
    result = ask(groups={"open": [B], "kept": []})
    assert (result.skipped, ids(result)) == ({A: "NOT_OPEN"}, [B])


def test_the_same_input_gives_the_same_list_and_nothing_after_registration():
    assert ask() == ask()
    registered = {"dispatch_job_id": "J-9", "dispatch_generation": 5}
    result = ask(state=calls(a=registered, b=registered | {"dispatch_generation": 8}))
    assert result.targets == []


@pytest.mark.parametrize("proposal, state, excluded, reason", [
    (closed(status="REP_PENDING"), calls(), EXCLUDED, "CLOSE_NOT_SAVED"),
    (closed(), calls(a={"active_proposal_id": "prp_1"}), EXCLUDED, "CLOSE_NOT_SAVED"),
    (closed(), calls(), [(A, "call_x")], "EXCLUSION_MISSING"),
    (closed("REP_TIMEOUT"), calls(), [], "EXCLUSION_MISSING"),
    (closed("CALL_CANCELED"), calls(a={"status": "CANCELED"}), [], "CANCELLER_UNKNOWN"),
    (closed("CALL_CANCELED", canceled_call_id="call_x"), calls(a={"status": "CANCELED"}), [], "CANCELLER_UNKNOWN"),
    (closed("CALL_CANCELED", canceled_call_id=A), calls(), [], "CANCELLER_UNKNOWN"),
    (closed("CALL_CANCELED", canceled_call_id=A), calls(a={"status": "CANCELED"}, b={"status": "CANCELED"}), [], "CANCELLER_UNKNOWN"),
    (closed(canceled_call_id=A), calls(), EXCLUDED, "CANCELLER_UNKNOWN"),
    (closed(call_ids=[A]), calls(), EXCLUDED, "BASIS_INSUFFICIENT"),
    (closed(call_ids=[A, A]), calls(), EXCLUDED, "BASIS_INSUFFICIENT"),
    (closed(released={A: 4}), calls(), EXCLUDED, "BASIS_INSUFFICIENT"),
    (closed(proposal_id=None), calls(), EXCLUDED, "BASIS_INSUFFICIENT"),
    (closed(), {A: call(4)}, EXCLUDED, "BASIS_INSUFFICIENT"),
    (closed(), calls(a={"wait_limit_at": None}), EXCLUDED, "BASIS_INSUFFICIENT"),
    (closed(), calls(a={"has_bay_hold": None}), EXCLUDED, "BASIS_INSUFFICIENT"),
], ids=["종료 전", "아직 제안에 묶임", "제외 기록 다른 조", "무응답 제외 없음", "취소 주체 없음", "남의 호출", "취소가 저장 전", "둘 다 취소",
        "거절인데 취소 주체", "한 호출", "같은 호출 둘", "해제 세대 누락", "제안 ID 없음", "호출 누락", "마감 누락", "점유 모름"])
def test_an_unfinished_or_unclear_ending_is_held_back_whole(proposal, state, excluded, reason):
    assert ask(proposal, state, excluded) == (reason, [], {})


def test_missing_groups_or_time_without_a_zone_is_not_a_basis():
    assert ask(groups={"open": [A, B]}) == ("BASIS_INSUFFICIENT", [], {})
    assert ask(now=NOW.replace(tzinfo=None)) == ("BASIS_INSUFFICIENT", [], {})


def test_judging_changes_nothing_it_was_given():
    given = (closed(), calls(), list(EXCLUDED), {"open": [B, A], "kept": []})
    before = repr(given)
    judge(*given, NOW)
    assert repr(given) == before


@pytest.mark.parametrize("over, excluded, groups", [
    ({"call_ids": [B, A, B]}, EXCLUDED, GROUPS),
    ({"close_reason": "CALL_CANCELED", "call_ids": [B, A, B], "canceled_call_id": A}, [], GROUPS),
    ({"call_ids": [A, B, B]}, [(A, B, B)], GROUPS),
    ({}, [(A, B), (A, B, B)], GROUPS),
    ({}, [(A, B), (A, A)], GROUPS),
    ({}, EXCLUDED, {"open": [A, B], "kept": [[A, B, B]]}),
], ids=["세 칸 거절", "세 칸 취소", "세 칸 제외 조", "제외에 세 칸", "제외에 같은 호출", "세 칸 유지 조"])
def test_a_group_that_is_not_exactly_two_calls_is_held_back(over, excluded, groups):
    state = calls(a={"status": "CANCELED"}) if over.get("canceled_call_id") else calls()
    assert ask(closed(**over), state, excluded, groups) == ("BASIS_INSUFFICIENT", [], {})
