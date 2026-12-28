import csv
import hashlib
import json
import random

import pytest

from test_nav_engine import at, build  # noqa: F401
from tools.match_traffic import Link, match_roads, read_links, write_files


def link(link_id, *points, name="", rank="104", nodes=("", "")):
    return Link(link_id, name, rank, *nodes, tuple(at(*p) for p in points))


def pieces(graph, found, way_id, forward=True):
    ids = [e.id for e in graph.edges if e.way_id == way_id]
    return [(i, round(b, 2), round(f, 2)) for i, b, f in found.get(ids[0 if forward else 1], ())]


STRAIGHT = {"a": (0, 0), "b": (400, 0)}


def test_each_direction_gets_its_own_link(build):  # noqa: F811
    graph = build(STRAIGHT, {1: ("ab", {"highway": "primary"})})
    found = match_roads(graph, [link("east", (0, -6), (400, -6)),
                                link("west", (400, 6), (0, 6))]).pieces
    assert pieces(graph, found, 1) == [("east", 0, 1)]
    assert pieces(graph, found, 1, forward=False) == [("west", 0, 1)]


def test_parallel_roads_follow_the_name(build):  # noqa: F811
    tags = {"highway": "primary", "oneway": "yes"}
    nodes = {**STRAIGHT, "c": (0, 20), "d": (400, 20)}
    graph = build(nodes, {1: ("ab", {**tags, "name": "올림픽로"}),
                          2: ("cd", {**tags, "name": "올림픽대로"})})
    links = [link("big", (0, 8), (400, 8), name="올림픽대로"),
             link("small", (0, 12), (400, 12), name="올림픽로")]
    found = match_roads(graph, links).pieces
    assert pieces(graph, found, 1) == [("small", 0, 1)]
    assert pieces(graph, found, 2) == [("big", 0, 1)]


def test_unnamed_parallel_links_are_left_out(build):  # noqa: F811
    graph = build(STRAIGHT, {1: ("ab", {"highway": "primary", "oneway": "yes"})})
    links = [link("one", (0, 10), (400, 10)), link("two", (0, -10), (400, -10))]
    assert match_roads(graph, links).pieces == {}


def test_one_link_is_not_shared_by_parallel_roads(build):  # noqa: F811
    nodes = {**STRAIGHT, "c": (0, 15), "d": (400, 15)}
    graph = build(nodes, {
        1: ("ab", {"highway": "primary", "oneway": "yes", "name": "테헤란로"}),
        2: ("cd", {"highway": "residential", "oneway": "yes"})})
    found = match_roads(graph, [link("main", (0, 4), (400, 4), name="테헤란로")]).pieces
    assert pieces(graph, found, 1) == [("main", 0, 1)]
    assert pieces(graph, found, 2) == []


def test_crossing_road_is_not_matched(build):  # noqa: F811
    graph = build(STRAIGHT, {1: ("ab", {"highway": "primary"})})
    assert match_roads(graph, [link("over", (200, -200), (200, 200))]).pieces == {}


def test_detour_is_not_matched_to_a_straight_link(build):  # noqa: F811
    nodes = {"a": (0, 0), "p": (0, 150), "q": (400, 150), "b": (400, 0)}
    graph = build(nodes, {1: ("apqb", {"highway": "primary"})})
    assert match_roads(graph, [link("line", (0, 0), (400, 0))]).pieces == {}
    graph = build(STRAIGHT, {1: ("ab", {"highway": "primary"})})
    bent = link("bent", (0, 0), (150, 0), (150, 150), (250, 150), (250, 0), (400, 0))
    assert match_roads(graph, [bent]).pieces == {}


def test_long_link_covers_many_roads(build):  # noqa: F811
    nodes = {"a": (0, 0), "b": (200, 0), "c": (500, 0), "d": (600, 0),
             "x": (200, 300), "y": (500, 300)}
    graph = build(nodes, {1: ("abcd", {"highway": "primary", "oneway": "yes"}),
                          2: ("bx", {}), 3: ("cy", {})})
    found = match_roads(graph, [link("long", (0, 3), (600, 3))]).pieces
    ids = [e.id for e in graph.edges if e.way_id == 1]
    assert [found[i] for i in ids] == [(("long", 0.0, 1.0),)] * 3


def test_road_is_split_between_two_links(build):  # noqa: F811
    graph = build(STRAIGHT, {1: ("ab", {"highway": "primary", "oneway": "yes"})})
    first = link("first", (-100, 3), (160, 3))
    second = link("second", (160, 3), (500, 3))
    found = match_roads(graph, [second, first]).pieces
    assert pieces(graph, found, 1) == [("first", 0, .4), ("second", .4, 1)]


