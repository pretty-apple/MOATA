"""승차 지점과 목표 대수의 순수 계산. planning_kit은 v4.1 인계 규격의 고정 입력과 기대값이다."""
import copy
import itertools
import math
import random
import time
from collections import Counter

import pytest
from planning_world import SETTINGS, kit

from planning.contract import PlanningError
from planning.spatial import curb, placement
from planning.spatial.consent import resolve
from planning.spatial.curb import SHARED, locate
from planning.spatial.site_map import grid_corner
from planning.spatial.zones import build_zones, count_cars, refit


def plan(name="forecast", closed=(), geo=None, previous=None, **settings):
    return build_zones(kit(name), {**SETTINGS, **settings}, geo or kit("geo"), closed, previous)


def without_id(doc):
    """규격의 기대값에 없는 칸을 뺀 문서"""
    rows = [{**r, "selected": [{k: v for k, v in s.items() if k not in ("max_pool_seats", "crowd")} for s in r["selected"]]} for r in doc["rows"]]
    return {**doc, "rows": rows, "context": {k: v for k, v in doc["context"].items() if k != "plan_id"}}


def goals(doc):
    return [{s["candidate_id"]: s["target_cars"] for s in r["selected"]} for r in doc["rows"]]


def walked(doc):
    return sum(p["walk_sec"] for r in doc["rows"] for s in r["selected"] for p in s["parties"])


def test_the_handoff_examples_are_reproduced():
    assert without_id(plan()) == without_id(kit("zones"))
    # B가 닫히면 약속한 일행이 먼저 자리를 얻는다. 걷는 시간의 합이 같은 다른 배치여서 어느 일행이 A로 가는지만 다르다
    made, expected = without_id(plan(closed=["B"])), without_id(kit("closed"))
    assert made["rows"][1] == expected["rows"][1]
    assert [p["id"] for p in made["review"]] == [p["id"] for p in expected["review"]] and made["rows"][0]["unplaced"] == expected["rows"][0]["unplaced"]
    for key in ("target_cars", "teams"):
        assert sum(s[key] for s in made["rows"][0]["selected"]) == sum(s[key] for s in expected["rows"][0]["selected"])
    assert walked(made) == walked(expected)


def test_the_plan_id_follows_everything_that_changes_the_plan():
    ids = [plan()["context"]["plan_id"], plan(pool_success=0)["context"]["plan_id"], plan(closed=["B"])["context"]["plan_id"]]
    assert plan()["context"]["plan_id"] == ids[0] and len(set(ids)) == 3


def test_a_second_spot_in_the_same_area_is_told_apart_by_candidate_id():
    first = plan("peak")["rows"][0]["selected"]
    in_b = {s["candidate_id"] for s in first if s["zone"] == "B"}
    assert in_b == {"B", "sim-road1@95"}


def test_a_spot_stays_until_moving_brings_it_twenty_meters_closer():
    segment = kit("geo")["curbs"][0] | {"min_teams": 1}
    near, middle, far = segment["access_m"]
    assert curb.locate(segment, {middle: 40})["offset_m"] == 95
    assert curb.locate(segment, {middle: 40}, 90)["offset_m"] == 90
    assert curb.locate(segment, {far: 40}, 90)["offset_m"] == 200
    assert curb.locate(segment | {"blocked_m": [[80, 110]]}, {middle: 40}, 90)["offset_m"] not in range(72, 118)  # 이어 쓰던 자리도 막히면 떠난다


@pytest.mark.parametrize("permission, is_used", [("APPROVED", True), ("UNKNOWN", False), ("BLOCKED", False)])
def test_only_approved_curbs_are_used(permission, is_used):
    geo = kit("geo")
    for segment in geo["curbs"]:
        segment.update(permission=permission, min_teams=1)
    assert bool(curb.generate(kit("peak"), geo)) is is_used


def test_a_point_on_a_bent_line_follows_the_line():
    line = [[127.0, 37.5], [127.0, 37.501], [127.002, 37.501]]
    assert curb.point_at(line, 0) == line[0] and curb.point_at(line, 1) == line[2]
    lng, lat = curb.point_at(line, .5)
    assert lat == 37.501 and 127.0 < lng < 127.002


