from datetime import datetime, timedelta

import pytest

from core.http import utc_z as utc
from dispatch.kept_pair import compose, judge, within_cap


def t(clock: str) -> datetime:
    return datetime.fromisoformat(f"2026-12-29T{clock}+00:00")


NOW = t("14:05:00")
A, B = "call_a", "call_b"
def origin(n, **over):
    return {"released_generation": n + 3, "wait_limit_at": t(f"14:1{n}:00"), "agreed_cap": 10000 + n, "rep_id": f"ptc_{n}",
            "participant_ids": [f"ptc_{n}"], "left_at": t("14:04:00"), "passengers": {f"ptc_{n}": "WAITING"}} | over


def source(a=None, b=None, **over):
    return {"trip_id": "trip_1", "driver_cancel_reason": "CANNOT_ARRIVE_ON_TIME", "dropoff_order": [["ptc_2"], ["ptc_1"]],
            "calls": {B: origin(2, **(b or {})), A: origin(1, **(a or {}))}} | over


SOURCE = source()
LATEST = {A: ("trip_1", "DRIVER_CANCELED"), B: ("trip_1", "DRIVER_CANCELED")}


def call(n, **over):
    return {"status": "REQUESTED", "mode": "EXTERNAL_POOL", "version": 5, "dispatch_generation": n + 3, "wait_limit_at": t(f"14:1{n}:00"),
            "agreed_cap": 10000 + n, "rep_id": f"ptc_{n}", "participant_ids": [f"ptc_{n}"], "active_proposal_id": None,
            "dispatch_job_id": None, "has_hold": False} | over


def calls(a=None, b=None):
    return {A: call(1, **(a or {})), B: call(2, **(b or {}))}


def ask(origin=SOURCE, state=None, kept=((A, B),), latest=LATEST, excluded=(), now=NOW):
    return judge(origin, state or calls(), [list(k) for k in kept], latest, excluded, now)


def test_the_same_two_are_offered_again_with_their_order_cap_and_first_deadline():
    result = ask()
    assert result.reason is None
    assert result.basis == {
        "source_trip_id": "trip_1", "call_ids": [A, B], "dropoff_order": [["ptc_2"], ["ptc_1"]], "wait_limit_at": t("14:11:00"),
        "calls": {A: {"version": 5, "dispatch_generation": 4, "wait_limit_at": t("14:11:00"), "agreed_cap": 10001, "rep_id": "ptc_1",
                      "participant_ids": ["ptc_1"]},
                  B: {"version": 5, "dispatch_generation": 5, "wait_limit_at": t("14:12:00"), "agreed_cap": 10002, "rep_id": "ptc_2",
                      "participant_ids": ["ptc_2"]}},
    }


def test_the_order_of_ids_does_not_matter_and_nothing_is_changed():
    before = repr((SOURCE, LATEST))
    assert ask(source(calls=dict(reversed(SOURCE["calls"].items()))), kept=((B, A),)) == ask()
    assert repr((SOURCE, LATEST)) == before


def refused(result, reason):
    assert result == (reason, None)


@pytest.mark.parametrize("over", [
    {"kept": ()}, {"kept": ((A, "call_x"),)},
    {"latest": LATEST | {B: ("trip_2", "DRIVER_CANCELED")}},
    {"latest": LATEST | {B: ("trip_1", "CUSTOMER_CANCELED")}},
    {"latest": {A: LATEST[A]}},
    {"origin": source(calls={A: origin(1)})},
    {"origin": source(trip_id=None)},
], ids=["유지 조 없음", "다른 짝", "다른 운행", "다른 취소 사유", "한쪽 기록 없음", "한 호출", "원 운행 없음"])
def test_only_the_very_pair_of_that_trip_is_kept(over):
    refused(ask(**over), "NOT_KEPT_PAIR")


@pytest.mark.parametrize("reason", ["VEHICLE_BREAKDOWN", None, "OTHER"])
def test_a_breakdown_or_unknown_driver_reason_is_not_this_path(reason):
    refused(ask(source(driver_cancel_reason=reason)), "NOT_REMATCH_REASON")


