import math
import os
import random
import subprocess
import sys
import time
from datetime import datetime, timezone

import pytest

from navigation import engine
from navigation.engine import find_path, find_paths_to
from navigation.graph import SPEED_RATIO, load_graph
from navigation.roads import save_graph
from navigation.traffic import Traffic

LAT, LNG = 37.5, 127.0
METERS_PER_DEGREE = 111_195


def at(east, north):
    lng_meters = METERS_PER_DEGREE * math.cos(math.radians(LAT))
    return LAT + north / METERS_PER_DEGREE, LNG + east / lng_meters


@pytest.fixture
def build(tmp_path):
    def _build(nodes, ways, signals="", restrictions=()):
        ids = {name: i for i, name in enumerate(nodes, 1)}
        xml = ["<osm>"]
        for name, (east, north) in nodes.items():
            lat, lng = at(east, north)
            tag = '<tag k="highway" v="traffic_signals"/>' if name in signals else ""
            xml.append(f'<node id="{ids[name]}" lat="{lat}" lon="{lng}">{tag}</node>')
        for way_id, (names, tags) in ways.items():
            refs = "".join(f'<nd ref="{ids[n]}"/>' for n in names)
            tags = {"highway": "residential", **tags}
            tags = "".join(f'<tag k="{k}" v="{v}"/>' for k, v in tags.items())
            xml.append(f'<way id="{way_id}">{refs}{tags}</way>')
        for number, (kind, start, via, end, *key) in enumerate(restrictions, 1):
            members = [("way", "from", start), ("way", "to", end)]
            members += ([("node", "via", ids[via])] if isinstance(via, str)
                        else [("way", "via", way_id) for way_id in via])
            members = "".join(f'<member type="{t}" role="{role}" ref="{ref}"/>'
                              for t, role, ref in members)
            rules = kind if isinstance(kind, dict) else {
                key[0] if key else "restriction": kind}
            rules = "".join(f'<tag k="{k}" v="{v}"/>' for k, v in rules.items())
            xml.append(f'<relation id="{number}">{members}<tag k="type" v="restriction"/>'
                       f'{rules}</relation>')
        path = tmp_path / "roads.osm"
        path.write_text("".join(xml) + "</osm>")
        # 운영처럼 지도 파일을 거친 도로망으로 모든 경로를 확인한다
        save_graph(load_graph(str(path)), str(tmp_path / "roads.graph"))
        return load_graph(str(tmp_path / "roads.graph"))
    return _build


def way_ids(graph, path):
    ways = [graph.edges[i].way_id for i in path.edge_ids]
    return [w for i, w in enumerate(ways) if i == 0 or w != ways[i - 1]]


BLOCK = {"w": (-300, 0), "a": (0, 0), "b": (400, 0), "e": (700, 0),
         "c": (400, 400), "d": (0, 400)}


def block(**direct):
    return {1: ("ab", direct), 2: ("bcda", {}), 3: ("wa", {}), 4: ("be", {})}


def test_shortest_path(build):
    nodes = {"w": (-200, 0), "a": (0, 0), "b": (1000, 0), "e": (1200, 0),
             "c": (500, 300)}
    ways = {1: ("ab", {}), 2: ("acb", {"highway": "primary"}),
            3: ("wa", {}), 4: ("be", {"maxspeed": "60"})}
    graph = build(nodes, ways, signals="c")
    path = find_path(graph, at(-100, 0), at(1100, 0))
    assert way_ids(graph, path) == [3, 2, 4]
    around = 2 * math.hypot(500, 300)
    assert path.meters == pytest.approx(200 + around, abs=1)
    seconds = 100 / (30 * .8 / 3.6) + around / (50 * .8 / 3.6) + 2
    assert path.seconds == pytest.approx(seconds + 100 / (60 * .8 / 3.6), abs=.1)
    assert path.points[0] == pytest.approx(at(-100, 0))
    assert path.points[-1] == pytest.approx(at(1100, 0))


@pytest.mark.parametrize("oneway, east, west", [
    ("yes", [3, 1, 4], [4, 2, 3]),
    ("-1", [3, 2, 4], [4, 1, 3]),
])
def test_oneway(build, oneway, east, west):
    graph = build(BLOCK, block(oneway=oneway))
    assert way_ids(graph, find_path(graph, at(-100, 0), at(500, 0))) == east
    assert way_ids(graph, find_path(graph, at(500, 0), at(-100, 0))) == west


def test_same_oneway_road_behind(build):
    graph = build(BLOCK, block(oneway="yes"))
    path = find_path(graph, at(300, 0), at(100, 0))
    assert way_ids(graph, path) == [1, 2, 1]
    assert path.meters == pytest.approx(100 + 1200 + 100, abs=1)
    ahead = find_path(graph, at(100, 0), at(300, 0))
    assert ahead.meters == pytest.approx(200, abs=1)