@pytest.mark.parametrize("value, expected", [("road@95", ("road", 95)), ("A", None), ("road@", None), ("road@-5", None), ("road@٣", None)])
def test_a_generated_id_is_split_only_when_it_ends_in_a_distance(value, expected):
    assert curb.split_candidate_id(value) == expected


def test_parties_who_walk_into_the_next_slot_are_counted_there():
    geo = kit("geo")
    geo["curbs"] = []
    for site in geo["candidates"]:
        site["walk_sec"] = dict.fromkeys(site["walk_sec"], 200)  # 150초 + 200초면 다음 구간이다
    doc = plan(geo=geo, is_walk_aligned=True)
    teams = [sum(len(r["parties"]) for r in kit("forecast")["rows"] if r["slot"] == n) for n in (0, 1)]
    calls = sum(p["source"] != "ESTIMATE" for r in kit("forecast")["rows"] for p in r["parties"])
    assert sum(s["teams"] for s in doc["rows"][0]["selected"]) == calls
    assert sum(s["teams"] for s in doc["rows"][1]["selected"]) + len(doc["rows"][1]["unplaced"]) == teams[0] - calls
    assert len(doc["later"]) == teams[1]


def party(size, source="ESTIMATE", **changed):
    return {"id": str(id(changed)), "size": size, "pool": True, "source": source, "hold": None, **changed}


@pytest.mark.parametrize("sizes, success, seats, target", [
    ([1, 1, 1, 1], 1, 3, 2), ([1, 1, 1, 1], .5, 3, 3), ([1, 1, 1, 1], .4, 3, 4), ([2, 2], 1, 3, 2), ([2, 2], 1, 4, 1), ([], 1, 3, 0), ([1, 1, 3], 1, 3, 2)])
def test_the_target_subtracts_only_pairs_that_fit(sizes, success, seats, target):
    assert count_cars([party(n) for n in sizes], success, seats)["target_cars"] == target


def test_an_agreed_pair_needs_one_car_and_is_never_split():
    doc = plan("pair_forecast")
    site = next(s for s in doc["rows"][0]["selected"] if any(p.get("pool_id") for p in s["parties"]))
    assert site["confirmed_pairs"] == 1 and {p["id"] for p in site["parties"] if p.get("pool_id")} == {"c1", "c2"}
    broken = kit("pair_forecast")
    next(p for r in broken["rows"] for p in r["parties"] if p.get("pool_id"))["consent"] = False
    with pytest.raises(PlanningError, match="INVALID_POOL"):
        build_zones(broken, SETTINGS, kit("geo"))
    with pytest.raises(PlanningError, match="INVALID_POOL"):  # 저장소의 외부 동승은 3명까지다
        plan("pair_forecast", max_pool_seats=3)


def test_an_agreed_pair_whose_spot_closes_is_asked_together():
    review = plan("pair_forecast", ["B"])["review"]
    assert {p["id"] for p in review if p.get("pool_id")} == {"c1", "c2"} and len({p["alternative"] for p in review}) == 1


def test_with_every_spot_closed_nobody_is_silently_dropped():
    doc = plan(closed=["A", "B", "C"])
    everyone = {p["id"] for r in kit("forecast")["rows"] for p in r["parties"]}
    assert goals(doc) == [{}, {}] and {*doc["rows"][1]["unplaced"], *(p["id"] for p in doc["review"])} == everyone
    assert doc["review"][0]["alternative"] is None


@pytest.mark.parametrize("window, is_open", [
    ([None, None], False), (["2024-08-03T12:05:00Z", None], True), ([None, "2024-08-03T11:50:00Z"], True), ([None, "2024-08-03T11:50:01Z"], False),
    (["2024-08-03T12:04:59Z", None], False)])
def test_a_control_closes_the_slots_that_end_after_it_starts(window, is_open):
    geo = kit("geo")
    for site in geo["candidates"]:
        site["blocked_windows"] = [window]
    geo["curbs"] = []
    assert bool(goals(plan(geo=geo))[0]) is is_open