@pytest.mark.parametrize("over, reason", [
    ({"a": {"status": "CANCELED"}}, "NOT_WAITING"),
    ({"a": {"status": "PROVISIONAL"}}, "NOT_WAITING"),
    ({"b": {"mode": "SOLO"}}, "NOT_WAITING"),
    ({"a": {"participant_ids": ["ptc_1", "ptc_9"]}}, "PARTY_CHANGED"),
    ({"a": {"dispatch_generation": 99}}, "BASIS_CHANGED"),
    ({"a": {"wait_limit_at": t("14:30:00")}}, "BASIS_CHANGED"),
    ({"a": {"agreed_cap": 99999}}, "BASIS_CHANGED"),
    ({"a": {"rep_id": "ptc_2"}}, "BASIS_CHANGED"),
    ({"a": {"participant_ids": []}}, "PARTY_CHANGED"),
    ({"a": {"active_proposal_id": "prp_2"}}, "OWNED"),
    ({"b": {"dispatch_job_id": "J-2"}}, "OWNED"),
    ({"b": {"has_hold": True}}, "OWNED"),
], ids=["한쪽 취소", "확보 중", "방식 다름", "인원 편입", "전원 이탈", "과거 세대", "마감 연장", "상한 인상", "남의 대표", "새 제안", "새 작업", "점유"])
def test_either_side_moving_on_ends_the_pair(over, reason):
    refused(ask(state=calls(**over)), reason)


def with_deadline(clock):
    return {"origin": source(a={"wait_limit_at": t(clock)}), "state": calls(a={"wait_limit_at": t(clock)})}


@pytest.mark.parametrize("clock", ["14:05:00", "14:04:59"])
def test_the_earlier_first_deadline_closes_the_pair(clock):
    refused(ask(**with_deadline(clock)), "WAIT_EXPIRED")


def test_one_instant_before_the_earlier_deadline_is_still_open():
    assert ask(**with_deadline("14:05:00.000001")).reason is None


@pytest.mark.parametrize("over, reason", [
    ({"left_at": None}, "NOT_RELEASED"),
    ({"passengers": {"ptc_1": "BOARDED"}}, "BOARDED"),
    ({"passengers": {"ptc_1": "ALIGHTED"}}, "BOARDED"),
    ({"passengers": {}}, "BASIS_INSUFFICIENT"),
    ({"passengers": {"ptc_9": "WAITING"}}, "BASIS_INSUFFICIENT"),
    ({"passengers": {"ptc_1": None}}, "BASIS_INSUFFICIENT"),
    ({"left_at": True}, "BASIS_INSUFFICIENT"),
    ({"released_generation": None}, "BASIS_INSUFFICIENT"),
    ({"wait_limit_at": None}, "BASIS_INSUFFICIENT"),
    ({"agreed_cap": None}, "BASIS_INSUFFICIENT"),
    ({"rep_id": "ptc_2"}, "BASIS_INSUFFICIENT"),
    ({"rep_id": None}, "BASIS_INSUFFICIENT"),
], ids=["이탈 기록 없음", "탑승", "하차", "탑승 기록 누락", "남의 탑승 기록", "모르는 탑승 상태", "참은 시각이 아니다", "해제 세대 없음", "최초 마감 없음",
        "동의 상한 없음", "남의 대표", "대표 없음"])
def test_the_release_of_the_original_trip_must_be_proven(over, reason):
    refused(ask(source(a=over)), reason)


def test_current_values_never_stand_in_for_the_original_trip():
    bare = source()
    del bare["calls"][A]["released_generation"]
    refused(ask(bare), "BASIS_INSUFFICIENT")


def test_the_result_holds_copies_of_the_lists():
    origin_, state = source(), calls()
    result = ask(origin_, state)
    state[A]["participant_ids"].append("ptc_9")
    origin_["calls"][A]["participant_ids"].append("ptc_9")
    origin_["dropoff_order"][0].append("ptc_9")
    assert result == ask()


def test_an_excluded_pair_is_not_offered_again():
    refused(ask(excluded=[(B, A)]), "EXCLUDED_PAIR")


@pytest.mark.parametrize("over", [
    {"state": {A: call(1)}},
    {"state": calls(a={"agreed_cap": None})},
    {"state": calls(a={"wait_limit_at": None})},
    {"state": calls(a={"has_hold": None})},
    {"state": calls(a={"dispatch_generation": True})},
    {"origin": source(dropoff_order=[["ptc_1"]])},
    {"origin": source(dropoff_order=[["ptc_1"], ["ptc_1", "ptc_2"]])},
    {"origin": source(dropoff_order=[[], ["ptc_2"], ["ptc_1"]])},
    {"now": NOW.replace(tzinfo=None)},
], ids=["호출 누락", "상한 없음", "마감 없음", "점유 모름", "참은 세대가 아니다", "하차 누락", "하차 중복", "빈 정차", "시간대 없음"])
def test_missing_facts_never_keep_a_pair(over):
    refused(ask(**over), "BASIS_INSUFFICIENT")


