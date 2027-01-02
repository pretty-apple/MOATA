"""목표에서 확보와 제안을 빼고 남은 만큼만 추천하는지, 배분이 채울 수 있는 자리를 비우지 않는지."""
import itertools
import random
import time
from collections import Counter

import pytest
from planning_world import kit

from planning.contract import PlanningError
from planning.supply import decide as supply
from planning.supply.assignment import Assignment
from planning.supply.decide import Need, decide

NOW = "2024-08-03T11:50:00Z"
SLOT = "2024-08-03T12:00:00Z"
NEXT = "2024-08-03T12:05:00Z"


def zones(first=None, second=None):
    """{지점: 목표}로 만든 zones 문서"""
    doc = kit("zones")
    for row, wanted in zip(doc["rows"], (first or {}, second or {})):
        row["selected"] = [{"zone": k, "candidate_id": k, "target_cars": n, "capacity": 9, "approach": f"in_{k}", "policy_revision": 1,
                            "parties": [], "cutoff_lead_seconds": 0} for k, n in wanted.items()]
    return doc


def car(name, state="IDLE", at=None, seen=NOW, seats=4, **etas):
    return {"driver_id": name, "vehicle_id": f"v{name}", "shift_id": f"s{name}", "state": state, "seats": seats, "observed_at": seen, "received_at": seen,
            "candidate_id": at, "routes": {k: {"approach": f"in_{k}", "eta_sec": n, "distance_m": n * 5} for k, n in etas.items()}}


def fleet(*cars):
    return {"map_version": "jamsil-demo-1", "snapshot_id": "base", "drivers": list(cars)}


def held(name, place, status="ACCEPTED", slot=SLOT, **changed):
    return {"id": f"r{name}", "driver_id": name, "vehicle_id": f"v{name}", "shift_id": f"s{name}", "candidate_id": place, "zone": place, "slot": slot,
            "seat_count": 1, "is_pool": False, "taxi_type": "MEDIUM", "status": status, "policy_revision": 1, **changed}


def sent(made):
    return {o["driver_id"]: o["candidate_id"] for o in made.offers}


def row(made, place, start=SLOT):
    return next({k: r[k] for k in ("target", "secured", "pending", "unsecured", "no_candidate")} for r in made.rows if (r["candidate_id"], r["start"]) == (place, start))


@pytest.mark.parametrize("name", ["zones", "closed"])
def test_the_handoff_fleet_gets_one_place_per_car(name):
    made = decide(kit(name), kit("fleet"), [], kit(name)["context"]["issued_at"])
    assert made.offers and all(max(Counter(o[k] for o in made.offers).values()) == 1 for k in ("driver_id", "vehicle_id", "shift_id"))
    assert name == "zones" or "B" not in {o["zone"] for o in made.offers}
    for r in made.rows:
        assert r["secured"] + r["pending"] + r["no_candidate"] == max(r["target"], r["secured"])


def test_secured_and_pending_cars_are_subtracted_separately():
    cars = [car(n, A=100) for n in "abcd"] + [car("w", "WAITING", "A", A=0)]
    made = decide(zones({"A": 4}), fleet(*cars), [held("a", "A"), held("b", "A", "OFFERED")], NOW)
    assert row(made, "A") == {"target": 4, "secured": 2, "pending": 2, "unsecured": 2, "no_candidate": 0}
    assert len(made.offers) == 1 and [k["id"] for k in made.kept] == ["rb"]


def test_the_nearest_first_order_does_not_leave_a_fillable_place_empty():
    made = decide(zones({"A": 1, "B": 1}), fleet(car("x", A=50, B=60), car("y", A=70)), [], NOW)
    assert sent(made) == {"x": "B", "y": "A"}


@pytest.mark.parametrize("eta, lead, is_sent", [(570, 0, True), (571, 0, False), (510, 60, True), (511, 60, False)])
def test_only_cars_that_arrive_before_the_slot_after_replying_are_asked(eta, lead, is_sent):
    doc = zones({"A": 1})
    doc["rows"][0]["selected"][0]["cutoff_lead_seconds"] = lead
    assert bool(decide(doc, fleet(car("x", A=eta)), [], NOW).offers) is is_sent


@pytest.mark.parametrize("changed", [
    {"seen": "2024-08-03T11:48:30Z"}, {"state": "BUSY"}, {"seats": 0}, {"seen": "2024-08-03T11:50:01Z"}], ids=["90초 전 위치", "운행 중", "좌석 부족", "미래 위치"])
def test_a_car_that_cannot_go_is_not_asked(changed):
    made = decide(zones({"A": 1}), fleet(car("x", A=10, **changed)), [], NOW)
    assert not made.offers and row(made, "A")["no_candidate"] == 1