@pytest.mark.parametrize("break_it, reason", [
    (lambda f: f["rows"].pop(), "GRID_ROWS"), (lambda f: f["rows"].append(copy.deepcopy(f["rows"][0])), "GRID_ROWS"),
    (lambda f: f["rows"][0].update(exits=None), "EXITS"), (lambda f: f["rows"][0]["parties"][0].update(size=True), "PARTY"),
    (lambda f: f.update(rows=[]), "EMPTY_INPUT"), (lambda f: f["context"].update(dispatch_enabled=True), "CONTRACT"),
    (lambda f: f["context"].update(map_version="x"), "MAP"),
    (lambda f: f["context"].update(forecast_id=None), "CONTEXT"), (lambda f: f["context"].update(dispatch_enabled=None), "CONTRACT"),
    (lambda f: f["context"].update(valid_until="2099-01-01T00:00:00Z"), "CLOCK"), (lambda f: f.update(events=[{"id": "e", "end": "2024-08-03T12:00:00Z"}]), "EVENT")])
def test_a_broken_forecast_is_refused_instead_of_read_as_zero(break_it, reason):
    doc = kit("forecast")
    break_it(doc)
    with pytest.raises(PlanningError, match=reason):
        build_zones(doc, SETTINGS, kit("geo"))


HOLD = {"hold": "B", "version": 3, "state": "RECONSENT_REQUIRED", "alternative": "C"}


def test_an_answer_moves_the_promise_only_for_the_version_shown():
    assert resolve(HOLD, 3, "ACCEPT", ["C"]) == {"hold": "C", "version": 4, "state": "HELD", "alternative": None}
    assert resolve(HOLD, 3, "DECLINE", ["C"]) == {"hold": "B", "version": 4, "state": "PAUSED", "alternative": None}
    for version, decision, open_ids, reason in ((2, "ACCEPT", ["C"], "STALE"), (3, "ACCEPT", [], "CLOSED"), (3, "YES", ["C"], "DECISION")):
        with pytest.raises(PlanningError, match=reason):
            resolve(HOLD, version, decision, open_ids)


def test_a_grid_id_is_read_as_a_national_point_number():
    assert grid_corner("다사62004575") == (962_000, 1_945_750)
    for wrong in ("다사6200457", "XX62004575", "다사6200457٣", ""):
        with pytest.raises(ValueError):
            grid_corner(wrong)


# 배치

def brute_force(groups, rooms):
    """모든 배치를 세어 (우선순위마다 못 태운 일행 수, 걷는 비용)이 가장 작은 것을 찾는다."""
    units = [g for g in groups for _ in range(g.count)]
    levels, scores = sorted({g.priority for g in groups}), []
    for pick in itertools.product(*([None, *g.costs] for g in units)):
        used, lanes = Counter(n for n in pick if n), Counter(rooms.lane(n) for n in pick if n)
        if all(c <= rooms.capacity[n] for n, c in used.items()) and all(c <= rooms.lane_limits[lane[1]] for lane, c in lanes.items()):
            missed = Counter(g.priority for g, n in zip(units, pick) if n is None)
            scores.append((tuple(missed[i] for i in levels), sum(g.costs[n] for g, n in zip(units, pick) if n)))
    return min(scores)


def test_the_placement_matches_an_exhaustive_search():
    rnd = random.Random(7)
    for _ in range(250):
        nodes = [(slot, k) for slot in (0, 1) for k in "AB"]
        rooms = placement.Rooms({n: rnd.randint(0, 2) for n in nodes}, {"A": "L", "B": rnd.choice("LM")}, {"L": rnd.randint(1, 3), "M": 2})
        groups = [placement.Group(i, rnd.randint(1, 2), rnd.randint(0, 2), {n: rnd.randint(0, 9) for n in nodes if rnd.random() < .6})
                  for i in range(rnd.randint(1, 4))]
        placed = placement.place(groups, rooms, 0)
        missed = Counter()
        for g in groups:
            missed[g.priority] += g.count - sum(placed[g.key].values())
        cost = sum(g.costs[n] * c for g in groups for n, c in placed[g.key].items())
        used = Counter()
        for counts in placed.values():
            used.update(counts)
        assert all(0 <= c <= rooms.capacity[n] for n, c in used.items())
        assert (tuple(missed[i] for i in sorted({g.priority for g in groups})), cost) == brute_force(groups, rooms)


