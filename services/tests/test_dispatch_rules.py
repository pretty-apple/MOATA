"""배차 저장 단계의 순수 규칙: 마감, 견적, 여러 조의 차량 배정, 기사 순서. DB 없이 돈다."""
import copy
import itertools
import random
from datetime import datetime, timedelta

import pytest
from dispatch_world import J17

from dispatch import rules, service
from dispatch.repository import area_of


def at(clock):
    return datetime.fromisoformat(f"2026-12-24T{clock}+00:00")


W, Q, PICKUP = at("13:18:03"), at("13:06:00"), at("13:15:00")


def test_deadlines_follow_the_shortest_limit():
    t0 = at("13:04:02")
    hold = rules.hold_until(t0, W, PICKUP, Q, PICKUP)
    assert (hold, rules.rep_until(t0, hold)) == (at("13:05:32"), at("13:04:47"))
    assert rules.driver_until(at("13:04:26"), hold) == at("13:04:41")
    assert rules.driver_until(t0 + timedelta(seconds=85), hold) == hold  # 남은 5초만 준다
    assert rules.hold_until(t0, W, PICKUP, at("13:04:30"), PICKUP) == at("13:04:30")
    assert rules.rep_until(t0, at("13:04:30")) == at("13:04:30")


def check(now="13:04:02", caps=None, **changes):
    quote = copy.deepcopy(J17["quote"])
    for path, value in changes.items():
        target, *keys = quote, *path.split("__")
        for key in keys[:-1]:
            target = target[int(key) if key.isdigit() else key]
        target[int(keys[-1]) if keys[-1].isdigit() else keys[-1]] = value
    parties = {"C-1042": {"policy_id": "FARE-12", "participants": {"P1", "P2"}}, "C-1043": {"policy_id": "FARE-12", "participants": {"P3"}}}
    for call, cap in (caps or {}).items():
        parties[call]["agreed_cap"] = cap
    return rules.check_quote(J17["result"]["candidates"][0], parties, quote, at(now))


def test_quote_must_make_both_parties_cheaper():
    assert check() is None
    for solo in (10000, 9000):
        assert check(parties__1__solo_estimate_krw=solo, parties__1__saving_krw=solo - 10000) == "NOT_CHEAPER"


@pytest.mark.parametrize("changes", [
    {"candidate_id": "K8"}, {"route_plan_version": 2}, {"parties__0__policy_id": "FARE-13"}, {"parties__0__shares__0__estimate_krw": 5999},
    {"parties__0__shares__0__participant_id": "P9"}, {"parties__0__pooled_estimate_krw": -1}, {"parties__0__pooled_estimate_krw": 15000.0},
    {"parties__0__pooled_estimate_krw": True}, {"parties__0__offered_cap_krw": 14999}, {"parties__0__saving_krw": 1}, {"parties": []},
    {"parties__1__call_id": "C-1042"}, {"quote_id": ""}, {"valid_until": "내일"}, {"estimated_income_krw": None}, {"parties": None},
    {"quote_id": 7}, {"quote_id": "  "}, {"route_plan_version": True}, {"parties__0__saving_krw": 9000.0}, {"leg_fares_krw": None}, {"leg_fares_krw": []},
    {"leg_fares_krw": [18000, 7000]}, {"leg_fares_krw": [18000, 6000, -1]}, {"leg_fares_krw": [18000, 6000, True]}, {"leg_fares_krw": [18000, 6000, 1000.0]},
    {"leg_fares_krw": "123"}, {"estimated_income_krw": 2**31}, {"parties__0__solo_estimate_krw": 2**31, "parties__0__saving_krw": 2**31 - 15000}])
def test_broken_quote_is_requoted(changes):
    assert check(**changes) == "REQUOTE"


def test_quote_expires_on_the_second():
    assert check(now="13:05:59") is None
    assert check(now="13:06:00") == "REQUOTE"
    assert rules.check_quote(J17["result"]["candidates"][0], {}, None, at("13:04:02")) == "REQUOTE"


