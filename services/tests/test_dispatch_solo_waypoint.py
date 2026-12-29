"""일반 즉시 단독의 경유지 한 곳 (#370). 승차 → 경유 → 하차. DB 없이 돈다."""
from datetime import datetime, timedelta, timezone

import pytest

from dispatch.solo_waypoint import plan, queries, route, stale

NOW = datetime(2026, 12, 29, 4, 0, tzinfo=timezone.utc)
VIA, HOME = {"lat": 37.51, "lng": 127.06}, {"lat": 37.50, "lng": 127.03}
PICKUPS = [{"pickup_point_id": "PP-1", "lat": 37.515, "lng": 127.073}, {"pickup_point_id": "PP-2", "lat": 37.516, "lng": 127.074}]


def call(**changed):
    return {"call_id": "C1", "status": "REQUESTED", "mode": "SOLO", "scheduled_at": None, "version": 1, "route_version": 1,
            "dispatch_generation": 0, "taxi_type": "MEDIUM", "headcount": 2, "wait_limit_at": NOW + timedelta(minutes=10),
            "rep_id": "P1", "via": VIA, "dropoff": HOME} | changed


def answers(made, **by_leg):
    """질의마다 답 하나. by_leg = {"PP1_VIA": {...}}로 일부를 바꾼다."""
    found = []
    for n, q in enumerate(made, 1):
        key = f"{q['from']}_{q['to']}".replace("-", "")
        found.append({"from": q["from"], "to": q["to"], "status": "OK", "duration_seconds": 100 * n, "distance_m": 1000 * n,
                      "route_cost_version": "MAP-1", "valid_until": NOW + timedelta(minutes=1)} | by_leg.get(key, {}))
    return found


def ready(**changed):
    c = call(**changed)
    return c, route(c, PICKUPS, answers(queries(c, PICKUPS)), "MAP-1", NOW)


def test_each_pickup_asks_to_the_waypoint_and_the_waypoint_to_the_dropoff():
    made = queries(call(), PICKUPS)
    assert [(q["from"], q["to"]) for q in made] == [("PP-1", "VIA"), ("PP-2", "VIA"), ("VIA", "STOP-1")]
    assert made[0]["destination"] == VIA and made[2]["origin"] == VIA and made[2]["destination"] == HOME


def test_waypoint_route_keeps_the_order_and_adds_no_rider_or_seat():
    c, found = ready()
    assert (found["outcome"], sorted(found["routes"])) == ("READY", ["PP-1", "PP-2"])
    made = plan(c, found, "PP-2", NOW + timedelta(minutes=2))
    assert made["stops"] == [{"sequence": 1, "stop_id": "STOP-1", "alight": ["P1"], "eta": "2026-12-29T04:10:20Z"}]
    assert [(x["from"], x["to"], x["duration_seconds"], x["on_board"]) for x in made["legs"]] == [
        ("PP-2", "VIA", 200, ["P1"]), ("VIA", "STOP-1", 300, ["P1"])]
    assert made["passenger_times"] == [{"participant_id": "P1", "solo_seconds": 500, "pooled_seconds": 500, "detour_seconds": 0}]


@pytest.mark.parametrize("changed, reason", [
    ({"mode": "EXTERNAL_POOL"}, "NOT_SOLO"), ({"mode": "PARTY_ONLY"}, "NOT_SOLO"), ({"scheduled_at": NOW}, "RESERVATION"),
    ({"status": "CANCELED"}, "NOT_REQUESTED"), ({"taxi_type": "DELUXE"}, "UNSUPPORTED_VEHICLE"), ({"via": None}, "NO_WAYPOINT")])
def test_only_the_immediate_general_solo_call_with_a_waypoint_is_taken(changed, reason):
    c = call(**changed)
    assert route(c, PICKUPS, [], "MAP-1", NOW) == {"outcome": "EXCLUDED", "reason": reason}