def test_a_release_recorded_after_now_proves_nothing():
    assert ask(source(a={"left_at": NOW})).reason is None
    refused(ask(source(a={"left_at": t("14:05:00.000001")})), "BASIS_INSUFFICIENT")


def test_one_rider_cannot_belong_to_both_calls():
    both = origin(2, participant_ids=["ptc_1"], rep_id="ptc_1", passengers={"ptc_1": "WAITING"})
    given = source(calls={A: origin(1), B: both}, dropoff_order=[["ptc_1", "ptc_1"]])
    state = calls(b={"participant_ids": ["ptc_1"], "rep_id": "ptc_1"})
    refused(ask(given, state), "BASIS_INSUFFICIENT")


def person(n, **over):
    return {"participant_id": f"ptc_{n}", "dropoff_id": f"D{n}", "eligible": True, "pool_consent": True, "matching_group": "G"} | over


def ride(n, **party):
    return {"policy_id": "policy_1", "walks": {"P": 120},
            "party": {"rep_id": f"ptc_{n}", "route_version": 2, "mode": "EXTERNAL_POOL", "taxi_type": "MEDIUM", "gender_rule": "SAME",
                      "headcount": 1, "max_size": 3, "walk_limit_seconds": 480, "detour_limit_seconds": 600, "participants": [person(n)]} | party}


def riding(a=None, b=None):
    return {A: ride(1, **(a or {})), B: ride(2, **(b or {}))}


def cost(start, end, seconds, meters=1000):
    return {"from": start, "to": end, "duration_seconds": seconds, "distance_m": meters}


def plan(pickup="14:08:00", first="D2", second="D1"):
    at = datetime.fromisoformat(f"2026-12-29T{pickup}+00:00")
    solo = {"D2": 600, "D1": 700}
    between = 300
    eta = [at + timedelta(seconds=solo[first]), at + timedelta(seconds=solo[first] + between)]
    rider = {"D1": "ptc_1", "D2": "ptc_2"}
    return {"pickup_at": utc(at),
            "stops": [{"sequence": i + 1, "stop_id": d, "alight": [rider[d]], "eta": utc(eta[i])} for i, d in enumerate((first, second))],
            "legs": [cost("P", first, solo[first]) | {"on_board": ["ptc_1", "ptc_2"]}, cost(first, second, between) | {"on_board": [rider[second]]}],
            "passenger_times": [
                {"participant_id": rider[first], "solo_seconds": solo[first], "pooled_seconds": solo[first], "detour_seconds": 0},
                {"participant_id": rider[second], "solo_seconds": solo[second], "pooled_seconds": solo[first] + between,
                 "detour_seconds": solo[first] + between - solo[second]}]}


def span(start, end):
    return {"from": f"2026-12-29T{start}Z", "until": end and f"2026-12-29T{end}Z"}


def bay(bay_id="B-1", free=None, windows=None, cleanup=None):
    return {"bay_id": bay_id, "free": free or [span("14:00:00", "14:30:00")], "boarding_windows": windows or [span("14:00:00", "14:20:00")],
            "cleanup_pending": cleanup or []}


def supply(**over):
    return {"zone_id": "Z", "pickup_point_id": "P", "stop_seconds": 30, "cutoff_lead_seconds": 60, "blocked": [], "bays": [bay("B-2"), bay()],
            "route_plan": plan(), "route_cost_version": "MAP-2", "valid_until": t("14:10:00"),
            "route_costs": [cost("P", "D2", 600), cost("D2", "D1", 300), cost("P", "D1", 700), cost("D1", "D2", 300)]} | over


def made(kept=None, conditions=None, offer=None, now=NOW):
    return compose(kept or ask(), conditions or riding(), offer or supply(), now)


def test_the_same_two_get_a_new_point_and_bay_in_their_saved_order():
    result = made()
    assert result.reason is None
    found = result.basis
    assert (found["zone_id"], found["pickup_point_id"], found["bay_id"], found["seat_count"]) == ("Z", "P", "B-1", 2)
    assert found["calls"] == [{"call_id": A, "version": 5, "party_route_version": 2}, {"call_id": B, "version": 5, "party_route_version": 2}]
    assert [s["alight"] for s in found["route_plan"]["stops"]] == [["ptc_2"], ["ptc_1"]]
    assert found["boarding_window"]["from"] == "2026-12-29T14:08:00Z"
    assert made() == result
    assert made(offer=supply(route_plan=plan("14:09:00"))).basis["candidate_id"] != found["candidate_id"]