def test_a_route_that_enters_from_the_other_side_is_not_used():
    x = car("x", A=10)
    x["routes"]["A"]["approach"] = "in_B"
    assert not decide(zones({"A": 1}), fleet(x), [], NOW).offers


def test_unknown_supply_is_not_zero_supply():
    made = decide(zones({"A": 1}), fleet(), [], NOW)
    assert row(made, "A")["no_candidate"] == 1
    for wrong in ({**fleet(), "drivers": None}, {**fleet(), "snapshot_id": "other"}, {**fleet(), "map_version": "other"}):
        with pytest.raises(PlanningError, match="SUPPLY_UNKNOWN"):
            decide(zones({"A": 1}), wrong, [], NOW)
    with pytest.raises(PlanningError, match="DUPLICATE_OR_MISSING_VEHICLE_ID"):
        decide(zones({"A": 1}), fleet(car("x"), {**car("y"), "vehicle_id": "vx"}), [], NOW)


def test_a_car_in_an_actual_dispatch_loses_its_recommendation():
    made = decide(zones({"A": 1}), fleet(car("x", A=10), car("y", A=20)), [held("x", "A")], NOW, busy={"vx"})
    assert made.closed == [{"id": "rx", "reason": "ACTUAL_DISPATCH"}] and sent(made) == {"y": "A"}


def test_a_lower_target_withdraws_offers_but_keeps_accepted_cars():
    made = decide(zones({"A": 1}), fleet(car("a", A=10), car("b", A=10)), [held("a", "A"), held("b", "A", "OFFERED")], NOW)
    assert made.closed == [{"id": "rb", "reason": "EXCESS"}] and row(made, "A")["secured"] == 1 and not made.kept


def test_an_accepted_car_that_can_no_longer_be_seen_is_replaced_but_not_closed():
    made = decide(zones({"A": 1}), fleet(car("y", A=20)), [held("x", "A")], NOW)
    assert made.unverified == ["rx"] and not made.closed and sent(made) == {"y": "A"}


@pytest.mark.parametrize("state, status, secured", [
    ({"unknown": ["A"]}, "ACCEPTED", 1), ({"has_moved": True}, "ACCEPTED", 1), ({"unknown": ["B"]}, "ACCEPTED", 0), ({}, "ACCEPTED", 0),
    ({"unknown": ["A"], "observed_at": "2024-08-03T11:48:00Z"}, "ACCEPTED", 0), ({"has_moved": True}, "OFFERED", 1)],
    ids=["내비가 답하지 못함", "계산하는 동안 움직임", "다른 지점만 모름", "길이 없음", "위치가 오래됨", "수락 전"])
def test_a_car_keeps_its_place_while_only_its_arrival_time_is_unknown(state, status, secured):
    made = decide(zones({"A": 1}), fleet({**car("x"), **state}, car("y", A=20)), [held("x", "A", status)], NOW)
    assert row(made, "A")["secured" if status == "ACCEPTED" else "pending"] == secured and sent(made) == ({} if secured else {"y": "A"})


@pytest.mark.parametrize("state, secured", [({"unknown": ["A"]}, 1), ({}, 0)])
def test_a_call_pushed_to_this_slot_keeps_the_accepted_car_whose_arrival_time_is_unknown(state, secured):
    doc = zones({"A": 1})
    doc["rows"][0]["selected"][0]["parties"] = [{"id": "c", "size": 1, "source": "WAITING", "pool": False, "is_overdue": True}]
    made = decide(doc, fleet({**car("x"), **state}, car("y", A=20)), [held("x", "A", slot="2024-08-03T11:55:00Z")], NOW)
    assert row(made, "A")["secured"] == secured and len(made.offers) == 1 - secured and not made.moved


def test_an_accepted_car_standing_at_the_place_goes_on_when_its_arrival_time_is_unknown():
    here = {**car("x"), "near": ["A"], "unknown": ["A"]}
    made = decide(zones({"A": 1}), fleet(here, car("y", A=20)), [held("x", "A", slot="2024-08-03T11:45:00Z")], NOW)
    assert [m["id"] for m in made.moved] == ["rx"] and not made.offers and not made.closed


def test_a_car_left_waiting_when_its_slot_ends_covers_the_next_one():
    made = decide(zones({"A": 1}), fleet({**car("x", "WAITING", "A", A=0), "near": ["A"]}), [held("x", "A", slot="2024-08-03T11:45:00Z")], NOW)
    assert made.moved == [{"id": "rx", "slot": SLOT, "need": Need(False, 1)}] and row(made, "A")["secured"] == 1 and not made.offers
    made = decide(zones({"B": 1}), fleet({**car("x", "WAITING", "A", A=0), "near": ["A"]}), [held("x", "A", slot="2024-08-03T11:45:00Z")], NOW)
    assert made.closed == [{"id": "rx", "reason": "WINDOW_END"}]