def left_out(groups, placed):
    """우선순위마다 못 태운 일행 수"""
    missed = Counter()
    for g in groups:
        missed[g.priority] += g.count - sum(placed[g.key].values())
    return tuple(missed[i] for i in sorted(missed))


def is_within(rooms, placed):
    used = sum(placed.values(), Counter())
    lanes = Counter()
    for n, c in used.items():
        lanes[rooms.lane(n)] += c
    return all(c <= rooms.capacity[n] for n, c in used.items()) and all(c <= rooms.lane_limits[lane[1]] for lane, c in lanes.items())


def test_narrowing_never_leaves_out_a_party_that_all_points_could_take(monkeypatch):
    monkeypatch.setattr(placement, "MAX_POINTS", 1)
    rnd = random.Random(7)
    for _ in range(200):
        nodes = [(slot, k) for slot in (0, 1) for k in "ABC"]
        rooms = placement.Rooms({n: rnd.randint(0, 2) for n in nodes}, {"A": "L", "B": rnd.choice("LM"), "C": "M"}, {"L": rnd.randint(1, 2), "M": 1})
        groups = [placement.Group(i, rnd.randint(1, 2), rnd.randint(0, 1), {n: rnd.randint(0, 9) for n in nodes if rnd.random() < .6}) for i in range(rnd.randint(1, 3))]
        placed = placement.place(groups, rooms, 5)
        assert is_within(rooms, placed) and left_out(groups, placed) == brute_force(groups, rooms)[0]


@pytest.mark.parametrize("seed, reach, is_at_once", [(200, 430, False), (200, 120, False), (7, 120, True)])
def test_many_points_are_placed_in_time(seed, reach, is_at_once):
    """지점 25곳과 조건이 다른 일행 60묶음. 지점이 몰려 있고 모두 첫 구간에 나오면 어디든 갈 수 있는 일행이 많아 가장 오래 걸린다."""
    rnd = random.Random(seed)
    at = {f"p{n:02}": (rnd.uniform(-reach, reach), rnd.uniform(-reach, reach)) for n in range(25)}
    groups = []
    for n in range(60):
        here = rnd.uniform(-reach, reach), rnd.uniform(-reach, reach)
        walks = {k: round(math.dist(here, to)) for k, to in at.items()}
        rank, first = (0, 0) if is_at_once else (n % 3, n % 2)
        groups.append(placement.Group(n, rnd.randint(1, 3), rank, {(s, k): w + 10_000 * (s > first) for k, w in walks.items() if w <= 360 for s in range(first, 2)}))
    rooms = placement.Rooms({(s, k): 5 for s in (0, 1) for k in at}, {k: f"L{int(k[1:]) // 3}" for k in at}, {f"L{n}": 10 for n in range(9)})
    begin = time.perf_counter()
    placed = placement.place(groups, rooms, 180)
    assert time.perf_counter() - begin < 10
    assert is_within(rooms, placed) and not any(left_out(groups, placed))


def test_many_groups_at_few_points_are_placed_in_time():
    """지점은 8곳뿐이지만 첫 구간에 40묶음, 다음 구간에 20묶음이 나온다. 한 구간씩 더 기다릴 수 있다."""
    rnd = random.Random(572)
    sites = [f"p{n:02}" for n in range(8)]
    groups = []
    for i in range(60):
        first = 0 if i < 40 else 1
        walks = {k: rnd.randint(30, 120) + 4 * (60 - i) for k in sites}
        costs = {
            (s, k): w + 10_000 * (s > first)
            for k, w in walks.items()
            for s in (first, first + 1)
        }
        groups.append(placement.Group(i, 1, 0, costs))
    rooms = placement.Rooms(
        {(s, k): 10 for s in range(3) for k in sites},
        {k: f"L{j // 3}" for j, k in enumerate(sites)},
        {f"L{n}": 20 for n in range(3)},
    )
    begin = time.perf_counter()
    placed = placement.place(groups, rooms, 180)
    assert time.perf_counter() - begin < 10
    assert is_within(rooms, placed) and not any(left_out(groups, placed))


