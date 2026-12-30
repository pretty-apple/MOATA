from datetime import datetime, timedelta

import pytest

from dispatch.conversion_rules import judge, original_deadline


def t(clock: str) -> datetime:
    return datetime.fromisoformat(f"2026-12-29T{clock}+00:00")


REP, MATE = "mem_rep", "mem_mate"


def call(call_id="call_1", parent=None, mode="EXTERNAL_POOL", people=(REP,), requested="14:00:00", deadline="14:15:00", status="REQUESTED", **over):
    joined = [{"participant_id": f"ptc_{call_id}_{i}", "member_id": m, "status": "ACTIVE", "phone_verified": True} for i, m in enumerate(people)]
    limits = {"headcount": len(people), "wait_limit": 15, "taxi_type": "MEDIUM", "ready_at": t("14:00:00"), "zone_id": None,
              "gender_rule": "SAME_GENDER", "max_size": 3, "walk_limit": 8, "detour_limit": 10}
    return {"call_id": call_id, "parent_call_id": parent, "status": status, "mode": mode, "scheduled_at": None, "active_proposal_id": None,
            "requested_at": t(requested), "wait_limit_at": t(deadline), "version": 3, "state_version": 4, "route_version": 2,
            "dispatch_generation": 5, "payment_type": "CARD", "via": None, "route_plan_id": None,
            "people": joined, "rep_id": joined[0]["participant_id"], "limits": limits} | over


def ended(call_id: str, at: str, reason="MODE_CHANGED", after="CANCELED", before="REQUESTED"):
    return {"call_id": call_id, "before_status": before, "after_status": after, "reason": reason, "occurred_at": t(at)}


def facts(current=None, history=(), **over):
    current = current or call()
    return {"call": current, "history": list(history), "has_follow_up": False, "has_driver_request": False, "has_hold": False,
            "has_trip": False, "route": None} | over


def route_for(current, **over):
    return {"route_plan_id": "rtp_1", "status": "CONFIRMED", "route_version": current["route_version"], "taxi_type": "MEDIUM",
            "confirmed_ids": [p["participant_id"] for p in current["people"]]} | over


def pair(**over):
    current = call(people=(REP, MATE))
    return facts(current, route=route_for(current, **over))


def ask(given, target="SOLO", member=REP, now="14:08:30"):
    return judge(given, member, target, t(now))


def refused(verdict, reason):
    assert (verdict.allowed, verdict.reason, verdict.basis) == (False, reason, None)


def test_one_rider_leaves_the_pool_with_the_basis_of_the_first_deadline():
    verdict = ask(facts())
    assert (verdict.allowed, verdict.reason) == (True, None)
    assert verdict.basis == {
        "call_id": "call_1", "status": "REQUESTED", "version": 3, "state_version": 4, "route_version": 2, "dispatch_generation": 5,
        "rep_id": "ptc_call_1_0", "participant_ids": ["ptc_call_1_0"], "headcount": 1, "from_mode": "EXTERNAL_POOL", "target_mode": "SOLO",
        "conditions": {"taxi_type": "MEDIUM", "payment_type": "CARD", "route_plan_id": None, "zone_id": None, "ready_at": t("14:00:00"),
                       "walk_limit": 8, "detour_limit": 10, "gender_rule": "SAME_GENDER", "max_size": 3, "wait_limit": 15},
        "wait_limit_at": t("14:15:00"),
    }


def test_a_party_with_a_route_everyone_confirmed_may_ride_alone_together():
    given = pair()
    verdict = ask(given, "PARTY_ONLY")
    assert (verdict.allowed, verdict.basis["headcount"], verdict.basis["conditions"]["route_plan_id"]) == (True, 2, "rtp_1")


def test_judging_changes_nothing_it_was_given():
    given = facts(call(dispatch_job_id="J-1"))
    before = repr(given)
    assert ask(given).allowed  # 점유 없는 탐색 작업은 막지 않고 풀지도 않는다
    assert repr(given) == before


@pytest.mark.parametrize("given, target", [
    (facts(), "EXTERNAL_POOL"),
    (facts(), "PARTY_ONLY"),
    (facts(call(mode="SOLO")), "SOLO"),
    (facts(call(mode="SOLO")), "PARTY_ONLY"),
    (facts(call(mode="PARTY_ONLY")), "SOLO"),
    (facts(call(mode="SOLO")), "EXTERNAL_POOL"),
    (pair(), "SOLO"),
    (pair(status="DRAFT"), "PARTY_ONLY"),
    (pair(route_version=1), "PARTY_ONLY"),
    (pair(taxi_type="LARGE"), "PARTY_ONLY"),
    (pair(confirmed_ids=["ptc_call_1_0"]), "PARTY_ONLY"),
    (facts(call(people=(REP, MATE))), "PARTY_ONLY"),
    (facts(call(payment_type="ON_SITE")), "SOLO"),
    (facts(call(via="POINT")), "SOLO"),
    (facts(), "BIKE"),
], ids=["같은 동승", "혼자인데 일행 전용", "같은 단독", "단독에서 일행", "일행에서 단독", "단독에서 동승", "둘인데 단독", "확정 전 경로", "지난 경로",
        "다른 차종 경로", "한 명 미확인", "경로 없음", "현장 결제", "경유", "모르는 방식"])
