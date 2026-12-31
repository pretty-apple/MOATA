"""승차 지점과 목표 대수의 순수 계산. planning_kit은 v4.1 인계 규격의 고정 입력과 기대값이다."""
import copy

import pytest
from planning_world import SETTINGS, kit

from planning.contract import PlanningError
from planning.spatial import curb
from planning.spatial.consent import resolve
from planning.spatial.site_map import grid_corner
from planning.spatial.zones import build_zones, count_cars


def plan(name="forecast", closed=(), geo=None, previous=None, **settings):
    return build_zones(kit(name), {**SETTINGS, **settings}, geo or kit("geo"), closed, previous)


def without_id(doc):
    return {**doc, "context": {k: v for k, v in doc["context"].items() if k != "plan_id"}}


def goals(doc):
    return [{s["candidate_id"]: s["target_cars"] for s in r["selected"]} for r in doc["rows"]]


def test_the_handoff_examples_are_reproduced():
    assert without_id(plan()) == without_id(kit("zones"))
    assert without_id(plan(closed=["B"], generation=2, control_version=2)) == without_id(kit("closed"))


def test_the_plan_id_follows_everything_that_changes_the_plan():
    ids = [plan()["context"]["plan_id"], plan(pool_success=0)["context"]["plan_id"], plan(closed=["B"], control_version=2)["context"]["plan_id"]]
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


@pytest.mark.parametrize("permission, mode, is_used", [
    ("APPROVED", "SHADOW", True), ("SIM_ONLY", "REPLAY", True), ("SIM_ONLY", "SHADOW", False), ("UNKNOWN", "REPLAY", False), ("BLOCKED", "REPLAY", False)])
def test_only_permitted_curbs_are_used(permission, mode, is_used):
    assert curb.is_permitted({"permission": permission}, mode) is is_used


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
    ([None, None], False), (["2024-08-03T12:05:00Z", None], True), ([None, "2024-08-03T12:00:00Z"], True), (["2024-08-03T12:04:59Z", None], False)])
def test_a_control_window_closes_only_the_slots_it_touches(window, is_open):
    geo = kit("geo")
    for site in geo["candidates"]:
        site["blocked_windows"] = [window]
    geo["curbs"] = []
    assert bool(goals(plan(geo=geo))[0]) is is_open


@pytest.mark.parametrize("break_it, reason", [
    (lambda f: f["rows"].pop(), "GRID_ROWS"), (lambda f: f["rows"].append(copy.deepcopy(f["rows"][0])), "GRID_ROWS"),
    (lambda f: f["rows"][0].update(exits=None), "EXITS"), (lambda f: f["rows"][0]["parties"][0].update(size=True), "PARTY"),
    (lambda f: f.update(rows=[]), "EMPTY_INPUT"), (lambda f: f["context"].update(dispatch_enabled=True), "CONTRACT"),
    (lambda f: f["context"].update(map_version="x"), "MAP"), (lambda f: f["context"].update(mode="LIVE"), "MODE")])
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