def test_a_changed_policy_closes_the_recommendation():
    assert decide(zones({"A": 1}), fleet(car("x", A=10)), [held("x", "A", policy_revision=2)], NOW).closed == [{"id": "rx", "reason": "POLICY_CHANGED"}]


def test_a_resting_driver_counts_when_there_but_is_not_asked_again():
    made = decide(zones({"A": 2}), fleet(car("x", "WAITING", "A", A=0), car("y", A=10)), [], NOW, blocked={"x", "sy"})
    assert row(made, "A")["secured"] == 1 and not made.offers


def test_the_earlier_slot_is_filled_first():
    made = decide(zones({"A": 1}, {"B": 1}), fleet(car("x", A=100, B=10)), [], NOW)
    assert sent(made) == {"x": "A"} and row(made, "B", NEXT)["no_candidate"] == 1


def party(size, pool_id=None, source="WAITING", pool=False):
    return {"id": f"{size}-{pool_id}", "size": size, "source": source, "pool_id": pool_id, "pool": pool}


def with_parties(target, *parties, **site):
    doc = zones({"A": target})
    doc["rows"][0]["selected"][0].update(parties=list(parties), **site)
    return doc


def test_a_pair_prefers_the_accepted_car_that_can_arrive_before_the_slot():
    doc = with_parties(1, party(1, "p"), party(2, "p"), pair_savings=1)
    book = [held("x", "A", calls=["1-p"]), held("y", "B", calls=["2-p"])]
    made = decide(doc, fleet(car("x", A=700), car("y", A=300)), book, NOW)
    assert row(made, "A")["secured"] == 1 and made.calls == {"rx": (), "ry": ("1-p", "2-p")}
    assert not made.closed


@pytest.mark.parametrize("linked", [False, True])
def test_a_forecast_seat_matching_one_call_does_not_displace_another_call(linked):
    doc = with_parties(3, call("small"), call("large", size=3), party(1, source="ESTIMATE"))
    book = [held("x", "A", calls=["small"])] if linked else []
    made = decide(doc, fleet(car("x", A=10), car("y", seats=2, A=10)), book, NOW)
    assigned = {o["driver_id"]: o["calls"] for o in made.offers}
    if linked:
        assert "x" not in assigned
        assigned["x"] = made.calls["rx"]
    assert assigned == {"x": ("large",), "y": ("small",)}


def test_only_as_many_large_cars_as_large_parties_are_needed():
    doc = with_parties(3, party(4), party(1), party(1))
    made = decide(doc, fleet(car("x", A=10, seats=3), car("y", A=20, seats=3), car("z", A=30, seats=4)), [], NOW)
    assert sent(made) == {"x": "A", "y": "A", "z": "A"}
    made = decide(doc, fleet(*(car(n, A=10, seats=3) for n in "xyz")), [], NOW)
    assert len(made.offers) == 2 and row(made, "A")["no_candidate"] == 1
    made = decide(doc, fleet(*(car(n, A=10, seats=3) for n in "xyz")), [held(n, "A") for n in "xyz"], NOW)  # 세 대가 와도 4인 일행은 못 탄다
    assert row(made, "A")["secured"] == 2


def test_a_driver_who_turned_pooling_off_does_not_cover_an_agreed_pair():
    doc = with_parties(1, party(1, "p"), party(2, "p"), pair_savings=1)
    x = {**car("x", A=10), "can_pool": False}
    assert not decide(doc, fleet(x), [], NOW).offers and sent(decide(doc, fleet(x, car("y", A=20)), [], NOW)) == {"y": "A"}
    assert sent(decide(with_parties(1, party(3)), fleet(x), [], NOW)) == {"x": "A"}


def test_a_predicted_pair_needs_seats_for_both_parties():
    doc = with_parties(1, party(1, source="ESTIMATE", pool=True), party(2, source="ESTIMATE", pool=True), pair_savings=1)
    assert [bool(decide(doc, fleet(car("x", A=10, seats=n)), [], NOW).offers) for n in (2, 3)] == [False, True]


def test_the_car_of_a_recommendation_closed_now_can_be_chosen_again():
    made = decide(zones({"B": 1}), fleet(car("x", A=10, B=20)), [held("x", "A", "OFFERED")], NOW)
    assert made.closed == [{"id": "rx", "reason": "EXCESS"}] and sent(made) == {"x": "B"}


def test_an_inbound_car_counts_in_the_first_slot_it_can_reach():
    made = decide(zones({"A": 1}, {"A": 1}), fleet(car("x", "INBOUND", "A", A=700)), [], NOW)
    assert row(made, "A")["secured"] == 0 and row(made, "A", NEXT)["secured"] == 1


