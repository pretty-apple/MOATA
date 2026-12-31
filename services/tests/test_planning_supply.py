"""목표에서 확보와 제안을 빼고 남은 만큼만 추천하는지, 배분이 채울 수 있는 자리를 비우지 않는지."""
import itertools
import random
from collections import Counter

import pytest
from planning_world import kit

from planning.contract import PlanningError
from planning.supply.assignment import assign
from planning.supply.decide import decide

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


def car(name, state="IDLE", at=None, start=SLOT, seen=NOW, seats=4, **etas):
    return {"driver_id": name, "vehicle_id": f"v{name}", "shift_id": f"s{name}", "state": state, "seats": seats, "observed_at": seen, "received_at": seen,
            "candidate_id": at, "start": start, "routes": {k: {"approach": f"in_{k}", "eta_sec": n, "distance_m": n * 5} for k, n in etas.items()}}


def fleet(*cars):
    return {"map_version": "jamsil-demo-1", "snapshot_id": "base", "drivers": list(cars)}


def held(name, place, status="ACCEPTED", slot=SLOT, **changed):
    return {"id": f"r{name}", "driver_id": name, "vehicle_id": f"v{name}", "shift_id": f"s{name}", "candidate_id": place, "zone": place, "slot": slot,
            "status": status, "policy_revision": 1, **changed}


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


def test_a_car_left_waiting_when_its_slot_ends_covers_the_next_one():
    made = decide(zones({"A": 1}), fleet(car("x", "WAITING", "A", A=0)), [held("x", "A", slot="2024-08-03T11:45:00Z")], NOW)
    assert made.moved == [{"id": "rx", "slot": SLOT}] and row(made, "A")["secured"] == 1 and not made.offers
    made = decide(zones({"B": 1}), fleet(car("x", "WAITING", "A", A=0)), [held("x", "A", slot="2024-08-03T11:45:00Z")], NOW)
    assert made.closed == [{"id": "rx", "reason": "WINDOW_END"}]


def test_a_changed_policy_closes_the_recommendation():
    assert decide(zones({"A": 1}), fleet(car("x", A=10)), [held("x", "A", policy_revision=2)], NOW).closed == [{"id": "rx", "reason": "POLICY_CHANGED"}]


def test_a_resting_driver_counts_when_there_but_is_not_asked_again():
    made = decide(zones({"A": 2}), fleet(car("x", "WAITING", "A", A=0), car("y", A=10)), [], NOW, blocked={"x", "sy"})
    assert row(made, "A")["secured"] == 1 and not made.offers


def test_the_earlier_slot_is_filled_first():
    made = decide(zones({"A": 1}, {"B": 1}), fleet(car("x", A=100, B=10)), [], NOW)
    assert sent(made) == {"x": "A"} and row(made, "B", NEXT)["no_candidate"] == 1


@pytest.mark.parametrize("at", ["2024-08-03T11:49:59Z", "2024-08-03T11:52:00Z"])
def test_a_plan_outside_its_lifetime_is_refused(at):
    with pytest.raises(PlanningError, match="STALE_PLAN"):
        decide(zones({"A": 1}), fleet(), [], at)


def brute_force(needs, costs):
    """자리의 우선순위대로 최대한 채우고, 그중 시간이 가장 짧은 배분을 모두 세어 찾는다."""
    cars, best = sorted({v for c in costs.values() for v in c}), None
    for pick in itertools.product([None, *cars], repeat=len(needs)):
        used = [p for p in pick if p]
        if len(set(used)) != len(used) or any(p and p not in costs[n] for n, p in zip(needs, pick)):
            continue
        score = tuple(p is None for p in pick), sum(costs[n][p] for n, p in zip(needs, pick) if p)
        best = score if best is None else min(best, score)
    return best


def test_the_assignment_matches_an_exhaustive_search():
    rnd = random.Random(1)
    for _ in range(300):
        places, cars = range(rnd.randint(1, 3)), range(rnd.randint(1, 5))
        costs = {p: {v: rnd.randint(1, 20) for v in map(str, cars) if rnd.random() < .55} for p in places}
        needs = [rnd.choice(places) for _ in range(rnd.randint(1, 4))]
        missed, seconds = brute_force(needs, costs)
        found = assign(needs, costs)
        assert Counter(found.values()) == Counter(n for n, is_missed in zip(needs, missed) if not is_missed)
        assert sum(costs[p][v] for v, p in found.items()) == seconds