def test_pickup_with_one_missing_leg_is_dropped_and_never_goes_direct():
    c = call()
    made = queries(c, PICKUPS)
    none = {"status": "NO_ROUTE", "duration_seconds": None, "distance_m": None}
    found = route(c, PICKUPS, answers(made, PP1_VIA=none), "MAP-1", NOW)
    assert sorted(found["routes"]) == ["PP-2"]
    assert route(c, PICKUPS, answers(made, VIA_STOP1=none), "MAP-1", NOW) == {"outcome": "EMPTY", "reason": "NO_ROUTE"}
    with pytest.raises(KeyError):
        plan(c, found, "PP-1", NOW)


@pytest.mark.parametrize("change, reason", [
    ({"VIA_STOP1": {"route_cost_version": "MAP-2"}}, "COST_MIXED_VERSION"), ({"VIA_STOP1": {"valid_until": NOW}}, "COST_STALE"),
    ({"PP1_VIA": {"status": "ERROR"}}, "COST_MISSING")])
def test_unusable_cost_holds_the_call(change, reason):
    c = call()
    assert route(c, PICKUPS, answers(queries(c, PICKUPS), **change), "MAP-1", NOW) == {"outcome": "HOLD", "reason": reason}


def test_missing_answer_or_other_current_version_holds_the_call():
    c = call()
    made = queries(c, PICKUPS)
    assert route(c, PICKUPS, answers(made)[:-1], "MAP-1", NOW)["reason"] == "COST_MISSING"
    assert route(c, PICKUPS, answers(made), "MAP-2", NOW)["reason"] == "COST_VERSION_MISMATCH"
    assert route(c, PICKUPS, None, "MAP-1", NOW)["reason"] == "COST_INVALID"


@pytest.mark.parametrize("changed, cost, now, reason", [
    ({}, "MAP-1", NOW, None),
    ({"status": "CANCELED"}, "MAP-1", NOW, "CALL_CHANGED"),
    ({"version": 2}, "MAP-1", NOW, "CALL_CHANGED"),
    ({"dispatch_generation": 1}, "MAP-1", NOW, "CALL_CHANGED"),
    ({"route_version": 2}, "MAP-1", NOW, "CALL_CHANGED"),
    ({"via": None}, "MAP-1", NOW, "ROUTE_CHANGED"),
    ({"via": {"lat": 37.52, "lng": 127.06}}, "MAP-1", NOW, "ROUTE_CHANGED"),
    ({"dropoff": VIA}, "MAP-1", NOW, "ROUTE_CHANGED"),
    ({}, "MAP-2", NOW, "COST_VERSION_MISMATCH"),
    ({}, "MAP-1", NOW + timedelta(minutes=1), "COST_STALE"),
    ({"wait_limit_at": NOW}, "MAP-1", NOW, "WAIT_EXPIRED")])
def test_old_conditions_are_not_used(changed, cost, now, reason):
    _, found = ready()
    assert stale(found["basis"], call(**changed), cost, now) == reason


@pytest.mark.parametrize("place", ["via", "dropoff"])
def test_coordinates_changed_in_place_are_noticed(place):
    c = call(via=dict(VIA), dropoff=dict(HOME))
    found = route(c, PICKUPS, answers(queries(c, PICKUPS)), "MAP-1", NOW)
    c[place]["lat"] += 0.001
    assert stale(found["basis"], c, "MAP-1", NOW) == "ROUTE_CHANGED"


@pytest.mark.parametrize("changed", [{"mode": "EXTERNAL_POOL"}, {"mode": "PARTY_ONLY"}, {"taxi_type": "DELUXE"}, {"scheduled_at": NOW}])
def test_call_that_stopped_being_an_immediate_general_solo_is_not_used(changed):
    _, found = ready()
    assert stale(found["basis"], call(**changed), "MAP-1", NOW) == "CALL_CHANGED"