def test_a_refused_judgement_stays_refused():
    refused(made(ask(source(driver_cancel_reason="VEHICLE_BREAKDOWN"))), "NOT_REMATCH_REASON")
    refused(made(ask(state=calls(a={"status": "CANCELED"}))), "NOT_WAITING")


@pytest.mark.parametrize("over, reason", [
    ({"a": {"rep_id": "ptc_9"}}, "PARTY_CHANGED"),
    ({"a": {"participants": [person(9)]}}, "PARTY_CHANGED"),
    ({"a": {"participants": [person(1, pool_consent=False)]}}, "PARTY_INELIGIBLE"),
    ({"b": {"participants": [person(2, matching_group="H")]}}, "PARTY_INELIGIBLE"),
    ({"a": {"max_size": 1}}, "SEAT_COUNT_INVALID"),
    ({"a": {"walk_limit_seconds": 119}}, "WALK_LIMIT"),
    ({"a": {"detour_limit_seconds": 199}}, "DETOUR_LIMIT"),
], ids=["대표 변경", "다른 참여자", "동의 없음", "다른 성별 묶음", "인원 상한", "보행 초과", "우회 초과"])
def test_the_original_ride_conditions_still_hold(over, reason):
    refused(made(conditions=riding(**over)), reason)


@pytest.mark.parametrize("over, reason", [
    ({"route_plan": plan(first="D1", second="D2")}, "ORDER_CHANGED"),
    ({"route_costs": [cost("P", "D2", 601), cost("D2", "D1", 300), cost("P", "D1", 700)]}, "ROUTE_INVALID"),
    ({"valid_until": NOW}, "STALE_COST"),
    ({"pickup_point_id": "Q"}, "WALK_LIMIT"),
    ({"route_plan": plan("14:06:59")}, "PICKUP_UNREACHABLE"),
    ({"cutoff_lead_seconds": 180}, "PICKUP_UNREACHABLE"),
    ({"bays": []}, "NO_BAY"),
    ({"bays": [bay(free=[span("14:00:00", "14:08:29")])]}, "NO_BAY"),
    ({"bays": [bay(windows=[span("14:00:00", "14:08:00")])]}, "NO_BAY"),
    ({"blocked": [span("14:08:29", None)]}, "NO_BAY"),
    ({"bays": [bay(cleanup=[span("14:07:00", "14:08:01")])]}, "NO_BAY"),
    ({"route_plan": plan("14:11:00")}, "NO_BAY"),
], ids=["하차 순서 바뀜", "비용 불일치", "비용 만료", "걸어갈 수 없는 지점", "걸어서 못 닿음", "마감 선행 부족", "칸 없음", "빈 시간 부족", "승차 가능 시간 끝",
        "차단", "정리 대기", "대기 마감 정각 승차"])
def test_a_new_point_bay_or_route_that_does_not_fit_gives_no_candidate(over, reason):
    refused(made(offer=supply(**over)), reason)


def test_another_bay_is_used_when_the_first_is_taken():
    taken = supply(bays=[bay(cleanup=[span("14:00:00", None)]), bay("B-2")])
    assert made(offer=taken).basis["bay_id"] == "B-2"


def test_no_candidate_from_the_earlier_first_deadline_on():
    kept = ask()
    late = supply(route_plan=plan("14:10:59"), valid_until=t("14:30:00"), stop_seconds=1, cutoff_lead_seconds=0)
    assert made(kept, offer=late, now=t("14:08:00")).reason is None
    refused(made(kept, offer=late, now=t("14:11:00")), "WAIT_EXPIRED")


@pytest.mark.parametrize("over", [{"stop_seconds": 0}, {"route_plan": None}, {"route_costs": None}, {"bays": None}])
def test_a_broken_supply_is_not_a_missing_bay(over):
    refused(made(offer=supply(**over)), "BASIS_INSUFFICIENT")


def fare(call_id, n, cap):
    return {"call_id": call_id, "policy_id": "policy_1", "solo_estimate_krw": 20000, "pooled_estimate_krw": 9000, "offered_cap_krw": cap,
            "saving_krw": 11000, "shares": [{"participant_id": f"ptc_{n}", "estimate_krw": 9000}]}


