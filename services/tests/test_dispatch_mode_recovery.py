"""중단된 방식 전환의 저장 사실을 대조해 다음 조치를 정한다. 저장·결제·등록은 하지 않는다."""
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from dispatch.mode_recovery import NOT_CHECKED, Call, decide

NOW = datetime.fromisoformat("2026-12-29T05:08:00+00:00")
LIMIT = NOW + timedelta(minutes=7)
OLD = Call("C1", "CANCELED", LIMIT, end_reason="MODE_CHANGED")
NEW = Call("C2", "REQUESTED", LIMIT, parent_call_id="C1")


PAIR = ("C1", "C2")


def said(old=OLD, successors=(NEW,), recorded=..., payment="MATCHED", now=NOW):
    if recorded is ...:  # 커밋된 전환에는 기록이 함께 있고, 후속이 없으면 기록도 없다
        recorded = PAIR if successors else None
    done = decide(old, list(successors), recorded=recorded, payment=payment, now=now)
    return done.action, done.reason, done.call_id


def test_committed_switch_that_never_got_a_job_is_resumed():
    assert said() == ("RESUME_REGISTRATION", None, "C2")


@pytest.mark.parametrize("payment", ["MATCHED", "NOT_REQUIRED", "UNCLEAR"])
def test_before_commit_the_original_stays(payment):
    assert said(replace(OLD, status="REQUESTED", end_reason=None), successors=(), payment=payment) == ("KEEP_ORIGINAL", None, "C1")


@pytest.mark.parametrize("new", [replace(NEW, dispatch_job_id="J-1", dispatch_generation=1), replace(NEW, dispatch_generation=2),
                                 replace(NEW, status="CONFIRMED"), replace(NEW, status="CANCELED")])
def test_successor_that_already_moved_on_is_only_replayed(new):
    assert said(successors=(new,)) == ("REPLAY", None, "C2")


@pytest.mark.parametrize("payment", ["UNCLEAR", None, "approved"])
def test_unclear_payment_is_not_resumed(payment):
    assert said(payment=payment) == ("HOLD", "PAYMENT_UNCLEAR", "C2")


def test_registered_successor_is_replayed_even_if_payment_is_unclear():
    assert said(successors=(replace(NEW, dispatch_job_id="J-1"),), payment="UNCLEAR") == ("REPLAY", None, "C2")


@pytest.mark.parametrize("now, action", [(LIMIT - timedelta(microseconds=1), "RESUME_REGISTRATION"), (LIMIT, "LEAVE_TO_EXPIRY")])
def test_the_first_deadline_still_ends_the_successor(now, action):
    assert said(now=now)[0] == action


@pytest.mark.parametrize("old, successors, reason", [
    (replace(OLD, status="REQUESTED", end_reason=None), (NEW,), "BOTH_ALIVE"),
    (OLD, (), "SUCCESSOR_MISSING"),
    (OLD, (NEW, replace(NEW, call_id="C3")), "MANY_SUCCESSORS"),
    (OLD, (replace(NEW, parent_call_id="C9"),), "PARENT_MISMATCH"),
    (OLD, (replace(NEW, wait_limit_at=LIMIT + timedelta(seconds=1)),), "LIMIT_CHANGED"),
    (replace(OLD, end_reason="USER_CANCELED"), (NEW,), "NOT_A_SWITCH"),
    (replace(OLD, status="UNMATCHED", end_reason=None), (NEW,), "NOT_A_SWITCH"),
])
def test_contradictions_are_held(old, successors, reason):
    assert said(old, successors)[:2] == ("HOLD", reason)


@pytest.mark.parametrize("old", [replace(OLD, end_reason="USER_CANCELED"), replace(OLD, status="UNMATCHED", end_reason=None)])
def test_call_that_ended_without_a_switch_is_left_alone(old):
    assert said(old, successors=()) == ("KEEP_ORIGINAL", None, "C1")


@pytest.mark.parametrize("old, successors, recorded", [
    (replace(OLD, status="REQUESTED", end_reason=None), (), ("C1", "C2")),
    (OLD, (NEW,), ("C1", "C3")),
    (OLD, (NEW,), ("C0", "C2")),
])
def test_replay_record_must_match_what_was_saved(old, successors, recorded):
    assert said(old, successors, recorded=recorded)[:2] == ("HOLD", "RECORD_MISMATCH")


@pytest.mark.parametrize("new", [NEW, replace(NEW, dispatch_job_id="J-1"), replace(NEW, status="CONFIRMED")])
def test_committed_switch_without_its_record_is_held(new):
    assert said(successors=(new,), recorded=None)[:2] == ("HOLD", "RECORD_MISSING")


def test_record_that_was_not_looked_up_starts_nothing():
    assert said(recorded=NOT_CHECKED) == ("HOLD", "RECORD_NOT_CHECKED", "C2")
    assert said(successors=(replace(NEW, dispatch_job_id="J-1"),), recorded=NOT_CHECKED) == ("REPLAY", None, "C2")


@pytest.mark.parametrize("old, new, reason", [
    (replace(OLD, dispatch_job_id="J-0"), NEW, "ORIGINAL_STILL_LINKED"),
    (OLD, replace(NEW, call_id="C1"), "SAME_CALL"),
])
def test_impossible_link_is_held(old, new, reason):
    assert said(old, (new,), recorded=(old.call_id, new.call_id))[:2] == ("HOLD", reason)