def test_overlapping_links_are_left_out(build):  # noqa: F811
    graph = build(STRAIGHT, {1: ("ab", {"highway": "primary", "oneway": "yes"})})
    result = match_roads(graph, [link("first", (0, 3), (280, 3)),
                                 link("second", (120, 3), (400, 3))])
    assert result.pieces == {}
    assert result.unclear == 1


def test_small_overlap_is_split_only_where_links_join(build):  # noqa: F811
    graph = build(STRAIGHT, {1: ("ab", {"highway": "primary", "oneway": "yes"})})
    first, second = [(0, 3), (208, 3)], [(192, 3), (400, 3)]
    joined = [link("first", *first, nodes=("a", "m")), link("second", *second, nodes=("m", "b"))]
    found = match_roads(graph, joined).pieces
    assert pieces(graph, found, 1) == [("first", 0, .5), ("second", .5, 1)]
    apart = [link("first", *first, nodes=("a", "m")), link("second", *second, nodes=("n", "b"))]
    assert match_roads(graph, apart).pieces == {}


def test_unclear_piece_is_left_out_but_the_rest_stays(build):  # noqa: F811
    graph = build(STRAIGHT, {1: ("ab", {"highway": "primary", "oneway": "yes"})})
    links = [link("clear", (0, 3), (320, 3), nodes=("a", "m")),
             link("left", (320, 6), (400, 6), nodes=("m", "b")),
             link("right", (320, -6), (400, -6), nodes=("m", "c"))]
    result = match_roads(graph, links)
    assert pieces(graph, result.pieces, 1) == [("clear", 0, .8)]
    assert result.unclear == 0


def test_short_cover_is_left_out(build):  # noqa: F811
    graph = build(STRAIGHT, {1: ("ab", {"highway": "primary", "oneway": "yes"})})
    assert match_roads(graph, [link("part", (0, 3), (260, 3))]).pieces == {}
    found = match_roads(graph, [link("part", (0, 3), (300, 3))]).pieces
    assert pieces(graph, found, 1) == [("part", 0, .75)]


def test_only_nearby_links_are_compared(build):  # noqa: F811
    graph = build(STRAIGHT, {1: ("ab", {"highway": "primary"})})
    near = [link("east", (0, -6), (400, -6))]
    far = [link(str(i), (5000 + i * 50, 5000), (5040 + i * 50, 5000)) for i in range(500)]
    assert match_roads(graph, near + far).compared == match_roads(graph, near).compared


def test_reads_links_and_writes_checked_files(build, tmp_path):  # noqa: F811
    lines = tmp_path / "links.geojsonl"
    coordinates = [[[p[1], p[0]] for p in (at(0, 0), at(400, 0))]]
    lines.write_text(json.dumps({
        "type": "Feature", "geometry": {"type": "MultiLineString", "coordinates": coordinates},
        "properties": {"LINK_ID": "123", "ROAD_NAME": "-", "ROAD_RANK": "104",
                       "F_NODE": "7", "T_NODE": "8"}}) + "\n")
    links = read_links(str(lines))
    assert links == [Link("123", "", "104", "7", "8", (at(0, 0), at(400, 0)))]
    graph = build(STRAIGHT, {1: ("ab", {"highway": "primary"})})
    source = tmp_path / "source.shp"
    source.write_bytes(b"link")
    write_files(graph, match_roads(graph, links), str(tmp_path / "roads.osm"),
                "2026-12-17", [str(source)], str(tmp_path / "out"))
    text = (tmp_path / "out.csv").read_bytes()
    rows = list(csv.DictReader(text.decode().splitlines()))
    assert [(r["edge_id"], r["link_id"], r["begin"], r["finish"]) for r in rows] == [
        ("0", "123", "0.0", "1.0")]
    info = json.loads((tmp_path / "out.json").read_text())
    osm = (tmp_path / "roads.osm").read_bytes()
    assert info["graph_version"] == graph.version
    assert info["osm_sha256"] == hashlib.sha256(osm).hexdigest()
    assert info["links_sha256"] == hashlib.sha256(text).hexdigest()
    assert info["nodelink_version"] == "2026-12-17"
    assert info["nodelink_sha256"] == {"source.shp": hashlib.sha256(b"link").hexdigest()}
    assert info["limits"]["max_meters"] > 0 and info["created_at"]