def test_equally_urgent_places_are_filled_in_the_least_total_time():
    made = decide(zones({"A": 1, "B": 1}), fleet(car("x", A=400, B=50)), [], NOW)
    assert sent(made) == {"x": "B"}


def test_an_accepted_car_that_never_came_is_released_when_its_slot_ends():
    past = held("x", "A", slot="2024-08-03T11:45:00Z")
    assert decide(zones({"A": 1}), fleet(car("x", A=100)), [past], NOW).closed == [{"id": "rx", "reason": "WINDOW_END"}]
    assert decide(zones({"A": 1}), fleet({**car("x", A=10), "near": ["A"]}), [past], NOW).moved == [{"id": "rx", "slot": SLOT, "need": Need(False, 1)}]


@pytest.mark.parametrize("at", ["2024-08-03T11:49:59Z", "2024-08-03T11:52:00Z"])
def test_a_plan_outside_its_lifetime_is_refused(at):
    with pytest.raises(PlanningError, match="STALE_PLAN"):
        decide(zones({"A": 1}), fleet(), [], at)


def test_an_accepted_car_gives_way_inside_its_place_so_that_every_party_rides():
    doc = with_parties(2, party(1, "p"), party(2, "p"), party(4), confirmed_pairs=1, pair_savings=1)
    for book in ([held("big", "A")], [held("big", "A"), held("small", "A", "OFFERED")]):
        made = decide(doc, fleet(car("big", A=10), car("small", A=20, seats=3)), book, NOW)
        assert not made.closed and row(made, "A")["no_candidate"] == 0 and len(made.offers) == 2 - len(book)


def test_a_party_nobody_can_carry_does_not_lower_the_turn_of_the_rest():
    doc = zones({"A": 2, "B": 2})
    a, b = doc["rows"][0]["selected"]
    a["parties"], b["parties"] = [party(4), party(1)], [party(2), {**party(1), "id": "other"}]
    assert sent(decide(doc, fleet(car("x", A=10, B=500, seats=3)), [], NOW)) == {"x": "A"}


def test_a_predicted_pair_needs_the_seats_and_the_driver_it_was_counted_with():
    two = [party(2, source="ESTIMATE", pool=True), {**party(2, source="ESTIMATE", pool=True), "id": "other"}]
    doc = with_parties(1, *two, pair_savings=1, max_pool_seats=4)
    for changed, is_sent in (({}, True), ({"seats": 3}, False), ({"can_pool": False}, False)):
        assert bool(decide(doc, fleet({**car("x", A=10), **changed}), [], NOW).offers) is is_sent


def test_cars_still_waiting_are_spread_over_the_slots_that_need_them():
    early = "2024-08-03T11:45:00Z"
    cars = [{**car(n, A=0), "near": ["A"]} for n in "xyz"]
    made = decide(zones({"A": 1}, {"A": 1}), fleet(*cars), [held(n, "A", slot=early) for n in "xyz"], NOW)
    assert sorted(m["slot"] for m in made.moved) == [SLOT, NEXT] and [c["reason"] for c in made.closed] == ["WINDOW_END"]
    assert row(made, "A")["secured"] == row(made, "A", NEXT)["secured"] == 1 and not made.offers


def test_a_goal_in_a_closed_zone_is_refused():
    doc = zones({"A": 1})
    doc["rows"][0]["selected"][0]["candidate_id"], doc["closed"] = "curb@10", ["A"]
    with pytest.raises(PlanningError, match="TARGET"):
        decide(doc, fleet(car("x", A=10)), [], NOW)


def test_a_large_fleet_is_decided_quickly():
    rnd = random.Random(1)
    places = [f"P{n}" for n in range(8)]
    doc = zones({k: 8 for k in places}, {k: 8 for k in places})
    for r in doc["rows"]:
        for n, site in enumerate(r["selected"]):
            site["parties"] = [{**party(rnd.randint(1, 4)), "id": f"{r['start']}-{n}-{m}"} for m in range(8)]
    cars = [car(f"{n}", seats=rnd.choice((3, 4)), **{k: rnd.randint(60, 550) for k in places}) for n in range(500)]
    began = time.perf_counter()
    made = decide(doc, fleet(*cars), [], NOW)
    assert len(made.offers) == 128 and time.perf_counter() - began < 1.5