def test_agreed_cap_never_rises():
    assert check(caps={"C-1042": 15000}) is None
    assert check(caps={"C-1042": 14999}) == "REQUOTE"


def test_every_group_needs_its_own_car():
    assert rules.can_cover({"old": {"V1", "V2"}, "new": {"V1"}})
    assert not rules.can_cover({"old": {"V1"}, "new": {"V1"}})
    assert not rules.can_cover({"a": {"V1", "V2"}, "b": {"V1", "V2"}, "c": {"V1", "V2"}})
    assert rules.can_cover({"a": {"V1", "V2"}, "b": {"V2", "V3"}, "c": {"V1"}})
    assert rules.can_cover({})


def test_long_chain_of_groups_is_counted():
    """마지막 조가 들어가려면 앞의 모든 조가 다음 차로 하나씩 옮겨야 한다."""
    edges = {f"G{i:04}": {f"S{i:04}", f"S{i + 1:04}"} for i in range(1099)} | {"G1099": {"S0000"}}
    assert (rules.match_size(edges), rules.can_cover(edges)) == (1100, True)
    edges["G1098"].remove("S1099")
    assert (rules.match_size(edges), rules.can_cover(edges)) == (1099, False)


@pytest.mark.parametrize("edges, size", [({"A": {""}, "B": {""}}, 1), ({"A": {"", "S1"}, "B": {""}, "C": {"S1"}}, 2), ({"": {"S1"}, "B": {"S1", "S2"}}, 2)])
def test_blank_id_is_still_one_car(edges, size):
    assert (rules.match_size(edges), rules.can_cover(edges)) == (size, size == len(edges))


def test_match_size_equals_trying_every_assignment():
    rng = random.Random(7)
    for _ in range(500):
        edges = {f"G{g}": {s for s in ("", "S1", "S2", "S3") if rng.random() < 0.4} for g in range(4)}
        best = max(len({s for s, g in zip(cars, edges) if s in edges[g]}) for cars in itertools.product(*(sorted(e) or [None] for e in edges.values())))
        assert rules.match_size(edges) == best, edges


def test_spare_car_never_hurts_another_group_whatever_the_unknown_turns_out():
    rng, seen = random.Random(11), set()
    for _ in range(400):
        edges, unknown = {}, {}
        for g in "ABC":
            kinds = {s: rng.choice(["", "", "OK", "모름"]) for s in ("S1", "S2", "S3")}
            edges[g], unknown[g] = ({s for s, k in kinds.items() if k == kind} for kind in ("OK", "모름"))
        hidden = [(g, s) for g in unknown for s in unknown[g]]
        is_safe = True
        for turned in itertools.product([True, False], repeat=len(hidden)):
            found = {g: edges[g] | {s for (h, s), ok in zip(hidden, turned) if ok and h == g} for g in edges}
            is_safe = is_safe and rules.match_size({g: cars - {"S1"} for g, cars in found.items()}) == rules.match_size(found)
        can = rules.can_spare(edges, unknown, "S1")
        assert is_safe or not can, (edges, unknown)
        assert can == is_safe or hidden, (edges, unknown)  # 모르는 차가 없으면 정확히 같다
        seen.add((can, bool(hidden)))
    assert len(seen) == 4


def car(vehicle, phase="WAITING", zone="B", arrived="13:00:00", **changes):
    return {"shift_id": f"S-{vehicle}", "driver_id": f"D-{vehicle}", "vehicle_id": vehicle, "approval_status": "APPROVED", "driver_status": "ACTIVE",
            "is_pool_dispatch_enabled": True, "duty_status": "ONLINE", "vehicle_status": "ACTIVE", "taxi_type": "MEDIUM", "capacity": 3,
            "valid_from": at("00:00:00"), "valid_to": None, "is_same_driver": True, "is_same_vehicle": True, "vehicle_capacity": 3, "has_trip": False, "asked_by": None,
            "recorded_at": at("13:04:20"), "seq": 1, "zone_id": zone, "phase": phase, "arrived_at": at(arrived) if phase == "WAITING" else None} | changes