def test_snaps_to_connected_road(build):
    nodes = {**BLOCK, "x": (100, -40), "y": (200, -40)}
    graph = build(nodes, {**block(), 9: ("xy", {"highway": "service"})})
    path = find_path(graph, at(150, -35), at(500, 0))
    assert way_ids(graph, path) == [1, 4]
    assert path.points[0] == pytest.approx(at(150, 0))


def test_heading(build):
    graph = build({"w": (0, 0), "e": (1000, 0)}, {1: ("we", {})})
    here, there = at(500, 0), at(800, 0)
    assert find_path(graph, here, there).meters == pytest.approx(300, abs=1)
    assert find_path(graph, here, there, heading=90).meters == pytest.approx(300, abs=1)
    west = find_path(graph, here, there, heading=270)
    assert west.meters == pytest.approx(500 + 800, abs=1)
    across = find_path(graph, here, there, arrival_heading=270)
    assert across.meters == pytest.approx(500 + 200, abs=1)


def test_heading_is_ignored_when_no_road_matches(build):
    nodes = {"a": (0, 0), "b": (2000, 0), "c": (2000, 2000), "d": (0, 2000)}
    graph = build(nodes, {1: ("abcda", {"oneway": "yes"})})
    path = find_path(graph, at(1000, 0), at(1200, 0), heading=270)
    assert path.meters == pytest.approx(200, abs=1)


@pytest.mark.parametrize("gap, snapped", [(40, 40), (60, 0)])
def test_heading_only_picks_roads_within_50m(build, gap, snapped):
    nodes = {"a": (0, 0), "b": (1000, 0), "c": (1000, gap), "d": (0, gap)}
    graph = build(nodes, {1: ("bad", {"oneway": "yes"}),
                          2: ("dcb", {"oneway": "yes"})})
    path = find_path(graph, at(500, 0), at(800, gap), heading=90)
    assert path.points[0] == pytest.approx(at(500, snapped))


def test_too_far_returns_none(build):
    graph = build(BLOCK, block())
    assert find_path(graph, at(200, -295), at(500, 0))
    assert find_path(graph, at(200, -305), at(500, 0)) is None
    assert find_path(graph, at(500, 0), at(200, -305)) is None


def test_no_service_shortcut(build):
    graph = build(BLOCK, block(highway="service"))
    west, inside, east = at(-100, 0), at(200, 0), at(500, 0)
    assert way_ids(graph, find_path(graph, west, east)) == [3, 2, 4]
    assert way_ids(graph, find_path(graph, west, inside)) == [3, 1]
    assert way_ids(graph, find_path(graph, inside, east)) == [1, 4]


def test_service_across_the_road_is_another_area(build):
    nodes = {**BLOCK, "s": (400, -200)}
    service = {"highway": "service"}
    graph = build(nodes, {**block(**service), 5: ("bs", service)})
    path = find_path(graph, at(-100, 0), at(400, -100))
    assert way_ids(graph, path) == [3, 2, 5]


def test_service_only_area_is_reachable(build):
    nodes = {"w": (-300, 0), "a": (0, 0), "b": (400, 0), "e": (700, 0)}
    ways = {1: ("ab", {"highway": "service"}), 3: ("wa", {}), 5: ("be", {})}
    graph = build(nodes, ways)
    path = find_path(graph, at(-100, 0), at(500, 0))
    assert way_ids(graph, path) == [3, 1, 5]
    seconds = 200 / (30 * .8 / 3.6) + 400 / (15 * .8 / 3.6)
    assert path.seconds == pytest.approx(seconds, abs=.1)


def test_uturn_only_at_dead_end(build):
    nodes = {"w": (-500, 0), "a": (200, 0), "e": (900, 0), "n": (200, 50)}
    graph = build(nodes, {1: ("wae", {}), 2: ("an", {})})
    path = find_path(graph, at(100, 0), at(-100, 0), heading=90)
    assert way_ids(graph, path) == [1, 2, 1]
    assert path.meters == pytest.approx(100 + 50 + 50 + 300, abs=1)


DIVIDED = {"w": (-500, 0), "a": (0, 0), "e": (500, 0),
           "x": (500, 20), "p": (100, 20), "b": (0, 20), "y": (-500, 20),
           "s": (0, -1000), "n": (0, 1000), "m": (0, 100), "q": (100, 100)}


def divided():
    big = {"highway": "primary", "name": "큰길", "oneway": "yes"}
    return {1: ("wae", big), 2: ("xpby", big), 3: ("sabmn", {"name": "가로길"}),
            4: ("ex", {}), 5: ("yw", {})}


AROUND = ("mqp", {"highway": "primary"})


@pytest.mark.parametrize("name", ["큰길", "이름이 바뀐 길"])
def test_uturn_across_divided_road_is_avoided(build, name):
    back = {"highway": "primary", "name": name, "oneway": "yes"}
    graph = build(DIVIDED, divided() | {2: ("xpby", back), 6: AROUND})
    path = find_path(graph, at(-100, 0), at(-100, 20))
    assert way_ids(graph, path) == [1, 3, 6, 2]