def brute_force(rooms, costs, fixed, counts):
    """(앉힌 기존 차, 채운 자리, 지점별 대수를 고르게 채운 정도, counts대로 채울 때의 가장 작은 비용)"""
    cars, best, cheapest = sorted({v for c in costs.values() for v in c}), (0, 0, ()), None
    for pick in itertools.product([None, *rooms], repeat=len(cars)):
        held = {v: n for v, n in zip(cars, pick) if n}
        if all(c <= rooms[n] for n, c in Counter(held.values()).items()) and all(v in costs[n] for v, n in held.items()):
            places = Counter(k for k, _ in held.values())
            best = max(best, (sum(v in held for v in fixed), len(held), evenness(places)))
            if places == counts and sum(v in held for v in fixed) == len([v for v in fixed if v in cars]):
                spent = sum(costs[n][v] for v, n in held.items())
                cheapest = spent if cheapest is None else min(cheapest, spent)
    return *best, cheapest


def evenness(places):
    return tuple(sum(c > n for c in places.values()) for n in range(max(places.values(), default=0)))


@pytest.mark.parametrize("fixed_count", [0, 2])
def test_the_assignment_matches_an_exhaustive_search(fixed_count):
    rnd = random.Random(fixed_count)
    for _ in range(300):
        rooms = {(k, need): rnd.randint(1, 2) for k in "AB"[:rnd.randint(1, 2)] for need in range(rnd.randint(1, 2))}
        cars = [str(n) for n in range(rnd.randint(1, 5))]
        fixed = set(cars[:fixed_count])
        costs = {n: {v: 0 if v in fixed else rnd.randint(1, 20) for v in cars if rnd.random() < .6} for n in rooms}
        plan = Assignment(rooms)
        for v in sorted(fixed):
            plan.settle(v, [n for n in rooms if v in costs[n]])
        seated = sum(v in plan.held for v in fixed)
        plan.fill({n: {v: c for v, c in costs[n].items() if v not in fixed} for n in rooms}, lambda key, count: (count,))
        assert all(v in costs[n] for v, n in plan.held.items()) and all(c <= rooms[n] for n, c in Counter(plan.held.values()).items())
        counts = Counter(k for k, _ in plan.held.values())
        most_seated, most, even, cheapest = brute_force(rooms, costs, fixed, counts)
        assert (sum(v in plan.held for v in fixed), seated, len(plan.held)) == (most_seated, most_seated, most)
        assert fixed or evenness(counts) == even
        assert cheapest is None or sum(costs[n][v] for v, n in plan.held.items()) == cheapest


def test_waiting_cars_fill_the_earlier_slot_before_the_next_one():
    """3인승이 1인 자리를 먼저 차지해도, 옮겨 앉혀 2인승까지 첫 구간에 넣는다."""
    doc = zones({"A": 2}, {"A": 1})
    for r, sizes in zip(doc["rows"], ((1, 3), (1,))):
        r["selected"][0]["parties"] = [{"id": f"{r['start']}-{n}", "size": n, "source": "WAITING", "pool": False} for n in sizes]
    cars = [{**car("a", "WAITING", "A", A=0, seats=3), "near": ["A"]}, {**car("b", "WAITING", "A", A=0, seats=2), "near": ["A"]}]
    past = [held(n, "A", slot="2024-08-03T11:45:00Z") for n in "ab"]
    made = decide(doc, fleet(*cars), past, NOW)
    assert (row(made, "A")["secured"], row(made, "A", NEXT)["secured"]) == (2, 0) and {m["slot"] for m in made.moved} == {SLOT}


def test_a_closed_dispatch_zone_cannot_have_a_target():
    doc = zones({"A": 1})
    doc["rows"][0]["selected"][0]["dispatch_zone_id"] = "Z"
    doc["closed"] = ["Z"]
    with pytest.raises(PlanningError, match="TARGET"):
        decide(doc, fleet(car("x", A=10)), [], NOW)


@pytest.mark.parametrize("linked, secured", [(0, 0), (1, 1), (3, 2)])
def test_cars_already_coming_for_an_earlier_slot_take_only_their_calls(linked, secured):
    doc = with_calls(zones({"A": 3}), *(call(str(n)) for n in range(3)))
    book = [held(v, "A", slot=EARLY, calls=[str(n) if n < linked else f"other-{n}"]) for n, v in enumerate("ab")]
    made = decide(doc, fleet(car("a", A=100), car("b", A=100)), book, NOW)
    assert row(made, "A")["secured"] == secured and not made.moved and len(made.unverified) == 2 - secured and not made.closed


def test_an_early_offer_that_has_to_be_withdrawn_is_not_also_reported_as_unverified():
    doc = zones({"A": 1})
    doc["rows"][0]["selected"][0]["parties"] = [{"id": "c", "size": 1, "source": "WAITING", "pool": False, "is_overdue": True}]
    made = decide(doc, fleet(car("a", "INBOUND", "A", A=100)), [held("a", "A", "OFFERED", slot="2024-08-03T11:55:00Z")], NOW)
    assert made.closed == [{"id": "ra", "reason": "RECHECK"}] and not made.unverified