def eta(clock, **changes):
    return {"status": "OK", "eta": at(clock), "recorded_at": at("13:04:20"), "seq": 1, "computed_at": at("13:04:20")} | changes


NEED = {"proposal_id": "PR-5", "zone_id": "B", "pickup_at": PICKUP, "seat_count": 3, "is_pool": True}


def rank(cars, etas=None, now="13:04:26", tried=(), need=NEED):
    supply = {"route_cost_version": "MAP-2", "etas": {(f"S-{v}", "B"): e for v, e in (etas or {}).items()}}
    found, reasons = rules.rank_drivers(need, cars, supply, set(tried), at(now))
    return [c["vehicle_id"] for c in found], {k.removeprefix("S-"): v for k, v in reasons.items()}


def test_drivers_waiting_at_the_stand_go_first():
    cars = [car("V6", "NEARBY", None), car("V5", "INBOUND"), car("V4", "INBOUND"), car("V3", arrived="13:01:00"), car("V2"), car("V1")]
    order, reasons = rank(cars, {"V6": eta("13:05:00"), "V5": eta("13:06:00"), "V4": eta("13:06:00")})
    assert (order, reasons) == (["V1", "V2", "V3", "V4", "V5", "V6"], {})


def test_location_is_fresh_for_thirty_seconds():
    assert rank([car("V1", recorded_at=at("13:03:56"))]) == (["V1"], {})
    assert rank([car("V1", recorded_at=at("13:03:55"))]) == ([], {"V1": "LOCATION_STALE"})
    assert rank([car("V1", recorded_at=at("13:04:27"))]) == ([], {"V1": "LOCATION_STALE"})


def test_eta_must_match_the_last_location():
    far = [car("V1", "NEARBY", None)]
    assert rank(far, {"V1": eta("13:14:40")}) == (["V1"], {})
    assert rank(far, {"V1": eta("13:14:55")}) == ([], {"V1": "ETA_LATE"})  # 아직 출발하지 않았으니 계산 뒤 지난 6초를 더한다
    assert rank([car("V1", "INBOUND")], {"V1": eta("13:15:00")}) == (["V1"], {})
    assert rank([car("V1", "INBOUND")], {"V1": eta("13:15:01")}) == ([], {"V1": "ETA_LATE"})
    never = eta("13:14:40", eta=datetime.fromisoformat("9999-12-31T23:59:59+00:00"))
    assert rank([car("V2"), *far], {"V1": never}) == (["V2"], {"V1": "ETA_LATE"})  # 한 차의 값 때문에 다른 차까지 잃지 않는다
    for row in (None, eta("13:14:40", seq=0), {"status": "TIMEOUT", "recorded_at": at("13:04:20"), "seq": 1}):
        assert rank(far, row and {"V1": row}) == ([], {"V1": "ETA_UNKNOWN"})
    assert rank(far, {"V1": {"status": "NO_ROUTE", "recorded_at": at("13:04:20"), "seq": 1}}) == ([], {"V1": "NO_ROUTE"})


@pytest.mark.parametrize("change, reason", [
    ({"approval_status": "PENDING"}, "DRIVER_INELIGIBLE"), ({"driver_status": "SUSPENDED"}, "DRIVER_INELIGIBLE"),
    ({"is_pool_dispatch_enabled": False}, "DRIVER_INELIGIBLE"), ({"duty_status": "OFFLINE"}, "SHIFT_CLOSED"),
    ({"vehicle_status": "INACTIVE"}, "VEHICLE_INELIGIBLE"), ({"valid_to": at("13:04:26")}, "VEHICLE_INELIGIBLE"), ({"valid_from": at("13:04:27")}, "VEHICLE_INELIGIBLE"),
    ({"taxi_type": "LARGE"}, "VEHICLE_INELIGIBLE"), ({"is_same_driver": False}, "VEHICLE_INELIGIBLE"), ({"is_same_vehicle": False}, "VEHICLE_INELIGIBLE"),
    ({"capacity": 2}, "INSUFFICIENT_SEATS"), ({"vehicle_capacity": 2}, "INSUFFICIENT_SEATS"),
    ({"has_trip": True}, "DRIVER_BUSY"), ({"asked_by": "PR-9"}, "DRIVER_BUSY"), ({"recorded_at": None}, "LOCATION_STALE")])