def test_stopping_early_keeps_as_many_parties_at_each_priority(monkeypatch):
    """36묶음이 진입로 둘을 함께 쓴다. 자리는 20대뿐이다."""
    rnd = random.Random(7)
    nodes = [(0, k) for k in "ABCD"]
    rooms = placement.Rooms(
        dict.fromkeys(nodes, 6),
        {"A": "L", "B": "L", "C": "M", "D": "M"},
        {"L": 10, "M": 10},
    )
    groups = [
        placement.Group(i, 1, i % 3, {n: rnd.randint(1, 100) for n in nodes})
        for i in range(36)
    ]
    missed = left_out(groups, placement._fill(groups, rooms, set(nodes)))
    for limit in (0, 2_000, placement.MAX_LOOKS):
        monkeypatch.setattr(placement, "MAX_LOOKS", limit)
        placed = placement.place(groups, rooms, 180)
        assert is_within(rooms, placed) and left_out(groups, placed) == missed


def test_many_groups_with_nowhere_to_go_are_left_out():
    groups = [placement.Group(i, 1, 0, {}) for i in range(31)]
    placed = placement.place(groups, placement.Rooms({}, {}, {}), 180)
    assert left_out(groups, placed) == (31,)


@pytest.mark.parametrize("fixed", [[], [f"p{n:02}" for n in range(20)]])
def test_a_crowd_is_placed_in_time(fixed):
    """540팀이 한꺼번에 나와 자리가 모자란다. 처음부터 나누는 일을 되풀이하면 한도를 넘는다."""
    sites = [f"p{n:02}" for n in range(25)]
    groups = [placement.Group(i, 9, 0, {(s, k): 30 + round((24 - j) * i / 5) + 10_000 * s for j, k in enumerate(sites) for s in (0, 1)}) for i in range(60)]
    rooms = placement.Rooms({(s, k): 10 for s in (0, 1) for k in sites}, {k: f"L{j // 3}" for j, k in enumerate(sites)}, {f"L{n}": 30 for n in range(9)})
    begin = time.perf_counter()
    placed = placement.place(groups, rooms, 180, fixed)
    assert time.perf_counter() - begin < 10
    assert is_within(rooms, placed) and left_out(groups, placed) == (40,)


def spread(*groups, lanes=None, room=3, limit=3, rest=None):
    """지점 p00~p10에 나눈 결과의 쓰는 지점. groups = (일행 수, {지점 번호: 비용})"""
    sites = [f"p{n:02}" for n in range(11)]
    rooms = placement.Rooms({(0, k): room.get(k, rest) if rest else room for k in sites}, {k: k for k in sites} | (lanes or {}), dict.fromkeys(("shared", "x", "y", "z"), limit))
    made = [placement.Group(i, count, 0, {(0, f"p{n:02}"): c for n, c in costs.items()}) for i, (count, costs) in enumerate(groups)]
    return lambda fixed=(): {k for counts in placement.place(made, rooms, 180, fixed).values() for (_, k), c in counts.items() if c}


def test_the_first_of_equal_points_is_picked():
    same, lanes = {n: 60 for n in reversed(range(11))}, {f"p{n:02}": f"L{10 - n:02}" for n in range(11)}  # 진입로 이름은 거꾸로다
    assert spread((1, same), lanes=lanes)() == {"p00"}
    assert spread((9, same), lanes=lanes, room=1)() == {f"p{n:02}" for n in range(9)}


def test_an_equal_point_is_not_passed_over_for_sharing_a_lane_with_a_lower_number():
    assert spread((1, {n: 10 if n in (1, 2) else 100 for n in range(11)}), lanes={"p00": "x", "p02": "x"})() == {"p01"}