def test_an_early_offer_without_room_in_this_plan_is_left_alone():
    """와 있는 차가 자리를 채웠어도, 앞 구간의 일행에게 보낸 제안을 거두지 않는다."""
    doc = zones({"A": 2})
    doc["rows"][0]["selected"][0]["parties"] = [{"id": n, "size": 1, "source": "WAITING", "pool": False, "is_overdue": True} for n in range(2)]
    book = [held("a", "A", slot="2024-08-03T11:55:00Z"), held("b", "A", "OFFERED", slot="2024-08-03T11:55:00Z")]
    made = decide(doc, fleet(car("a", A=100), car("b", A=100), car("x", "WAITING", "A", A=0)), book, NOW)
    assert row(made, "A")["secured"] == 2 and made.unverified == ["rb"] and not made.closed and not made.kept


EARLY = "2024-08-03T11:55:00Z"
ABILITY = {"seats": 4, "can_pool": True, "taxi_type": "MEDIUM"}


def call(name, is_overdue=True, **changed):
    return {"id": name, "size": 1, "source": "WAITING", "pool": False, "is_overdue": is_overdue, **changed}


def with_calls(doc, *calls, slot=0):
    doc["rows"][slot]["selected"][0]["parties"] = list(calls)
    return doc


@pytest.mark.parametrize("place, slot", [("B", SLOT), ("A", NEXT)])
def test_the_car_following_a_call_gets_the_other_call_before_a_lower_id(place, slot):
    doc = with_parties(3, call("small"), call("two", size=2), party(2, source="ESTIMATE"))
    book = [held("x", "A"), held("y", "A", "OFFERED"), held("z", place, slot=slot, calls=["small"])]
    made = decide(doc, fleet(car("x", A=10), car("y", seats=1, A=10), car("z", A=10)), book, NOW)
    assert made.calls["rz"] == ("two",) and made.calls["ry"] == ("small",)


def test_a_new_car_cannot_push_a_following_car_to_a_forecast_seat():
    doc = with_parties(2, call("small"), party(4, source="ESTIMATE"))
    made = decide(doc, fleet(car("x", A=10), car("y", seats=1, A=10)), [held("x", "B", calls=["small"])], NOW)
    assert not made.offers and made.calls["rx"] == ("small",)


@pytest.mark.parametrize("seats", [1, 2])
def test_a_pending_car_must_leave_a_real_call_for_the_following_car(seats):
    doc = with_parties(2, call("one"), party(2, source="ESTIMATE"))
    book = [held("x", "B", calls=["one"]), held("y", "A", "OFFERED")]
    cars = fleet(car("x", seats=4, A=50), car("y", seats=seats, A=50))
    for turn in range(2):
        made = decide(doc, cars, book, NOW)
        assert made.calls["rx"] == ("one",) and not made.offers
        assert made.closed == ([{"id": "ry", "reason": "EXCESS"}] if seats == 1 and turn == 0 else [])
        assert [o["id"] for o in made.kept] == (["ry"] if seats == 2 else [])
        assert row(made, "A")["secured"] == 1 and row(made, "A")["pending"] == int(seats == 2)
        book = [dict(o, calls=made.calls.get(o["id"], ())) for o in book if o["id"] not in {c["id"] for c in made.closed}]


def test_a_car_holding_a_different_slot_leaves_real_calls_for_new_cars():
    doc = with_calls(zones({"A": 3}, {"A": 1}), call("one"), call("two", size=2), party(1, source="ESTIMATE"))
    with_calls(doc, call("later", size=2), slot=1)
    book = [held("a", "A", slot=NEXT, calls=["later"]), held("d", "A", slot=NEXT)]
    cars = fleet(car("a", A=50), car("b", A=50, seats=2), car("c", A=50, seats=1), car("d", A=50))
    made = decide(doc, cars, book, NOW)
    assert made.calls == {"ra": ("later",)}
    assert {o["driver_id"]: o["calls"] for o in made.offers} == {"b": ("two",), "c": ("one",)}


def test_exchanging_forecast_seats_does_not_cost_a_saved_link_at_another_place():
    doc = with_calls(zones({"A": 2, "B": 2}), call("small"), call("big", size=2))
    doc["rows"][0]["selected"][1]["parties"] = [party(1, source="ESTIMATE"), party(2, source="ESTIMATE")]
    book = [held("x", "A", calls=["small"]), held("y", "B")]
    cars = fleet(car("x", A=50), car("y", B=50), car("a", seats=2, A=50, B=50), car("b", seats=1, A=50, B=50))
    made = decide(doc, cars, book, NOW)
    assert made.calls["rx"] == ("small",)
    assert sent(made) == {"a": "A", "b": "B"}