def test_uturn_across_divided_road_when_no_better_way(build):
    graph = build(DIVIDED, divided())
    path = find_path(graph, at(-100, 0), at(-100, 20))
    assert way_ids(graph, path) == [1, 3, 2]
    assert path.seconds == pytest.approx(200 / (40 / 3.6) + 20 / (24 / 3.6), abs=.1)


@pytest.mark.parametrize("bend", ["c", "cd"])
def test_sharp_bend_on_one_road_has_no_penalty(build, bend):
    nodes = {"w": (-300, 0), "a": (0, 0), "c": (200, 0), "d": (200, 20),
             "b": (0, 40), "y": (-300, 40), "t": (400, 0), "u": (400, 20)}
    big = {"highway": "primary", "oneway": "yes"}
    ways = {1: (f"wa{bend}by", big), 2: ("ab", {"maxspeed": "5"}), 3: ("yw", {}),
            4: ("ct", {}), 5: ("du", {}), 6: ("tu", {})}
    path = find_path(build(nodes, ways), at(-100, 0), at(-100, 40))
    assert way_ids(build(nodes, ways), path) == [1]


def test_uturn_link_has_no_penalty(build):
    nodes = {**DIVIDED, "g": (-50, 0), "h": (-50, 20)}
    big = {"highway": "primary", "name": "큰길", "oneway": "yes"}
    ways = divided() | {1: ("wgae", big), 2: ("xpbhy", big), 6: AROUND,
                        7: ("gh", {"highway": "primary_link", "oneway": "yes"})}
    path = find_path(build(nodes, ways), at(-100, 0), at(-100, 20))
    assert path.meters == pytest.approx(120, abs=1)


@pytest.mark.parametrize("origin, destination, expected", [
    ((0, -50), (-100, 20), [3, 2]),
    ((-100, 0), (0, 10), [1, 3]),
    ((-100, 0), (0, 80), [1, 3]),
    ((0, 10), (-100, 20), [3, 2]),
])
def test_ordinary_turns_on_divided_road(build, origin, destination, expected):
    graph = build(DIVIDED, divided() | {6: AROUND})
    path = find_path(graph, at(*origin), at(*destination))
    assert way_ids(graph, path) == expected


def test_private_road_is_excluded(build):
    graph = build(BLOCK, block(access="private"))
    path = find_path(graph, at(-100, 0), at(500, 0))
    assert way_ids(graph, path) == [3, 2, 4]


def test_deadline(build):
    graph = build(BLOCK, block())
    with pytest.raises(TimeoutError):
        find_path(graph, at(-100, 0), at(500, 0), deadline=time.monotonic() - 1)


def test_starts_on_oneway_that_only_leads_in(build):
    nodes = {**BLOCK, "x": (0, -200)}
    graph = build(nodes, {**block(), 5: ("xa", {"oneway": "yes"})})
    path = find_path(graph, at(0, -100), at(500, 0))
    assert way_ids(graph, path) == [5, 1, 4]
    assert path.meters == pytest.approx(600, abs=1)


def test_arrives_on_oneway_that_only_leads_out(build):
    nodes = {**BLOCK, "x": (0, -200)}
    graph = build(nodes, {**block(), 5: ("ax", {"oneway": "yes"})})
    path = find_path(graph, at(-100, 0), at(0, -150))
    assert way_ids(graph, path) == [3, 5]
    assert path.meters == pytest.approx(250, abs=1)


@pytest.mark.parametrize("names, origin, destination", [
    ("xa", at(0, -150), at(0, -50)),
    ("ax", at(0, -50), at(0, -150)),
])
def test_moves_within_one_way_dead_end(build, names, origin, destination):
    nodes = {**BLOCK, "x": (0, -200)}
    graph = build(nodes, {**block(), 5: (names, {"oneway": "yes"})})
    path = find_path(graph, origin, destination)
    assert way_ids(graph, path) == [5]
    assert path.meters == pytest.approx(100, abs=1)


def test_unreachable_oneway_uses_nearest_reachable_road(build):
    nodes = {**BLOCK, "x": (0, -200)}
    graph = build(nodes, {**block(), 5: ("xa", {"oneway": "yes"})})
    path = find_path(graph, at(0, -50), at(0, -150))
    assert path.points[-1] == pytest.approx(at(0, 0))


def test_deadline_applies_while_snapping(build):
    graph = build(BLOCK, block())
    with pytest.raises(TimeoutError):
        find_path(graph, at(200, -305), at(500, 0), deadline=time.monotonic() - 1)


@pytest.mark.parametrize("tags", [
    {"highway": "motorway"}, {"junction": "roundabout"},
])
def test_explicit_two_way_beats_default_oneway(build, tags):
    default = build(BLOCK, block(**tags))
    assert way_ids(default, find_path(default, at(500, 0), at(-100, 0))) == [4, 2, 3]
    two_way = build(BLOCK, block(**tags, oneway="no"))
    assert way_ids(two_way, find_path(two_way, at(500, 0), at(-100, 0))) == [4, 1, 3]


