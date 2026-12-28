"""승차 후보와 경로 비용 변환. DB·지도 없이 합성 자료로만 돈다."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from dispatch import planning

NOW = datetime(2026, 12, 24, 13, 4, tzinfo=timezone.utc)


def at(seconds):
    return NOW + timedelta(seconds=seconds)


def z(seconds):
    return at(seconds).strftime("%Y-%m-%dT%H:%M:%SZ")


def point(name="P1", **changes):
    return {"zone_id": "A", "pickup_point_id": name, "stop_seconds": 60, "cutoff_lead_seconds": 0,
            "open": [(at(0), at(1200))], "blocked": [], "bays": [[(at(0), at(1800))]], **changes}


CALL = {"call_id": "C1", "ready_at": at(0), "walk_limit_seconds": 480}


def places(points, walk=240, calls=(CALL,), walks=None):
    walks = {(c["call_id"], p["pickup_point_id"]): walk for c in calls for p in points} if walks is None else walks
    return planning.pickup_places(list(calls), points, walks, NOW)


def window(points, **kw):
    found = places(points, **kw)["C1"]
    if not found:
        return None
    return (found[0]["boarding_window"]["from"], found[0]["boarding_window"]["until"])


def test_place_shape_and_inputs_are_not_changed():
    points, call = [point()], dict(CALL)
    before = deepcopy((points, call))
    out = places(points, calls=[call])
    assert out == {"C1": [{"zone_id": "A", "pickup_point_id": "P1", "walk_seconds": 240,
                           "boarding_window": {"from": z(240), "until": z(1201)}}]}
    assert (points, call) == before


@pytest.mark.parametrize("walk, is_kept", [(479, True), (480, True), (481, False)])
def test_walk_limit(walk, is_kept):
    assert bool(places([point()], walk=walk)["C1"]) is is_kept


@pytest.mark.parametrize("changes, expected", [
    ({"open": [(at(0), at(240))]}, (240, 240)),  # 도착과 같은 승차는 된다
    ({"open": [(at(0), at(239))]}, None),
    ({"open": []}, None),
    ({"cutoff_lead_seconds": 600}, (601, 1200)),  # 확보 마감이 지금보다 뒤여야 한다
    ({"blocked": [(at(0), at(500))]}, (500, 1200)),
    ({"blocked": [(at(300), at(500))]}, (240, 240)),  # 정차가 통제 시작과 맞닿는 것은 된다
    ({"blocked": [(at(299), at(500))]}, (500, 1200)),
    ({"blocked": [(at(0), None)]}, None),
    ({"bays": []}, None),
    ({"bays": [[(at(0), at(299))]]}, None),
    ({"bays": [[(at(0), at(300))]]}, (240, 240)),
    ({"bays": [[(at(0), at(100))], [(at(600), at(900))]]}, (600, 840)),
])
def test_window_is_the_first_usable_piece(changes, expected):
    assert window([point(**changes)]) == (expected and (z(expected[0]), z(expected[1] + 1)))  # 끝은 배타


def test_fractions_never_widen_the_window():
    half = timedelta(milliseconds=500)
    assert window([point(open=[(at(300) + half, at(900) + half)])]) == (z(301), z(901))


@pytest.mark.parametrize("walks", [{}, {("C1", "P1"): None}, {("C1", "P1"): -1}, {("C1", "P1"): True}])
def test_missing_walk_holds_the_job(walks):
    with pytest.raises(planning.MissingSource):
        places([point()], walks=walks)


@pytest.mark.parametrize("key", ["stop_seconds", "cutoff_lead_seconds", "open", "blocked", "bays"])
def test_missing_policy_holds_the_job(key):
    broken = point()
    del broken[key]
    with pytest.raises(planning.MissingSource):
        places([broken])


def test_first_whole_second_after_a_fractional_now():
    points = [point(open=[(at(0), at(1))])]
    out = planning.pickup_places([CALL], points, {("C1", "P1"): 0}, at(0.5))
    assert out["C1"][0]["boarding_window"] == {"from": z(1), "until": z(2)}


@pytest.mark.parametrize("changes", [{"stop_seconds": 0}, {"open": None}, {"blocked": None}, {"bays": None}])
def test_unusable_policy_holds_the_job(changes):
    with pytest.raises(planning.MissingSource):
        places([point(**changes)])


def test_split_by_stop_seconds():
    points = [point("P1"), point("P2", stop_seconds=90)]
    out = planning.split_by_stop(places(points), points)
    assert {k: [p["pickup_point_id"] for p in v["C1"]] for k, v in out.items()} == {60: ["P1"], 90: ["P2"]}


def test_dropoff_stops_and_queries():
    ids, stops = planning.dropoff_stops({"p1": "POINT(1 1)", "p2": "POINT(2 2)", "p3": "POINT(1 1)"})
    assert ids["p1"] == ids["p3"] != ids["p2"] and set(stops) == set(ids.values())
    a, b = sorted(stops)
    assert planning.leg_queries(["P1"], stops) == [("P1", a), ("P1", b), (a, b), (b, a)]


IDS = {"p1": "S1", "p2": "S2"}
QUERIES = [("P1", "S1"), ("P1", "S2"), ("S1", "S2"), ("S2", "S1")]


def leg(pair, **changes):
    return {"from": pair[0], "to": pair[1], "status": "OK", "duration_seconds": 600, "distance_m": 4000,
            "route_cost_version": "V1", "valid_until": at(60), **changes}


def costs(answers):
    return planning.build_costs(QUERIES, answers, IDS, NOW)


def test_costs():
    out = costs([leg(q) for q in reversed(QUERIES)] + [leg(QUERIES[0])])
    assert out == {"route_cost_version": "V1", "dropoff_ids": IDS,
                   "route_costs": [{"from": a, "to": b, "duration_seconds": 600, "distance_m": 4000} for a, b in QUERIES]}


def test_no_route_drops_only_that_direction():
    out = costs([leg(q, status="NO_ROUTE", duration_seconds=None, distance_m=None) if q == ("S1", "S2") else leg(q)
                 for q in QUERIES])
    assert [(r["from"], r["to"]) for r in out["route_costs"]] == [q for q in QUERIES if q != ("S1", "S2")]


@pytest.mark.parametrize("bad", [
    {"status": "TIMEOUT"}, {"status": "ERROR"}, {"duration_seconds": -1}, {"duration_seconds": True},
    {"distance_m": 1.5}, {"distance_m": None}, {"route_cost_version": "V2"}, {"route_cost_version": ""},
    {"valid_until": NOW}, {"valid_until": None}])
def test_one_bad_leg_means_ask_again(bad):
    with pytest.raises(planning.CostsUnavailable):
        costs([leg(QUERIES[0], **bad), *map(leg, QUERIES[1:])])


def test_naive_expiry_is_stale():
    with pytest.raises(planning.CostsUnavailable):
        costs([leg(QUERIES[0], valid_until=at(60).replace(tzinfo=None)), *map(leg, QUERIES[1:])])


@pytest.mark.parametrize("is_bad_first", [True, False])
def test_bad_duplicate_is_refused_in_either_order(is_bad_first):
    bad, good = leg(QUERIES[0], duration_seconds=600.0), list(map(leg, QUERIES))
    with pytest.raises(planning.CostsUnavailable):
        costs([bad, *good] if is_bad_first else [*good, bad])


def test_missing_and_conflicting_legs():
    for answers in ([*map(leg, QUERIES[1:])], [*map(leg, QUERIES), leg(QUERIES[0], duration_seconds=601)]):
        with pytest.raises(planning.CostsUnavailable):
            costs(answers)