def test_elevated_road_does_not_take_the_street_below(build):  # noqa: F811
    graph = build(STRAIGHT, {1: ("ab", {"highway": "trunk", "oneway": "yes", "name": "내부순환로"})})
    street = link("street", (0, 4), (400, 4), name="정릉로")
    assert match_roads(graph, [street]).pieces == {}
    ring = link("ring", (0, 12), (400, 12), name="내부순환도로", rank="102")
    assert pieces(graph, match_roads(graph, [street, ring]).pieces, 1) == [("ring", 0, 1)]
    below = build(STRAIGHT, {1: ("ab", {"highway": "primary", "oneway": "yes", "name": "정릉로"})})
    assert match_roads(below, [ring]).pieces == {}


@pytest.mark.parametrize("name, expected", [("", []), ("성내천로", [("main", 0, 1)])])
def test_limits_are_tighter_without_the_same_name(build, name, expected):  # noqa: F811
    branch = {"a": (0, 0), "b": (60, 28)}
    graph = build(branch, {1: ("ab", {"oneway": "yes", "name": name})})
    main = link("main", (-100, 10), (200, 10), name="성내천로")
    assert pieces(graph, match_roads(graph, [main]).pieces, 1) == expected
    graph = build(STRAIGHT, {1: ("ab", {"highway": "primary", "oneway": "yes", "name": name})})
    far = link("main", (0, 15), (400, 15), name="성내천로")
    assert pieces(graph, match_roads(graph, [far]).pieces, 1) == expected


def test_bridge_with_another_name_is_matched(build):  # noqa: F811
    graph = build(STRAIGHT, {1: ("ab", {"highway": "primary", "oneway": "yes", "name": "잠실대교"})})
    found = match_roads(graph, [link("bridge", (0, 4), (400, 4), name="송파대로", rank="103")])
    assert pieces(graph, found.pieces, 1) == [("bridge", 0, 1)]


@pytest.mark.parametrize("highway", ["residential", "service"])
def test_small_road_does_not_take_an_expressway_link(build, highway):  # noqa: F811
    graph = build(STRAIGHT, {1: ("ab", {"highway": highway, "oneway": "yes"})})
    assert match_roads(graph, [link("fast", (0, 5), (400, 5), rank="102")]).pieces == {}


def test_pieces_never_overlap_or_vanish(build):  # noqa: F811
    pick = random.Random(82)
    nodes, ways, links, east = {}, {}, [], 0
    for number in range(1, 301):
        length = pick.choice([1.5, 2, 3, 6, 20, 60])
        nodes |= {f"a{number}": (east, 0), f"b{number}": (east + length, 0)}
        ways[number] = ((f"a{number}", f"b{number}"), {"highway": "primary", "oneway": "yes"})
        marks = sorted(pick.uniform(-2, length + 2) for _ in range(pick.choice([1, 2, 3])))
        marks = [-30, *marks, length + 30]
        for i, (a, b) in enumerate(zip(marks, marks[1:])):
            links.append(link(f"{number}-{i}", (east + a - pick.uniform(0, 4), 3),
                              (east + b + pick.uniform(0, 4), 3),
                              nodes=(f"{number}-{i}", f"{number}-{i + 1}")))
        east += length + 100
    found = match_roads(build(nodes, ways), links).pieces
    assert len(found) > 200
    for parts in found.values():
        done = 0
        for _, begin, finish in parts:
            assert done <= begin < finish <= 1
            done = finish


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
def test_two_roads_alike_leave_the_link_out(build, order):  # noqa: F811
    nodes = {"a": (0, 5), "b": (400, 5), "c": (0, -5), "d": (400, -5), "e": (800, 5)}
    main = {"highway": "primary", "oneway": "yes"}
    roads = {1: ("ab", main), 2: ("cd", main)}
    graph = build(nodes, {i: roads[i] for i in order} | {3: ("be", main)})
    found = match_roads(graph, [link("one", (0, 0), (800, 0))]).pieces
    assert pieces(graph, found, 1) == pieces(graph, found, 2) == []
    assert pieces(graph, found, 3) == [("one", 0, 1)]
    named = {1: ("ab", {**main, "name": "큰길"}), 2: roads[2]}
    graph = build(nodes, {i: named[i] for i in order})
    found = match_roads(graph, [link("one", (0, 0), (400, 0), name="큰길")]).pieces
    assert pieces(graph, found, 1) == [("one", 0, 1)] and pieces(graph, found, 2) == []