def test_deadline_passed_during_search_is_not_returned(build, monkeypatch):
    graph = build(BLOCK, block())
    make_path = engine._make_path
    now = [0.0]

    def finish_late(*args):
        now[0] = 2.0
        return make_path(*args)

    monkeypatch.setattr(engine.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(engine, "_make_path", finish_late)
    with pytest.raises(TimeoutError):
        find_path(graph, at(-100, 0), at(500, 0), deadline=1.0)


def test_deadline_applies_while_checking_one_way_ends(build):
    nodes = {**BLOCK, "x": (0, -200)}
    graph = build(nodes, {**block(), 5: ("xa", {"oneway": "yes"})})
    start = next(e.id for e in graph.edges if e.way_id == 5)
    with pytest.raises(TimeoutError):
        engine._connects_outside_main(graph, {start: 0.5}, {}, time.monotonic() - 1)


CROSS = {"w": (-300, 0), "o": (0, 0), "e": (300, 0), "n": (0, 300), "s": (0, -2000),
         "k": (300, 300)}
CROSS_WAYS = {1: ("wo", {}), 2: ("on", {}), 3: ("oe", {}), 4: ("os", {}),
              5: ("ekn", {})}


def test_no_left_turn(build):
    west, north = at(-100, 0), at(0, 200)
    free = build(CROSS, CROSS_WAYS)
    assert way_ids(free, find_path(free, west, north, 90)) == [1, 2]
    graph = build(CROSS, CROSS_WAYS, restrictions=[("no_left_turn", 1, "o", 2)])
    assert way_ids(graph, find_path(graph, west, north, 90)) == [1, 3, 5, 2]
    assert way_ids(graph, find_path(graph, at(0, -100), north, 0)) == [4, 2]


def test_only_straight_on(build):
    graph = build(CROSS, CROSS_WAYS, restrictions=[("only_straight_on", 1, "o", 3)])
    west = at(-100, 0)
    assert way_ids(graph, find_path(graph, west, at(200, 0), 90)) == [1, 3]
    assert way_ids(graph, find_path(graph, west, at(0, 200), 90)) == [1, 3, 5, 2]
    south = find_path(graph, west, at(0, -200), 90)
    assert way_ids(graph, south) == [1, 3, 5, 2, 4]


def test_no_u_turn_does_not_block_going_straight(build):
    ways = {1: ("woe", {}), 2: ("on", {}), 3: ("os", {})}
    graph = build(CROSS, ways, restrictions=[("no_u_turn", 1, "o", 1)])
    path = find_path(graph, at(-100, 0), at(200, 0), 90)
    assert path.meters == pytest.approx(300, abs=1)


VIA = {"w": (-300, 0), "a": (0, 0), "b": (100, 0), "e": (400, 0), "s": (0, -2000),
       "n": (100, 300), "k": (400, 300), "t": (100, -2000)}
VIA_WAYS = {1: ("wa", {}), 2: ("ab", {}), 3: ("be", {}), 4: ("sa", {}),
            5: ("bn", {}), 6: ("ekn", {}), 7: ("bt", {})}


@pytest.mark.parametrize("kind, to", [("no_left_turn", 5), ("only_straight_on", 3)])
def test_restriction_across_roads(build, kind, to):
    graph = build(VIA, VIA_WAYS, restrictions=[(kind, 1, [2], to)])
    north = at(100, 200)
    assert way_ids(graph, find_path(graph, at(-100, 0), north, 90)) == [1, 2, 3, 6, 5]
    assert way_ids(graph, find_path(graph, at(0, -100), north, 0)) == [4, 2, 5]
    assert way_ids(graph, find_path(graph, at(-100, 0), at(200, 0), 90)) == [1, 2, 3]


def test_only_restriction_across_roads_blocks_leaving_early(build):
    graph = build(VIA, VIA_WAYS, restrictions=[("only_straight_on", 1, [2], 3)])
    south = at(0, -500)
    assert way_ids(graph, find_path(graph, at(-100, 0), south, 90)) == [
        1, 2, 3, 6, 5, 2, 4]
    assert way_ids(graph, find_path(graph, at(50, 0), south, 270)) == [2, 4]


@pytest.mark.parametrize("via", [{2: "amb"}, {2: "amc", 8: "cb"}])
def test_only_restriction_blocks_leaving_via_early(build, via):
    nodes = {**VIA, "m": (50, 0), "c": (75, 0), "x": (50, -2000)}
    ways = VIA_WAYS | {way_id: (names, {}) for way_id, names in via.items()}
    graph = build(nodes, ways | {9: ("mx", {})},
                  restrictions=[("only_straight_on", 1, list(via), 3)])
    side, north = at(50, -500), at(100, 200)
    there = list(via)
    assert way_ids(graph, find_path(graph, at(-100, 0), side, 90)) == [
        1, *there, 3, 6, 5, *there[::-1], 9]
    assert way_ids(graph, find_path(graph, at(50, -50), north, 0)) == [9, *there, 5]
    assert way_ids(graph, find_path(graph, at(20, 0), side, 90)) == [2, 9]


def turns_at_o(graph, start):
    names = dict(enumerate(CROSS, 1))
    into = next(e.id for e in graph.edges
                if (names[e.start], names[e.end]) == (start, "o"))
    return {names[graph.edges[i].end] for i in graph.next_edges[into]}


def test_only_u_turn(build):
    graph = build(CROSS, CROSS_WAYS, restrictions=[("only_u_turn", 1, "o", 1)])
    assert turns_at_o(graph, "w") == {"w"}
    assert turns_at_o(graph, "n") == {"w", "e", "s"}


def test_restriction_order_does_not_matter(build):
    rules = [("only_straight_on", 1, "o", 3), ("only_u_turn", 1, "o", 1)]
    for restrictions in (rules, rules[::-1]):
        assert turns_at_o(build(CROSS, CROSS_WAYS, restrictions=restrictions), "w") == set()


def test_only_u_turn_does_not_go_straight_on_the_same_road(build):
    ways = {1: ("woe", {}), 2: ("on", {}), 4: ("os", {}), 5: ("ekn", {})}
    graph = build(CROSS, ways, restrictions=[("only_u_turn", 1, "o", 1)])
    assert turns_at_o(graph, "w") == {"w"}


def test_restriction_across_two_roads_split_by_a_side_street(build):
    nodes = {**VIA, "m": (50, 0), "c": (75, 0), "x": (50, -2000)}
    ways = VIA_WAYS | {2: ("amc", {}), 8: ("cb", {}), 9: ("mx", {})}
    graph = build(nodes, ways, restrictions=[("no_left_turn", 1, [2, 8], 5)])
    north = at(100, 200)
    assert way_ids(graph, find_path(graph, at(-100, 0), north, 90)) == [
        1, 2, 8, 3, 6, 5]
    assert way_ids(graph, find_path(graph, at(50, -50), north, 0)) == [9, 2, 8, 5]


def test_restriction_does_not_open_uturn(build):
    nodes = {"w": (-300, 0), "a": (0, 0), "n": (0, 300)}
    graph = build(nodes, {1: ("wa", {}), 2: ("an", {})},
                  restrictions=[("no_left_turn", 1, "a", 2)])
    corner = next(e.end for e in graph.edges if e.way_id == 1 and e.end != 1)
    into = next(e.id for e in graph.edges if e.way_id == 1 and e.end == corner)
    assert graph.next_edges[into] == []
    first = find_path(graph, at(-250, 0), at(-100, 0), 90)
    assert first.end.edge_id == into
    assert find_path(graph, first.end, at(-200, 0)) is None


def test_conditional_restriction_always_applies(build):
    rule = ("no_left_turn @ (07:00-09:00)", 1, "o", 2, "restriction:conditional")
    graph = build(CROSS, CROSS_WAYS, restrictions=[rule])
    path = find_path(graph, at(-100, 0), at(0, 200), 90)
    assert way_ids(graph, path) == [1, 3, 5, 2]


def test_conditional_restriction_next_to_a_plain_one(build):
    rules = {"restriction": "no_right_turn",
             "restriction:conditional": "no_left_turn @ (07:00-09:00)"}
    graph = build(CROSS, CROSS_WAYS, restrictions=[(rules, 1, "o", 2)])
    path = find_path(graph, at(-100, 0), at(0, 200), 90)
    assert way_ids(graph, path) == [1, 3, 5, 2]
    rules["restriction"] = "only_straight_on"
    rules["restriction:conditional"] = "no_straight_on @ (07:00-09:00)"
    graph = build(CROSS, CROSS_WAYS, restrictions=[(rules, 1, "o", 3)])
    assert turns_at_o(graph, "w") == set()


def test_restriction_to_missing_road_is_skipped(build):
    graph = build(CROSS, CROSS_WAYS, restrictions=[("only_straight_on", 1, "o", 99)])
    path = find_path(graph, at(-100, 0), at(0, 200), 90)
    assert way_ids(graph, path) == [1, 2]


@pytest.mark.parametrize("limit, kmh", [("200", 30), ("110", 110), ("0", 30)])
def test_bad_maxspeed(build, limit, kmh):
    graph = build(BLOCK, block(maxspeed=limit))
    edge = next(e for e in graph.edges if e.way_id == 1)
    assert edge.meters / edge.seconds == pytest.approx(kmh * SPEED_RATIO / 3.6)


def town(build):
    nodes = {f"{c}{r}": (c * 150, r * 150) for c in range(4) for r in range(4)}
    nodes |= {"d1": (300, 320), "d2": (450, 320), "z": (225, 225)}
    names = {name: chr(0x100 + i) for i, name in enumerate(nodes)}
    pick = random.Random(7)
    ways = {}
    for c in range(4):
        for r in range(4):
            for c2, r2 in ((c + 1, r), (c, r + 1)):
                if c2 < 4 and r2 < 4:
                    tags = pick.choice([{}, {}, {"highway": "service"},
                                        {"highway": "primary"}, {"oneway": "yes"}])
                    ends = names[f"{c}{r}"] + names[f"{c2}{r2}"]
                    ways[len(ways) + 1] = (ends, tags)
    big = {"highway": "primary", "oneway": "yes"}
    ways[100] = (names["32"] + names["22"], big)
    ways[101] = (names["d1"] + names["d2"], big)
    ways[102] = (names["22"] + names["d1"], {})
    ways[103] = (names["32"] + names["d2"], {})
    ways[104] = (names["22"] + names["z"], {"highway": "service"})
    rules = [("no_left_turn", 5, names["11"], 7), ("no_u_turn", 100, [102], 101)]
    return build({names[n]: p for n, p in nodes.items()}, ways, restrictions=rules)


def test_astar_matches_dijkstra(build):
    graph = town(build)
    assert graph.turn_states and graph.uturns
    spots = [at(x, y) for x, y in [(75, 20), (225, 225), (375, 310), (700, 700),
                                   (20, 400), (375, 290), (-90, -120), (600, 75)]]
    middles = [engine.cut(edge, 0.5, 1)[0] for edge in graph.edges]
    pairs = [(a, b) for a in middles for b in middles]
    pairs += [(a, b) for a in spots for b in spots + middles]
    for origin, destination in pairs:
        fast = find_path(graph, origin, destination)
        plain = find_path(graph, origin, destination, use_astar=False)
        assert (fast is None) == (plain is None)
        if fast:
            assert fast.seconds == pytest.approx(plain.seconds, abs=1e-6)


def test_continues_from_waypoint(build):
    graph = build({"w": (0, 0), "e": (1000, 0)}, {1: ("we", {})})
    first = find_path(graph, at(300, 0), at(500, 0))
    ahead = find_path(graph, first.end, at(800, 0))
    assert ahead.meters == pytest.approx(300, abs=1)
    assert ahead.points[0] == pytest.approx(first.points[-1])
    behind = find_path(graph, first.end, at(400, 0))
    assert behind.meters == pytest.approx(500 + 600, abs=1)
    same = find_path(graph, first.end, at(500, 0))
    assert same.meters == pytest.approx(0, abs=.01)


STUB = {"w": (-300, 0), "a": (0, 0), "e": (300, 0), "m": (0, 110), "s": (0, 130),
        "x": (40, 110)}


@pytest.mark.parametrize("highway, side, to, meters, turned", [
    ("service", {}, (200, 0), 300, True),
    ("service", {4: ("mx", {"highway": "service"})}, (200, 0), 300, True),
    ("service", {}, (0, 50), 50, True),
    ("service", {}, (0, 120), 20, False),
    ("residential", {}, (200, 0), 360, False),
])
def test_turns_at_stop_before_dead_end(build, highway, side, to, meters, turned):
    graph = build(STUB, {1: ("wa", {}), 2: ("ae", {}),
                         3: ("ams", {"highway": highway})} | side)
    first = find_path(graph, at(-200, 0), at(0, 100), 90)
    path = find_path(graph, first.end, at(*to))
    assert path.meters == pytest.approx(meters, abs=1)
    assert path.points[0] == first.points[-1]
    assert path.turns_at_start is turned
    seconds = find_path(graph, first.end, at(*to), use_astar=False).seconds
    assert path.seconds == pytest.approx(seconds)


def test_waypoint_does_not_reset_restriction(build):
    graph = build(VIA, VIA_WAYS, restrictions=[("no_left_turn", 1, [2], 5)])
    first = find_path(graph, at(-100, 0), at(50, 0), 90)
    path = find_path(graph, first.end, at(100, 200))
    assert way_ids(graph, path) == [2, 3, 6, 5]


def test_waypoint_does_not_reset_uturn_penalty(build):
    back = {"highway": "primary", "name": "큰길", "oneway": "yes"}
    graph = build(DIVIDED, divided() | {2: ("xpby", back), 6: AROUND})
    first = find_path(graph, at(-100, 0), at(0, 10))
    assert way_ids(graph, find_path(graph, first.end, at(-100, 20))) == [3, 6, 2]


VERSION_NODES = {"a": (0, 0), "m": (200, 50), "b": (400, 0), "c": (800, 0)}
VERSION_WAYS = {1: ("amb", {"highway": "primary"}), 2: ("bc", {})}


def test_version_follows_every_point_and_order(build, tmp_path):
    graph = build(VERSION_NODES, VERSION_WAYS)
    assert build(VERSION_NODES, VERSION_WAYS).version == graph.version
    code = ("import sys; from navigation.graph import load_graph; "
            "print(load_graph(sys.argv[1]).version)")
    other = subprocess.run([sys.executable, "-c", code, str(tmp_path / "roads.osm")],
                           capture_output=True, text=True, check=True,
                           env={**os.environ, "PYTHONHASHSEED": "7"})
    assert other.stdout.strip() == graph.version
    moved = build({**VERSION_NODES, "m": (200, 51)}, VERSION_WAYS)
    swapped = build(VERSION_NODES, dict(reversed(VERSION_WAYS.items())))
    assert len({graph.version, moved.version, swapped.version}) == 3


def test_edges_keep_road_kind_and_signal_time(build):
    graph = build({"a": (0, 0), "m": (200, 0), "n": (300, 0), "b": (400, 0)},
                  {1: ("amnb", {"highway": "primary", "oneway": "yes"})}, signals="mn")
    edge, = graph.edges
    assert (edge.highway, edge.signal_seconds) == ("primary", 4)
    assert edge.seconds == pytest.approx(400 / (50 * .8 / 3.6) + 4, abs=.1)


def timetable(graph, kmh):
    seconds = graph.edges.seconds[:]
    pieces, top_speed = {}, graph.top_speed
    for edge_id, parts in kmh.items():
        edge = graph.edges[edge_id]
        pieces[edge_id] = tuple((b, f, edge.meters * (f - b) * 3.6 / speed)
                                for b, f, speed in parts)
        seconds[edge_id] = sum(part[2] for part in pieces[edge_id])
        top_speed = max(top_speed, *(speed / 3.6 for _, _, speed in parts))
    return Traffic("t", graph.version, seconds, pieces, top_speed,
                   datetime(2026, 12, 27, 12, 35, tzinfo=timezone.utc))


def random_timetable(graph, seed):
    pick = random.Random(seed)
    kmh = {}
    for edge in pick.sample(graph.edges, len(graph.edges) * 2 // 3):
        marks = [0, *sorted(pick.uniform(.05, .95) for _ in range(pick.choice([0, 1, 2]))), 1]
        kmh[edge.id] = [(b, f, pick.choice([3, 10, 40, 150])) for b, f in zip(marks, marks[1:])]
    return timetable(graph, kmh)


def middles(graph):
    spots = [engine.cut(edge, 0.3, 1)[0] for edge in graph.edges]
    return [(a, b) for a in spots for b in spots]


def test_fixed_timetable_changes_nothing(build):
    graph = town(build)
    for pair in middles(graph):
        assert find_path(graph, *pair, traffic=timetable(graph, {})) == find_path(graph, *pair)


def test_avoids_jammed_road(build):
    graph = build(BLOCK, block())
    assert way_ids(graph, find_path(graph, at(-100, 0), at(500, 0))) == [3, 1, 4]
    jammed = {e.id: [(0, 1, 5)] for e in graph.edges if e.way_id == 1}
    path = find_path(graph, at(-100, 0), at(500, 0), traffic=timetable(graph, jammed))
    assert way_ids(graph, path) == [3, 2, 4]


@pytest.mark.parametrize("start, to, seconds", [
    (100, 200, 10), (300, 400, 40), (100, 300, 10 + 40), (250, 150, 12), (400, 0, 48)])
def test_only_the_driven_part_counts(build, start, to, seconds):
    graph = build({"a": (0, 0), "b": (400, 0)}, {1: ("ab", {})})
    east = next(e.id for e in graph.edges if e.points[0][1] < e.points[-1][1])
    traffic = timetable(graph, {east: [(0, .5, 36), (.5, 1, 9)], 1 - east: [(0, 1, 30)]})
    path = find_path(graph, at(start, 0), at(to, 0), traffic=traffic)
    assert path.seconds == pytest.approx(seconds, abs=.1)


@pytest.mark.parametrize("seed", range(4))
def test_traffic_costs_agree_everywhere(build, monkeypatch, seed):
    graph = town(build)
    traffic = random_timetable(graph, seed)
    popped, pop = [], engine.heapq.heappop
    monkeypatch.setattr(engine.heapq, "heappop",
                        lambda queue: popped.append(pop(queue)) or popped[-1])
    for origin, destination in middles(graph):
        fast = find_path(graph, origin, destination, traffic=traffic)
        cost = popped[-1][4]
        plain = find_path(graph, origin, destination, traffic=traffic, use_astar=False)
        assert (fast is None) == (plain is None)
        if not fast:
            continue
        assert cost == pytest.approx(popped[-1][4], abs=1e-6)
        penalties = (cost - fast.seconds) / 60
        assert penalties == pytest.approx(round(penalties), abs=1e-6) and penalties > -.1
        assert fast.seconds == pytest.approx(driven(graph, traffic, origin, fast), abs=1e-6)


def driven(graph, traffic, origin, path):
    ids = path.edge_ids
    begins = [engine._project(graph.edges[ids[0]].points, origin)[1]] + [0] * (len(ids) - 1)
    ends = [1] * (len(ids) - 1) + [path.end.fraction]
    return sum(map(traffic.between, ids, begins, ends))


def test_fast_first_piece_of_the_last_road(build):
    nodes = {"a": (0, 0), "b": (0, 1000), "c": (1000, 0), "d": (1000, 1000),
             "s": (-100, 0)}
    way = {"oneway": "yes"}
    graph = build(nodes, {1: ("sa", way), 2: ("ab", way), 3: ("bd", way), 4: ("ac", way),
                          5: ("cd", way), 6: ("ds", way)})
    last = next(e.id for e in graph.edges if e.way_id == 5)
    traffic = timetable(graph, {last: [(0, .9, 150), (.9, 1, 2)]})
    to = at(1000, 850)
    fast = find_path(graph, at(-50, 0), to, traffic=traffic)
    plain = find_path(graph, at(-50, 0), to, traffic=traffic, use_astar=False)
    assert way_ids(graph, fast) == way_ids(graph, plain) == [1, 4, 5]
    assert fast.seconds == plain.seconds


def test_traffic_continues_from_waypoint(build):
    graph = build(BLOCK, block())
    ab = next(e.id for e in graph.edges if e.way_id == 1 and e.points[0][1] < e.points[-1][1])
    traffic = timetable(graph, {ab: [(0, .5, 36), (.5, 1, 9)]})
    first = find_path(graph, at(-100, 0), at(100, 0), 90, traffic=traffic)
    path = find_path(graph, first.end, at(300, 0), traffic=traffic)
    assert path.seconds == pytest.approx(10 + 40, abs=.1)


def test_traffic_when_turning_at_the_stop(build):
    graph = build(STUB, {1: ("wa", {}), 2: ("ae", {}), 3: ("ams", {"highway": "service"})})
    first = find_path(graph, at(-200, 0), at(0, 100), 90)
    traffic = random_timetable(graph, 5)
    path = find_path(graph, first.end, at(200, 0), traffic=traffic)
    assert path.turns_at_start
    assert path.seconds == pytest.approx(
        driven(graph, traffic, first.points[-1], path), abs=1e-6)


@pytest.mark.parametrize("seed", [None, 0, 1, 2, 3])
def test_searching_back_matches_one_by_one(build, seed):
    graph = town(build)
    traffic = None if seed is None else random_timetable(graph, seed)
    pick = random.Random(seed)
    spots = sorted({spot for pair in middles(graph) for spot in pair})
    spots += [at(75, 20), at(-90, -120), at(600, 75), at(5000, 0)]
    missing = 0
    for destination in spots:
        origins = [(spot, pick.choice([None, 0, 90, 180, 270])) for spot in spots]
        found = dict(find_paths_to(graph, origins, destination, traffic=traffic))
        assert sorted(found) == list(range(len(origins)))
        for number, (origin, heading) in enumerate(origins):
            alone = find_path(graph, origin, destination, heading, traffic=traffic)
            assert (found[number] is None) == (alone is None)
            missing += alone is None
            if alone:
                assert found[number].seconds == pytest.approx(alone.seconds, abs=1e-6)
    assert missing


def test_searching_back_gives_near_ones_first_and_stops_in_time(build, monkeypatch):
    graph = build(BLOCK, block())
    origins = [(at(-250, 0), None), (at(400, 0), None), (at(100, 0), None)]
    assert [number for number, _ in find_paths_to(graph, origins, at(500, 0))] == [1, 2, 0]
    with pytest.raises(TimeoutError):
        list(find_paths_to(graph, origins, at(500, 0), deadline=time.monotonic() - 1))


def test_previous_states_are_the_next_states_reversed(build):
    graph = town(build)
    count, states = len(graph.edges), len(graph.edges) + len(graph.turn_states)
    onward = {(state, following) for state in range(states)
              for following in graph.turns.get(
                  state, graph.next_edges[state] if state < count else ())}
    assert onward == {(before, state) for state in range(states)
                      for before in graph.prev_states[state]}


def test_far_driver_does_not_hold_back_a_near_one_on_another_road(build, monkeypatch):
    # 태울 곳은 한 방향 진입로 위라서, 진입로에 있는 기사와 큰길에 있는 기사의 도착 도로가 다르다
    graph = build({"w": (-4000, 0), "o": (0, 0), "e": (500, 0), "s": (0, -300)},
                  {1: ("woe", {}), 2: ("so", {"oneway": "yes"})})
    monkeypatch.setattr(engine, "CHECK_EVERY", 1)
    origins, pickup = [(at(-3900, 0), None), (at(0, -200), None)], at(0, -30)
    far, near = [engine._snap_both(graph, origin, engine._snap_end(graph, pickup, None), None, None)[1]
                 for origin, _ in origins]
    assert far != near
    assert [number for number, _ in find_paths_to(graph, origins, pickup)] == [1, 0]


def test_searching_back_drops_a_path_finished_too_late(build, monkeypatch):
    graph = build(BLOCK, block())
    now, make = [0.0], engine._make_path

    def slow(*args):
        now[0] = 2.0
        return make(*args)

    monkeypatch.setattr(engine.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(engine, "_make_path", slow)
    with pytest.raises(TimeoutError):
        next(find_paths_to(graph, [(at(400, 0), None)], at(500, 0), deadline=1.0))