def test_only_the_two_agreed_conversions_are_open(given, target):
    refused(ask(given, target), "TARGET_INELIGIBLE")


def test_a_companion_without_a_verified_phone_or_a_suspended_one_blocks_the_party():
    for key, value in (("phone_verified", False), ("status", "SUSPENDED")):
        given = pair()
        given["call"]["people"][1][key] = value
        refused(ask(given, "PARTY_ONLY"), "TARGET_INELIGIBLE")


@pytest.mark.parametrize("member", [MATE, "mem_other", None])
def test_anyone_but_the_representative_learns_nothing(member):
    given = facts(call(people=(REP, MATE), status="CONFIRMED"), has_trip=True)
    refused(ask(given, member=member), "NOT_REPRESENTATIVE")


@pytest.mark.parametrize("given", [
    facts(call(status="PROVISIONAL")), facts(call(status="CONFIRMED")), facts(call(status="CANCELED")), facts(call(status="UNMATCHED")),
    facts(call(scheduled_at=t("15:00:00"))), facts(has_follow_up=True),
], ids=["제안 중", "확정", "취소", "미배정", "예약", "후속 있음"])
def test_a_call_that_is_no_longer_waiting_is_left_alone(given):
    refused(ask(given), "STATE_CHANGED")


def test_a_headcount_that_differs_from_the_joined_riders_is_a_changed_call():
    given = facts()
    given["call"]["limits"]["headcount"] = 2
    refused(ask(given), "STATE_CHANGED")


@pytest.mark.parametrize("given", [
    facts(call(active_proposal_id="prp_1")), facts(has_driver_request=True), facts(has_hold=True), facts(has_trip=True),
], ids=["활성 제안", "기사 요청", "점유", "운행"])
def test_anything_already_held_blocks_the_conversion(given):
    refused(ask(given), "OCCUPIED")


def test_the_deadline_is_open_one_instant_before_and_closed_on_it():
    assert ask(facts(), now="14:14:59.999999").allowed
    refused(ask(facts(), now="14:15:00"), "WAIT_EXPIRED")
    refused(ask(facts(), now="14:15:01"), "WAIT_EXPIRED")


def converted_twice():
    first = call("call_1", status="CANCELED") | {"ended": ended("call_1", "14:08:30")}
    second = call("call_2", "call_1", requested="14:08:30", status="CANCELED") | {"ended": ended("call_2", "14:11:17")}
    third = call("call_3", "call_2", requested="14:11:17")
    return facts(third, [second, first])


def test_converting_twice_keeps_the_first_deadline():
    given = converted_twice()
    assert original_deadline(given["call"], given["history"]) == t("14:15:00")
    assert ask(given, now="14:14:59").basis["wait_limit_at"] == t("14:15:00")
    refused(ask(given, now="14:15:00"), "WAIT_EXPIRED")


def test_a_new_member_id_order_and_new_participant_ids_are_the_same_riders():
    first = call("call_1", people=(REP, MATE), status="CANCELED") | {"ended": ended("call_1", "14:08:30")}
    second = call("call_2", "call_1", people=(REP, MATE), requested="14:08:30")
    second["people"].reverse()
    assert original_deadline(second, [first]) == t("14:15:00")


@pytest.mark.parametrize("reason, after", [("CHANGE_OF_PLANS", "CANCELED"), (None, "UNMATCHED")])
def test_booking_again_starts_its_own_deadline(reason, after):
    old = call("call_1", status=after) | {"ended": ended("call_1", "14:08:30", reason, after)}
    again = call("call_2", "call_1", requested="14:20:00", deadline="14:35:00")
    assert original_deadline(again, [old]) == t("14:35:00")
    inherited = call("call_2", "call_1", requested="14:08:30")  # 14:15는 이 호출의 접수 + 15분이 아니다
    assert original_deadline(inherited, [old]) is None


def broken(change):
    given = converted_twice()
    change(given["call"], given["history"])
    return given