def test_an_occupied_point_on_the_same_lane_does_not_break_a_tie():
    sites = [f"p{n:02}" for n in range(9)]
    rooms = placement.Rooms({(0, k): 2 for k in sites}, {k: k for k in sites} | {"p00": "x", "p02": "x"}, {"x": 2})
    first = placement.Group(0, 1, 0, {(0, "p00"): 10})
    new = placement.Group(1, 1, 1, {(0, k): 10 if k in ("p01", "p02") else 100 for k in sites[1:]})
    assert placement.place([first, new], rooms, 180)[1] == {(0, "p01"): 1}


def test_every_swap_is_compared_before_one_is_taken():
    """걷는 시간이 비슷한 지점이 여럿이다. 처음 나아지는 것을 바로 고르면 지점 둘에서 멈춘다."""
    near = [(4, (17, 10, 37, 14, 43, 20)), (2, (34, 38, 18, 42, 14, 31)), (4, (19, 9, 37, 14, 42, 18))]
    assert spread(*((count, dict(enumerate([*costs, 100, 100, 100, 100]))) for count, costs in near), room={"p00": 10}, rest=5)() == {"p00"}


def test_a_point_narrowed_out_is_opened_when_it_is_cheaper():
    assert spread(*((2, {n: 10 if n == near else 300 for n in range(9)}) for near in range(9)))() == {f"p{n:02}" for n in range(9)}


def test_a_kept_point_gets_its_party_when_the_shared_lane_frees_up():
    """p07과 p08은 진입로를 함께 쓴다. 추릴 때 빠진 p09를 열어야 p08에 갈 자리가 난다."""
    used = spread(*((2, {n: 10}) for n in range(8)), (1, {8: 10, 0: 300}), (1, {9: 10, 7: 150}), lanes={"p07": "shared", "p08": "shared"})
    assert used(["p08"]) >= {"p08", "p09"}


RING = {"p05": "x", "p10": "x", "p06": "y", "p08": "y", "p07": "z", "p09": "z"}


def test_points_that_only_help_together_are_opened():
    """한 대만 들어가는 진입로 셋이 맞물려 있다. p08·p09·p10을 한꺼번에 열어야 가까운 곳에 탄다."""
    alone, near = [(1, {n: 30}) for n in range(5)], [(1, {0: 25, 5: 300, 8: 40}), (1, {0: 25, 6: 300, 9: 40}), (1, {0: 25, 7: 300, 10: 40})]
    assert spread(*alone, *near, lanes=RING, room=1, limit=1)() == {"p00", "p01", "p02", "p03", "p04", "p08", "p09", "p10"}


def test_narrowing_does_not_change_who_rides_when_room_is_short():
    alone, near = [(1, {n: 10}) for n in range(5)], [(1, {0: 25, 5: 50, 8: 30}), (1, {0: 25, 6: 50, 9: 30}), (1, {0: 25, 7: 300, 10: 100}), (1, {0: 25, 7: 200})]
    assert "p10" in spread(*alone, *near, lanes=RING, room=1, limit=1)()
    lanes = {f"p{n:02}": "shared" for n in range(11)}  # 모두 합쳐 세 대
    assert "p08" in spread(*((2, {n: 300}) for n in range(8)), (1, {8: 10}), lanes=lanes)()


@pytest.mark.parametrize("count", [3, 9])
@pytest.mark.parametrize("kept, is_used", [({}, False), ({"accepted": ["last"]}, True), ({"asked": {"call": "last"}}, True)])
def test_a_point_someone_is_heading_to_is_not_closed(count, kept, is_used):
    """지점이 적든 많든 같다. last만 가까운 팀이 하나이고 나머지는 둘이다. 한 팀이 아끼는 시간은 지점을 여는 비용보다 작아 그냥 두면 last가 닫힌다."""
    geo, sites = one_by_one("A"), ["last", *(f"p{n}" for n in range(count - 1))]
    geo["candidates"] = [{**geo["candidates"][0], "candidate_id": k, "zone_id": k, "lane": k, "waiting_space_people": 12} for k in sites]
    parties = [party(1, id=f"t{n}", walks={k: 10 if k == site else 110 for k in sites}) for n, site in enumerate([*sites, *sites[1:]])]
    doc = build_zones(asking(*((0, p) for p in parties)), SETTINGS, geo, **kept)
    assert ("last" in goals(doc)[0]) is is_used and not doc["rows"][1]["unplaced"]
    call = party(1, "WAITING", id="call", hold="last", version=1)
    doc = build_zones(asking((0, call), *((0, p) for p in parties)), SETTINGS, geo)
    assert goals(doc)[0]["last"] == 2 and not doc["review"]  # 약속한 일행이 있으면 가까운 팀도 함께 탄다