def test_ineligible_driver(change, reason):
    assert rank([car("V1", **change)]) == ([], {"V1": reason})


def test_registration_is_valid_from_the_exact_time():
    assert rank([car("V1", valid_from=at("13:04:26"))]) == (["V1"], {})


def test_same_driver_is_not_asked_twice_even_in_another_car():
    assert rank([car("V1"), car("V9", driver_id="D-V1")], tried=["D-V1"]) == ([], {"V1": "ALREADY_ASKED", "V9": "ALREADY_ASKED"})


def test_own_request_is_not_a_conflict():
    assert rank([car("V1", asked_by="PR-5")]) == (["V1"], {})


def test_party_only_ignores_pool_setting():
    assert rank([car("V1", is_pool_dispatch_enabled=False)], need=NEED | {"is_pool": False}) == (["V1"], {})


OTHER = NEED | {"proposal_id": "PR-6", "zone_id": "C"}
NO_POOL = {"is_pool_dispatch_enabled": False}  # 다른 조(동승)는 태울 수 없는 차


@pytest.mark.parametrize("cars, etas, picked", [
    ([car("V1"), car("V2", arrived="13:01:00", **NO_POOL)], {}, ("V2", None)),
    ([car("V1")], {}, (None, "ETA_UNKNOWN")),
    ([car("V1")], {"V1": eta("13:09:00")}, (None, "DRIVER_RESERVED")),
    ([car("V1")], {"V1": eta("13:09:00", status="NO_ROUTE")}, ("V1", None)),
    ([car("V1"), car("V3", zone="C")], {}, ("V1", None)),
    ([car("V1"), car("V3", "NEARBY", None)], {"V1": eta("13:09:00", status="NO_ROUTE")}, ("V1", None))],
    ids=["막지 않는 차", "모름", "유일한 차", "못 가는 차", "다른 조는 이미 충분", "무관한 모름"])
def test_car_that_another_group_may_need_is_not_taken(cars, etas, picked):
    """혼자 타는 PR-5가 B에서 차를 고른다. C에서 타는 PR-6도 차가 필요하다."""
    p = {"proposal_id": "PR-5", "zone_id": "B", "pickup_at": PICKUP, "reservation": {"seat_count": 3}, "rep_by": None, "attempts": [], "refused": set()}
    supply = {"route_cost_version": "MAP-2", "etas": {(f"S-{v}", "C"): e for v, e in etas.items()}}
    driver, error = service._pick_driver(p, [OTHER], cars, supply, at("13:04:26"))
    assert (driver and driver["vehicle_id"], error) == picked


@pytest.mark.parametrize("address, area", [
    ("서울 강남구 역삼동 123-4 모아아파트 101동", "강남구 역삼동"), ("서울특별시 강남구 역삼동", "강남구 역삼동"), ("경기 성남시 분당구 정자동 178-1", "분당구 정자동"),
    ("서울 성동구 성수동2가 300-1", "성동구 성수동2가"), ("서울 종로구 종로1가 24", "종로구 종로1가"), ("경기도 양평군 양서면 양수리 1", "양서면 양수리"), ("세종특별자치시 조치원읍 신흥리 산 1", "조치원읍"),
    ("서울 강남구 테헤란로 152 101동", "강남구"), ("서울 강남구 강남대로 지하396", "강남구"), ("서울 송파구 올림픽로 300 가동", "송파구"),
    ("서울 송파구 가동", "송파구"), ("서울 송파구 모아아파트 나동", "송파구"), ("서울 송파구 모아빌라동 3", "송파구"),
    ("서울 강남구 모아아파트101동", "강남구"), ("서울 강남구 모아아파트가동", "강남구"), ("서울 강남구 모아오피스텔나동 3", "강남구"), ("서울 강남구 모아빌라1동 502", "강남구"), ("서울 강남구 래미안101동 1203", "강남구"), ("서울 강남구 역삼1동 737", "강남구"), ("송파구 1", "송파구"),
    ("서울", None), ("모아아파트 101동", None), ("북측출입구 앞", None), ("", None), (None, None)])