def test_a_new_offer_does_not_follow_the_cars_closed_recommendation():
    doc = with_parties(2, call("one"), party(1, source="ESTIMATE"))
    book = [held("x", "A", calls=["one"]), held("y", "B", slot="2024-08-03T11:45:00Z")]
    made = decide(doc, fleet(car("x", A=50), car("y", A=50)), book, NOW)
    assert made.closed == [{"id": "ry", "reason": "WINDOW_END"}]
    assert made.calls["rx"] == ("one",)
    assert sent(made) == {"y": "A"} and not made.offers[0]["calls"]


def test_settled_cars_get_the_best_local_seats(monkeypatch):
    """미응답 차를 넣기 전후와 새 차까지 넣은 뒤의 최적 배치를 각각 완전 탐색으로 확인한다."""
    rnd = random.Random(547)
    rearrange = supply._rearrange

    def check(plan, claims, *, final=False):
        before = dict(plan.held)
        if final and not mixed:
            assert before == stages[-1][0]
        allowed = {n: set(cars) for n, cars in plan.costs.items()}
        rearrange(plan, claims, final=final)
        assert plan.held.keys() == before.keys()
        assert all(v in allowed[node] for v, node in plan.held.items())

        def score(nodes):
            followed = real = own = 0
            for v, node in zip(before, nodes):
                offer = claims.offers.get(v)
                if node[1][1] or v in claims.waiting and v not in claims.own and offer["slot"] != SLOT:
                    continue
                real += 1
                if not offer:
                    continue
                followed += offer["status"] == "ACCEPTED" and (offer["candidate_id"] != "A" or offer["slot"] != SLOT)
                if v in claims.own and claims.own[v].node == node:
                    own += len(set(offer["calls"]).intersection(claims.own[v].calls))
            return (followed, real, own) if final else (followed, own, real)

        assert score([plan.held[v] for v in before]) == max(
            score(nodes) for nodes in itertools.permutations(rooms, len(before)) if all(v in allowed[n] for v, n in zip(before, nodes)))
        stages.append((dict(plan.held), claims, plan))

    monkeypatch.setattr(supply, "_rearrange", check)
    for case in range(500):
        target = rnd.randint(2, 5)
        pairs = int(case >= 400)
        parties = [call(str(i), size=rnd.randint(1, 4), source=rnd.choice(("ESTIMATE", "WAITING"))) for i in range(target - pairs)]
        calls = [p["id"] for p in parties if p["source"] == "WAITING"]
        drivers, book = [], []
        if pairs:
            parties.extend([call("x", pool_id="p"), call("y", size=rnd.randint(1, 2), pool_id="p")])
            drivers.append(car("pair", seats=rnd.randint(3, 4), A=30))
            book.append(held("pair", "A", calls=["x", "y"]))
        doc = with_parties(target, *parties, pair_savings=pairs)
        for name in "abcd"[:rnd.randint(1, 4)]:
            drivers.append(car(name, seats=rnd.randint(1, 4), A=30))
            link = [calls.pop()] if calls and rnd.randrange(2) else []
            book.append(held(name, rnd.choice(("A", "B")) if link else "A", rnd.choice(("ACCEPTED", "OFFERED")),
                             slot=rnd.choice((SLOT, NEXT)), calls=link))
        mixed = case >= 200
        if mixed:
            drivers.extend([car("early", A=30), car("new", seats=rnd.randint(1, 4), A=30)])
            book.append(held("early", "A", slot=EARLY, calls=[]))
            for party in parties:
                party["is_overdue"] = bool(rnd.randrange(2))
        stages = []
        rooms = [seat.node for seat in supply.read_needs((SLOT, "A"), doc["rows"][0]["selected"][0])]
        capacity = {d["vehicle_id"]: d["seats"] for d in drivers}
        made = decide(doc, fleet(*drivers), book, NOW, blocked=capacity.keys() - {"vnew"})
        final, claims, plan = stages[-1]
        pending = claims.pending
        assert len(stages) == (3 if pending else 2)
        accepted, settled = stages[0][0], stages[-2][0]
        assert plan.held == final and settled.keys() == final.keys() - {o["vehicle_id"] for o in made.offers}
        if not mixed:
            assert not made.offers
        assert accepted.keys() == settled.keys() - pending.keys()
        protected = {o["vehicle_id"] for o in book if (o["calls"] or o["vehicle_id"] in claims.own)
                     and (o["candidate_id"] != "A" or o["slot"] != SLOT)
                     and o["vehicle_id"] in accepted and not accepted[o["vehicle_id"]][1][1]}
        assert all(not settled[v][1][1] and not final[v][1][1] for v in protected)
        for v in pending.keys() - settled.keys():
            assert not any(all(capacity[car_id] >= need.seats and not (forecast and car_id in protected)
                               for car_id, (_, (need, forecast)) in zip([*settled, v], nodes))
                           for nodes in itertools.permutations(rooms, len(settled) + 1))