def one_by_one(*sites, **changed):
    """한 대만 들어가는 지점들"""
    geo = kit("geo")
    geo["curbs"], geo["lane_limits"] = [], changed
    for site in geo["candidates"]:
        site.update(waiting_space_people=4, lane=site["candidate_id"], closed=site["candidate_id"] not in sites)
    return geo


def asking(*parties):
    """parties = (구간, 일행). 첫 격자에만 일행이 있는 예측"""
    doc = kit("forecast")
    for r in doc["rows"]:
        r.update(exits=0, parties=[{**p, "slot": slot} for slot, p in parties if slot == r["slot"] and r["origin"] == doc["context"]["origins"][0]])
    return doc


def test_a_promise_keeps_its_place_from_forecasts_walking_over_from_the_slot_before():
    geo = one_by_one("A")
    for site in geo["candidates"]:
        site["walk_sec"] = dict.fromkeys(site["walk_sec"], 200)
    promise = party(1, "WAITING", id="call", hold="A", version=1)
    doc = build_zones(asking((0, party(1, id="walks")), (1, promise)), {**SETTINGS, "is_walk_aligned": True}, geo)
    assert [p["id"] for p in doc["rows"][1]["selected"][0]["parties"]] == ["call"] and doc["rows"][1]["unplaced"] == ["walks"] and not doc["review"]


def test_a_shared_lane_limits_both_spots():
    parties = [(0, party(1, id=str(n))) for n in range(4)]
    for limit, count in ((2, 2), (1, 1)):
        geo = one_by_one("A", "B", AB=limit)
        for site in geo["candidates"]:
            site["lane"] = "AB"
        assert sum(s["teams"] for s in build_zones(asking(*parties), SETTINGS, geo)["rows"][0]["selected"]) == count


def test_a_party_with_only_closed_spots_is_unplaced_not_out_of_range():
    doc = build_zones(asking((0, party(1, id="x"))), {**SETTINGS, "is_walk_aligned": True}, one_by_one())
    assert doc["rows"][1]["unplaced"] == ["x"] and not doc["later"]


def test_a_pair_agreed_for_another_slot_is_refused():
    broken = kit("pair_forecast")
    for p in (p for r in broken["rows"] for p in r["parties"] if p.get("pool_id")):
        p["slot"] = 1
    with pytest.raises(PlanningError, match="PARTY_SLOT"):
        build_zones(broken, SETTINGS, kit("geo"))


def test_the_same_alternative_is_kept_while_it_is_about_as_near():
    geo = one_by_one("A", "B", "C")
    geo["candidates"][1]["closed"] = True
    for site, seconds in zip(geo["candidates"], (200, 100, 280)):
        site["walk_sec"] = dict.fromkeys(site["walk_sec"], seconds)
    first = asking((0, party(1, "WAITING", id="call", hold="B", version=1)))
    picks = [build_zones(first, SETTINGS, geo, asked={"call": k} if k else {})["review"][0]["alternative"] for k in (None, "A", "C")]
    assert picks == ["A", "A", "C"]


def test_a_party_without_room_waits_one_slot_and_is_not_lost():
    parties = [(0, party(1, id=str(n))) for n in range(3)]
    doc = build_zones(asking(*parties), SETTINGS, one_by_one("A"))  # 구간마다 한 대
    assert [[p["id"] for s in r["selected"] for p in s["parties"]] for r in doc["rows"]] == [["0"], ["1"]]
    assert [r["unplaced"] for r in doc["rows"]] == [["1", "2"], ["2"]]


def test_a_party_takes_the_next_slot_when_the_first_has_no_bay():
    geo = one_by_one("A")
    geo["candidates"][0]["bays_by_slot"] = [0, 1]
    doc = build_zones(asking((0, party(1, id="x"))), SETTINGS, geo)
    assert [[p["id"] for s in r["selected"] for p in s["parties"]] for r in doc["rows"]] == [[], ["x"]] and doc["rows"][1]["unplaced"] == []