def test_area_stops_before_the_detailed_address(address, area):
    assert area_of(address) == area


@pytest.mark.parametrize("now, error", [("13:11:00", None), ("13:11:01", "PICKUP_UNREACHABLE")])
def test_everyone_can_still_walk_to_the_pickup(now, error):
    """240초를 걸어 13:15:00에 닿아야 한다."""
    plan = J17["result"]["candidates"][0]["route_plan"]
    limits = {"walk_limit": 8, "detour_limit": 10}
    calls = {"C-1042": {"limits": limits, "people": [{"participant_id": "P1"}, {"participant_id": "P2"}]},
             "C-1043": {"limits": limits, "people": [{"participant_id": "P3"}]}}
    assert rules.check_limits(calls, {"C-1042": 240, "C-1043": 240}, plan, at(now)) == error


PLAN = J17["result"]["candidates"][0]["route_plan"]


def limits_of(walk=5, detour=10):
    return {"walk_limit": walk, "detour_limit": detour}


def check_plan(walks=(240, 240), detours=(0, 0, 0), limits=None):
    limits, plan = limits or (limits_of(), limits_of()), copy.deepcopy(PLAN)
    for row in plan["passenger_times"]:
        row["detour_seconds"] = dict(zip(("P1", "P2", "P3"), detours))[row["participant_id"]]
    calls = {"C-1042": {"limits": limits[0], "people": [{"participant_id": "P1"}, {"participant_id": "P2"}]},
             "C-1043": {"limits": limits[1], "people": [{"participant_id": "P3"}]}}
    return rules.check_limits(calls, dict(zip(calls, walks)), plan, at("13:04:02"))


@pytest.mark.parametrize("values, error", [
    ({"walks": (300, 240)}, None), ({"walks": (301, 240)}, "LIMIT_EXCEEDED"), ({"walks": (240, 301)}, "LIMIT_EXCEEDED"),
    ({"detours": (600, 600, 600)}, None), ({"detours": (601, 0, 0)}, "LIMIT_EXCEEDED"), ({"detours": (0, 601, 0)}, "LIMIT_EXCEEDED"),
    ({"detours": (0, 0, 601)}, "LIMIT_EXCEEDED"), ({"walks": (300, 301), "limits": (limits_of(), limits_of(walk=8))}, None),
    ({"limits": (limits_of(walk=None), limits_of())}, "LIMIT_EXCEEDED"), ({"limits": (limits_of(), limits_of(detour=None))}, "LIMIT_EXCEEDED")])
def test_pool_keeps_every_walk_and_detour_limit(values, error):
    """한도와 딱 맞으면 받는다. 외부 동승은 한도를 모르면 받지 않는다."""
    assert check_plan(**values) == error


def person(**changes):
    return {"status": "ACTIVE", "dropoff": True, "gender": "FEMALE", "phone_verified": True, "pool_consent_at": at("13:03:00")} | changes


def pool(*sizes, limits=None, mode="EXTERNAL_POOL", **changes):
    """sizes만큼의 일행. changes는 마지막 사람에게만 적용한다."""
    calls = {f"C-{n}": {"mode": mode, "people": [person() for _ in range(size)],
                        "limits": {"headcount": size, "taxi_type": "MEDIUM", "gender_rule": "SAME_GENDER", "max_size": 3}} for n, size in enumerate(sizes)}
    last = calls[f"C-{len(sizes) - 1}"]
    last["people"][-1] |= changes
    last["limits"] = last["limits"] | (limits or {})
    return calls


