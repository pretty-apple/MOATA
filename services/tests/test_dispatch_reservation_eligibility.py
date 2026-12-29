"""단독 예약의 기사 탐색 가능 판정 (#341). DB 없이 돈다."""
from datetime import datetime, timedelta, timezone

import pytest

from dispatch.reservation_eligibility import Window, judge

KST = timezone(timedelta(hours=9))
SECOND = timedelta(microseconds=1)
OPENS = datetime(2026, 12, 29, 21, 30, tzinfo=KST)
CLOSES = datetime(2026, 12, 29, 22, 0, tzinfo=KST)
BOOKED = {"call_id": "C-1", "version": 2, "dispatch_generation": 3, "status": "REQUESTED", "mode": "SOLO", "taxi_type": "MEDIUM",
          "scheduled_at": CLOSES, "dispatch_job_id": None, "active_proposal_id": None, "has_hold": False, "has_assignment": False}
GIVEN = {"call_id": "C-1", "version": 2, "dispatch_generation": 3, "opens_at": OPENS, "closes_at": CLOSES}


def ask(booked=None, given=None, now=OPENS):
    return judge(BOOKED | (booked or {}), GIVEN | (given or {}), now)


def excluded(found, reason):
    assert (found.state, found.reason, found.window) == ("EXCLUDED", reason, None)


@pytest.mark.parametrize("now, state", [
    (OPENS - SECOND, "WAITING"), (OPENS, "OPEN"), (OPENS + SECOND, "OPEN"),
    (CLOSES - SECOND, "OPEN"), (CLOSES, "CLOSED"), (CLOSES + SECOND, "CLOSED"),
], ids=["시작 직전", "시작 정각", "시작 직후", "마감 직전", "마감 정각", "마감 직후"])
def test_search_is_allowed_from_the_opening_until_before_the_close(now, state):
    found = ask(now=now)
    assert (found.state, found.reason, found.window) == (state, None, Window("C-1", 2, OPENS, CLOSES))
    assert found.basis == {"dispatch_generation": 3, "scheduled_at": CLOSES}


def test_the_window_has_the_fields_the_registration_uses():
    assert Window._fields == ("call_id", "version", "opens_at", "closes_at")


def test_deluxe_is_searched_too():
    assert ask({"taxi_type": "DELUXE"}).state == "OPEN"


def test_a_window_across_midnight_keeps_its_order():
    opens, closes = datetime(2026, 12, 29, 23, 50, tzinfo=KST), datetime(2026, 12, 30, 0, 20, tzinfo=KST)
    booked, given = {"scheduled_at": closes}, {"opens_at": opens, "closes_at": closes}
    assert ask(booked, given, datetime(2026, 12, 29, 15, 0, tzinfo=timezone.utc)).state == "OPEN"
    assert ask(booked, given, datetime(2026, 12, 29, 15, 20, tzinfo=timezone.utc)).state == "CLOSED"


@pytest.mark.parametrize("over, reason", [
    ({"mode": "EXTERNAL_POOL"}, "NOT_SOLO"),
    ({"mode": "PARTY_ONLY"}, "NOT_SOLO"),
    ({"scheduled_at": None}, "NOT_RESERVATION"),
    ({"status": "CANCELED"}, "NOT_REQUESTED"),
    ({"status": "CONFIRMED"}, "NOT_REQUESTED"),
    ({"status": "UNMATCHED"}, "NOT_REQUESTED"),
    ({"taxi_type": "LARGE"}, "UNSUPPORTED_VEHICLE"),
    ({"dispatch_job_id": "job_1"}, "ALREADY_OWNED"),
    ({"active_proposal_id": "prop_1"}, "ALREADY_OWNED"),
    ({"has_hold": True}, "ALREADY_OWNED"),
    ({"has_assignment": True}, "ALREADY_OWNED"),
])
def test_calls_that_are_not_a_waiting_solo_reservation_are_left_out(over, reason):
    excluded(ask(over), reason)


@pytest.mark.parametrize("over", [{"version": 1}, {"dispatch_generation": 2}, {"call_id": "C-2"}],
                         ids=["이전 버전", "이전 세대", "다른 호출"])
def test_a_window_made_before_the_reservation_changed_is_refused(over):
    excluded(ask(given=over), "STALE_BASIS")


def test_without_a_decided_policy_nothing_is_searched():
    excluded(judge(BOOKED, None, OPENS), "POLICY_UNDECIDED")


@pytest.mark.parametrize("over", [
    {"closes_at": OPENS}, {"closes_at": OPENS - SECOND}, {"opens_at": None}, {"closes_at": None},
    {"opens_at": OPENS.replace(tzinfo=None)}, {"closes_at": "22:00"},
], ids=["빈 구간", "역전", "시작 없음", "마감 없음", "시간대 없음", "문자열"])
def test_an_unusable_window_is_refused(over):
    excluded(ask(given=over), "INVALID_WINDOW")


@pytest.mark.parametrize("over", [
    {"call_id": ""}, {"call_id": None}, {"version": 0}, {"version": 2.0}, {"version": True}, {"dispatch_generation": -1},
    {"has_hold": "false"}, {"has_assignment": None}, {"scheduled_at": CLOSES.replace(tzinfo=None)},
])
def test_malformed_stored_values_are_not_guessed(over):
    excluded(ask(over), "BASIS_INSUFFICIENT")


@pytest.mark.parametrize("booked, given, now", [
    ({}, GIVEN, OPENS), (None, GIVEN, OPENS), (BOOKED, {}, OPENS), (BOOKED, GIVEN, OPENS.replace(tzinfo=None)), (BOOKED, GIVEN, None),
], ids=["빈 예약", "예약 없음", "빈 정책", "시간대 없는 지금", "지금 없음"])
def test_missing_input_is_refused_without_an_error(booked, given, now):
    excluded(judge(booked, given, now), "BASIS_INSUFFICIENT")


@pytest.mark.parametrize("over", [{"version": 2.0}, {"dispatch_generation": 3.0}, {"dispatch_generation": True}])
def test_window_versions_are_whole_numbers(over):
    booked = {"dispatch_generation": 1} if over.get("dispatch_generation") is True else None
    excluded(ask(booked, over), "STALE_BASIS")


@pytest.mark.parametrize("seconds, state", [(20, "OPEN"), (30, "OPEN"), (39, "OPEN"), (40, "CLOSED")])
def test_the_last_seconds_after_the_saved_wait_limit_follow_the_given_window(seconds, state):
    """13:00:20 접수·13:10:40 예약은 저장 마감이 13:10:20이다. 마감을 예약 정각으로 준 정책이면 남은 20초도 탐색 가능으로 본다.
    작업 등록(#343)은 저장 마감을 따로 검사하므로 이 구간을 지금은 거절할 수 있다."""
    booked_for = datetime(2026, 12, 29, 13, 10, 40, tzinfo=KST)
    given = {"opens_at": booked_for - timedelta(minutes=5), "closes_at": booked_for}  # 5분은 시험 값이며 정책이 아니다
    assert ask({"scheduled_at": booked_for}, given, booked_for.replace(second=seconds)).state == state