def quote(found, a=10001, b=10002, **over):
    return {"quote_id": "q_1", "candidate_id": found["candidate_id"], "route_plan_id": found["route_plan_id"], "route_plan_version": 1,
            "valid_until": "2026-12-29T14:09:00Z", "parties": [fare(A, 1, a), fare(B, 2, b)], "leg_fares_krw": [9000, 9000],
            "estimated_income_krw": 18000} | over


def test_a_quote_may_reach_each_agreed_cap_but_not_pass_it():
    kept, found = ask(), made().basis
    check = lambda given: within_cap(found, kept, riding(), given, NOW)
    assert check(quote(found)) is None
    assert check(quote(found, a=10002)) == "REQUOTE"
    assert check(quote(found, b=10003)) == "REQUOTE"
    assert check(quote(found, candidate_id="other")) == "REQUOTE"
    assert check(None) == "REQUOTE"
    assert within_cap(found, kept, riding(), quote(found), t("14:11:00")) == "WAIT_EXPIRED"


def test_the_candidate_holds_its_own_route_and_a_refused_judgement_takes_no_quote():
    offer = supply()
    result = made(offer=offer)
    offer["route_plan"]["stops"].reverse()
    assert result == made()
    refusal = ask(source(driver_cancel_reason="VEHICLE_BREAKDOWN"))
    assert within_cap(made().basis, refusal, riding(), quote(made().basis), NOW) == "NOT_REMATCH_REASON"


def test_an_old_candidate_with_its_old_quote_is_refused_after_the_basis_moves():
    found = made().basis
    moved = ask(source(a={"released_generation": 9}), calls(a={"dispatch_generation": 9}))
    assert moved.reason is None
    assert within_cap(found, moved, riding(), quote(found), NOW) == "BASIS_CHANGED"
    for over in ({"a": {"route_version": 3}}, {"b": {"walk_limit_seconds": 600}}):
        assert within_cap(found, ask(), riding(**over), quote(found), NOW) == "BASIS_CHANGED"
    assert within_cap(found, ask(), riding(), quote(found), NOW) is None


@pytest.mark.parametrize("over", [{"pool_consent": "false"}, {"pool_consent": 1}, {"eligible": "false"}, {"matching_group": None},
                                  {"matching_group": ""}])
def test_consent_eligibility_and_matching_group_must_be_real_values(over):
    both = {"participants": [person(1, **over)]}, {"participants": [person(2, **over)]}
    refused(made(conditions=riding(*both)), "PARTY_INELIGIBLE")


@pytest.mark.parametrize("walk", [-1, -600, True, 1.5])
def test_a_walk_is_a_non_negative_whole_number(walk):
    conditions = riding()
    conditions[A]["walks"] = {"P": walk}
    refused(made(conditions=conditions), "BASIS_INSUFFICIENT")


@pytest.mark.parametrize("twin", [cost("P", "D2", 601), cost("P", "D2", 600.0), cost("P", "D2", 600, 1000.0)], ids=["601초", "실수 초", "실수 거리"])
@pytest.mark.parametrize("first", [False, True], ids=["뒤", "앞"])
def test_a_conflicting_cost_of_one_way_is_refused_in_either_order(twin, first):
    rows = supply()["route_costs"]
    refused(made(offer=supply(route_costs=[twin, *rows] if first else [*rows, twin])), "ROUTE_INVALID")


def test_the_same_cost_twice_is_not_a_conflict():
    rows = supply()["route_costs"]
    assert made(offer=supply(route_costs=rows + rows)).reason is None


def test_an_old_quote_does_not_pass_for_the_candidate_of_a_new_route_version():
    old, changed = made().basis, riding(a={"route_version": 3})
    new = made(conditions=changed).basis
    assert new["candidate_id"] != old["candidate_id"] and new["route_plan_id"] != old["route_plan_id"]
    assert within_cap(new, ask(), changed, quote(old), NOW) == "REQUOTE"
    assert within_cap(new, ask(), changed, quote(new), NOW) is None


@pytest.mark.parametrize("group", [" ", "\t", "  \n"])
def test_a_blank_matching_group_is_no_group(group):
    both = {"participants": [person(1, matching_group=group)]}, {"participants": [person(2, matching_group=group)]}
    refused(made(conditions=riding(*both)), "PARTY_INELIGIBLE")


@pytest.mark.parametrize("conditions", [{A: ride(1)}, {B: ride(2)}, {}, None, {A: ride(1), B: {}}])
def test_missing_ride_conditions_refuse_the_quote_without_an_error(conditions):
    found = made().basis
    assert within_cap(found, ask(), conditions, quote(found), NOW) == "BASIS_INSUFFICIENT"