def roomy(*sizes):
    """두 일행이 모두 4명까지 괜찮다고 해도 외부 동승은 3명까지다."""
    calls = pool(*sizes)
    for call in calls.values():
        call["limits"]["max_size"] = 4
    return calls


@pytest.mark.parametrize("sizes", [(1, 1), (1, 2), (2, 1)])
def test_two_parties_of_two_or_three_people(sizes):
    assert rules.check_group(pool(*sizes), sum(sizes)) is None
    assert rules.check_group(pool(*sizes), sum(sizes) + 1) == "PARTY_INELIGIBLE"  # 후보의 좌석 수가 실제 인원과 다르다


@pytest.mark.parametrize("calls, seats, error", [
    (pool(2, 2), 4, "PARTY_INELIGIBLE"), (roomy(2, 2), 4, "PARTY_INELIGIBLE"), (roomy(1, 3), 4, "PARTY_INELIGIBLE"),
    (pool(1, 1, 1), 3, "PARTY_INELIGIBLE"), (pool(1, 1, mode="SOLO"), 2, "PARTY_INELIGIBLE"), (pool(1, 1, 1, mode="PARTY_ONLY"), 3, "PARTY_INELIGIBLE"),
    (pool(1, 1, 1, mode="SOLO"), 3, "PARTY_INELIGIBLE"), ({}, 0, "PARTY_INELIGIBLE"), (pool(1, 1, limits={"max_size": 1}), 2, "PARTY_INELIGIBLE"), (pool(1, 1, limits={"max_size": None}), 2, "PARTY_INELIGIBLE"),
    (pool(1, 1, limits={"headcount": 2}), 2, "PARTY_CHANGED"), (pool(1, 1, limits={"taxi_type": "LARGE"}), 2, "PARTY_INELIGIBLE"),
    (pool(1, 1, limits={"gender_rule": "ANY"}), 2, "PARTY_INELIGIBLE"), (pool(1, 1, gender="MALE"), 2, "PARTY_INELIGIBLE"),
    (pool(1, 1, phone_verified=False), 2, "PARTY_INELIGIBLE"), (pool(1, 1, pool_consent_at=None), 2, "PARTY_INELIGIBLE"),
    (pool(1, 1, status="WITHDRAWN"), 2, "PARTY_INELIGIBLE"), (pool(1, 1, dropoff=None), 2, "PARTY_INELIGIBLE"),
    (pool(1, 1, mode="PARTY_ONLY"), 2, "PARTY_INELIGIBLE"), (pool(2), 2, "PARTY_INELIGIBLE"), ({"C-0": {**pool(1)["C-0"], "limits": None}}, 1, "PARTY_CHANGED")])
def test_pool_eligibility(calls, seats, error):
    assert rules.check_group(calls, seats) == error


def test_party_only_needs_no_pool_conditions():
    alone = pool(2, mode="PARTY_ONLY", limits={"gender_rule": "ANY", "max_size": None}, gender="MALE", phone_verified=False, pool_consent_at=None)
    assert rules.check_group(alone, 2) is None


def test_readiness_uses_the_time_the_pair_was_found():
    calls = {"C-1042": {"limits": {"ready_at": at("13:03:03")}}, "C-1043": {"limits": {"ready_at": at("13:04:00")}}}
    assert rules.is_ready(calls, "2026-12-24T13:04:00Z", at("13:04:02"))
    assert not rules.is_ready(calls, "2026-12-24T13:03:59Z", at("13:10:00"))  # 조합을 찾을 때는 준비되지 않았다


def test_single_call_is_ready_from_its_own_time():
    calls = {"C-1043": {"limits": {"ready_at": at("13:04:00")}}}
    assert rules.is_ready(calls, None, at("13:04:00")) and not rules.is_ready(calls, None, at("13:03:59"))