def test_a_pushed_call_is_kept_for_the_car_that_can_carry_it():
    """앞 구간의 예측으로 부른 중형이 밀려 온 모범 호출의 자리를 먼저 차지하지 않는다."""
    doc = with_calls(zones({"A": 1}), call("c", taxi_type="DELUXE"))
    cars = [car("a", A=20), {**car("b"), "taxi_type": "DELUXE", "unknown": ["A"]}, {**car("y", A=20), "taxi_type": "DELUXE"}]
    made = decide(doc, fleet(*cars), [held("a", "A", slot=EARLY), held("b", "A", slot=EARLY, taxi_type="DELUXE")], NOW)
    assert row(made, "A")["secured"] == 1 and made.unverified == ["ra"] and not made.offers


@pytest.mark.parametrize("state", ["내비가 답하지 못함", "위치가 끊김"])
def test_an_early_offer_still_open_keeps_the_pushed_call(state):
    is_lost = state == "위치가 끊김"
    cars = [car("y", A=20)] if is_lost else [{**car("x"), "unknown": ["A"]}, car("y", A=20)]
    supply = {**fleet(*cars), "lost": ["sx"] if is_lost else []}
    made = decide(with_calls(zones({"A": 1}), call("c")), supply, [held("x", "A", "OFFERED", slot=EARLY)], NOW)
    assert row(made, "A")["pending"] == 1 and [k["id"] for k in made.kept] == ["rx"] and not made.offers and not made.closed


@pytest.mark.parametrize("slot, parties, is_sent", [(SLOT, (), False), (EARLY, [call("c")], False), (EARLY, (), True)], ids=["이 구간", "밀려 온 호출", "앞 구간의 일행"])
def test_an_accepted_car_answering_a_dispatch_request_keeps_its_place(slot, parties, is_sent):
    """답하는 중인 차는 확보로 세지 않아도 그 자리에 다른 차를 부르지 않는다. 앞 구간의 일행만 태울 차는 이 계획의 자리를 막지 않는다."""
    made = decide(with_calls(zones({"A": 1}), *parties), {**fleet(car("y", A=20)), "uncounted": {"sx": ABILITY}}, [held("x", "A", slot=slot)], NOW)
    assert row(made, "A") == {"target": 1, "secured": 0, "pending": int(is_sent), "unsecured": 1, "no_candidate": 0}
    assert made.unverified == ["rx"] and bool(made.offers) is is_sent and not made.moved and not made.closed


def test_a_call_moved_to_the_earlier_slot_keeps_its_accepted_car():
    made = decide(zones({"A": 1}), fleet(car("x", A=100), car("y", A=20)), [held("x", "A", slot=NEXT)], NOW)
    assert not made.offers and not made.closed and not made.moved


def test_a_surplus_accepted_car_covers_the_other_slot_of_its_place():
    book = [held("a", "A", slot=NEXT), held("b", "A", slot=NEXT)]
    made = decide(zones({"A": 1}, {"A": 1}), fleet(car("a", A=100), car("b", A=100), car("y", A=20)), book, NOW)
    assert row(made, "A", NEXT)["secured"] == 1 and not made.offers
    made = decide(zones({"A": 1, "B": 1}), fleet(car("a", A=100, B=100), car("y", A=20, B=20)), book[:1], NOW)
    assert sent(made) == {"y": "B"}


@pytest.mark.parametrize("eta, is_sent", [(899, False), (900, True)])
def test_a_late_accepted_car_is_waited_for_until_its_slot_ends(eta, is_sent):
    made = decide(zones({"A": 1}), fleet(car("x", A=eta), car("y", A=20)), [held("x", "A")], NOW)
    assert row(made, "A")["secured"] == 0 and made.unverified == ["rx"] and bool(made.offers) is is_sent


@pytest.mark.parametrize("seats, is_sent", [(3, False), (1, True)])
def test_a_car_answering_a_request_is_matched_by_its_real_seats(seats, is_sent):
    """추천할 때의 일행이 아니라 차의 좌석으로 본다. 그사이 맡을 일행이 바뀌었을 수 있다."""
    doc = with_calls(zones({"A": 1}), call("c", is_overdue=False, size=2))
    supply = {**fleet(car("y", A=20)), "uncounted": {"sx": {**ABILITY, "seats": seats}}}
    assert bool(decide(doc, supply, [held("x", "A")], NOW).offers) is is_sent