@pytest.mark.parametrize("change", [
    lambda c, h: c.update(wait_limit_at=t("14:15:01")),
    lambda c, h: h[0].update(wait_limit_at=t("14:15:01")),
    lambda c, h: h[1].update(wait_limit_at=t("14:16:00")),
    lambda c, h: c.update(requested_at=t("14:11:18")),
    lambda c, h: h.pop(),
    lambda c, h: h.clear(),
    lambda c, h: h.reverse(),
    lambda c, h: h[1].update(parent_call_id="call_3"),
    lambda c, h: h[1].update(parent_call_id="call_3") or h.append(c | {"ended": ended("call_3", "14:12:00")}),
    lambda c, h: h[0].update(ended=None),
    lambda c, h: h[0].update(status="REQUESTED"),
    lambda c, h: h[0]["ended"].update(before_status="PROVISIONAL"),
    lambda c, h: h[0]["people"][0].update(member_id="mem_other"),
    lambda c, h: h[1]["limits"].update(headcount=2),
    lambda c, h: h[1]["limits"].update(wait_limit=16),
    lambda c, h: h[1].update(requested_at=t("14:09:00")),
    lambda c, h: h[0]["ended"].update(occurred_at=t("14:15:00")) or c.update(requested_at=t("14:15:00")),
], ids=["마감 연장", "부모 마감 다름", "최초 마감 다름", "후속 접수 시각 다름", "최초 이력 빠짐", "이력 없음", "순서 뒤바뀜", "부모 없음으로 순환",
        "순환", "종료 기록 없음", "부모가 안 끝남", "대기 중이 아닌 종료", "다른 회원", "다른 인원", "최초 분 불일치", "접수가 종료 뒤", "마감 뒤 전환"])
def test_a_history_that_cannot_be_proven_is_refused(change):
    given = broken(change)
    assert original_deadline(given["call"], given["history"]) is None
    refused(ask(given), "BASIS_INSUFFICIENT")


def without(key):
    given = facts()
    del given[key]
    return given


@pytest.mark.parametrize("given", [
    without("history"), without("has_follow_up"), without("has_driver_request"), without("has_hold"), without("has_trip"), without("call"),
    facts(has_hold=None), facts(has_trip=0), facts(call(limits=None)), facts(call(wait_limit_at=None)),
], ids=["이력", "후속", "기사 요청", "점유", "운행", "호출", "점유 모름", "0은 확인이 아니다", "조건 없음", "마감 없음"])
def test_missing_facts_never_allow(given):
    refused(ask(given), "BASIS_INSUFFICIENT")


def test_time_without_a_zone_is_not_a_basis():
    refused(judge(facts(), REP, "SOLO", t("14:08:30").replace(tzinfo=None)), "BASIS_INSUFFICIENT")
    given = facts(call(requested_at=t("14:00:00").replace(tzinfo=None), wait_limit_at=t("14:00:00").replace(tzinfo=None) + timedelta(minutes=15)))
    refused(ask(given), "BASIS_INSUFFICIENT")


@pytest.mark.parametrize("over", [{"call_id": "call_99"}, {"after_status": "UNMATCHED"}, {"occurred_at": t("14:12:00")},
                                  {"occurred_at": t("13:59:59")}], ids=["남의 종료 기록", "부모 상태와 다름", "자식 접수 뒤 종료", "부모 접수 전 종료"])
@pytest.mark.parametrize("reason", ["MODE_CHANGED", "CHANGE_OF_PLANS"])
def test_an_ending_that_contradicts_the_parent_proves_nothing(reason, over):
    old = call("call_1", status="CANCELED") | {"ended": ended("call_1", "14:08:30", reason) | over}
    child = call("call_2", "call_1", requested="14:08:30", deadline="14:15:00" if reason == "MODE_CHANGED" else "14:23:30")
    assert original_deadline(child, [old]) is None
    refused(ask(facts(child, [old]), now="14:10:00"), "BASIS_INSUFFICIENT")


@pytest.mark.parametrize("route_plan_id", [None, "", 7])
def test_a_route_without_a_usable_id_is_not_confirmed(route_plan_id):
    refused(ask(pair(route_plan_id=route_plan_id), "PARTY_ONLY"), "TARGET_INELIGIBLE")


@pytest.mark.parametrize("minutes, deadline", [(15.5, "14:15:30"), (15.0, "14:15:00"), (0, "14:00:00"), (-1, "13:59:00")])
def test_the_wait_limit_is_a_positive_whole_number_of_minutes(minutes, deadline):
    given = facts(call(deadline=deadline))
    given["call"]["limits"]["wait_limit"] = minutes
    assert original_deadline(given["call"], []) is None
    refused(ask(given, now="13:00:00"), "BASIS_INSUFFICIENT")


@pytest.mark.parametrize("key", ["reason", "call_id", "occurred_at", "after_status"])
def test_a_missing_field_of_an_ending_is_unproven_for_the_public_deadline_too(key):
    given = converted_twice()
    del given["history"][0]["ended"][key]
    assert original_deadline(given["call"], given["history"]) is None
    refused(ask(given), "BASIS_INSUFFICIENT")