def test_a_call_is_not_carried_past_its_limit():
    geo = one_by_one("A")
    geo["candidates"][0]["bays_by_slot"] = [0, 1]
    doc = build_zones(asking((0, party(1, "WAITING", id="x", last_slot=0))), SETTINGS, geo)
    assert doc["rows"][1]["unplaced"] == ["x"] and not any(r["selected"] for r in doc["rows"])


def test_a_call_without_a_slot_is_refused():
    doc = asking((1, party(1, "WAITING", id="x")))
    for p in (p for r in doc["rows"] for p in r["parties"]):
        del p["slot"]
    with pytest.raises(PlanningError, match="PARTY_SLOT"):
        build_zones(doc, SETTINGS, one_by_one("A"))


def test_a_predicted_party_cannot_hold_a_place():
    with pytest.raises(PlanningError, match="PARTY"):
        build_zones(asking((0, party(1, id="x", hold="A"))), SETTINGS, one_by_one("A"))


@pytest.mark.parametrize("change", [
    lambda d: d["rows"][0].pop("exits"),
    *(lambda d, k=k: d["events"][0].pop(k) for k in ("attendance", "leaving_people", "taxi_people")),
    lambda d: d["rows"][0].update(exits=-1), lambda d: d["rows"][0].update(exits=1.5), lambda d: d["context"].update(plan_id="other"),
    *(lambda d, k=k: [p.pop(k) for r in d["rows"] for p in r["parties"] if p.get("pool_id")] for k in ("slot", "zone"))])
def test_a_forecast_missing_what_the_handoff_requires_is_refused(change):
    doc = kit("pair_forecast")
    build_zones(kit("pair_forecast"), SETTINGS, kit("geo"))
    change(doc)
    with pytest.raises(PlanningError):
        build_zones(doc, SETTINGS, kit("geo"))


def test_refitting_never_raises_the_room_and_leaves_out_the_weakest_first():
    alone = {**SETTINGS, "bays": 5, "pool_success": 0}
    parties = [(0, party(1, "WAITING", id="call")), *((0, party(1, id=f"e{n}")) for n in range(4))]
    geo = one_by_one("A")
    geo["candidates"][0].update(bays=5, bays_by_slot=[5, 5], turn_sec=300, waiting_space_people=99)
    doc = build_zones(asking(*parties), alone, geo)
    assert doc["rows"][0]["selected"][0]["target_cars"] == 5
    made = refit(doc, {"e0"}, {(0, "A"): 2}, alone)
    site = made["rows"][0]["selected"][0]
    assert (site["capacity"], site["target_cars"], [p["id"] for p in site["parties"]]) == (2, 2, ["call", "e1"])
    assert made["rows"][1]["unplaced"] == ["e3", "e2"] and refit(doc, set(), {(0, "A"): 9}, alone)["rows"] == doc["rows"]
    assert refit(doc, {p["id"] for _, p in parties}, {}, alone)["rows"][0]["selected"] == []


def test_a_promised_spot_on_a_curb_is_kept_wherever_the_demand_is():
    segment = {**dict.fromkeys(SHARED), "road_id": "r", "length_m": 300, "bay_m": 8, "bays": 1, "margin_m": 5, "blocked_m": [[95, 105]], "min_teams": 5, "access_m": {"g": 250},
               "walk_to_access_s": {"g": 10}, "curb_lonlat": [[127.0, 37.5], [127.003, 37.5]], "sidewalk_lonlat": [[127.0, 37.5], [127.003, 37.5]], "zone_id": "r",
               "revision": 1, "permission": "APPROVED"}
    assert locate(segment, {"g": 9}, 60)["offset_m"] == 250 and locate(segment, {"g": 1}) is None
    assert [locate(segment, {"g": n}, 60, 50)["offset_m"] for n in (0, 9)] == [50, 50]
    assert locate(segment, {"g": 9}, None, 100)["offset_m"] == 250  # 막힌 자리는 지킬 수 없다
