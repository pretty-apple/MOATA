import asyncio
import gzip
import hashlib
import json
import math
import threading
import time
from xml.sax.saxutils import quoteattr

import pytest

from dispatch.solo_sources import walker
from navigation import walking
from navigation.walking import find_walk_route
from tools.pack_walk import pack

LAT, LNG = 37.51, 127.1
FOOT = {"highway": "footway"}
NO_ROUTE = {"status": "NO_ROUTE", "walk_seconds": None, "polyline": None}


def at(north, east):
    return {"lat": LAT + north / 111_195, "lng": LNG + east / (111_195 * math.cos(math.radians(LAT)))}


def write_osm(path, nodes, ways):
    def tags(items):
        return "".join(f"<tag k={quoteattr(k)} v={quoteattr(v)}/>" for k, v in items.items())
    lines = ["<osm>"]
    for number, (place, *extra) in nodes.items():
        lines.append(f'<node id="{number}" lat="{place["lat"]:.7f}" lon="{place["lng"]:.7f}">{tags(extra[0] if extra else {})}</node>')
    for number, (refs, kind) in enumerate(ways, 1):
        lines.append(f'<way id="{number}">{"".join(f"<nd ref={quoteattr(str(r))}/>" for r in refs)}{tags(kind)}</way>')
    path.write_text("\n".join([*lines, "</osm>"]))
    return path


@pytest.fixture
def build(tmp_path, monkeypatch):
    def make(nodes, ways):
        out = tmp_path / "walk.json.gz"
        pack(write_osm(tmp_path / "roads.osm", nodes, ways), out)
        monkeypatch.setattr(walking, "MAP_FILE", out)
        return json.loads(gzip.decompress(out.read_bytes()))
    return make


def walk(here, pickup):
    found = asyncio.run(find_walk_route(here, pickup))
    if found and found["status"] == "OK":
        assert set(found) == {"status", "walk_seconds", "polyline", "crossing"}
        assert type(found["walk_seconds"]) is int
        assert len(found["polyline"]) >= 2
        assert all(set(p) == {"lat", "lng"} for p in found["polyline"])
    return found


def line_of(found):
    return [(p["lat"], p["lng"]) for p in found["polyline"]]


def near(place):
    return pytest.approx((place["lat"], place["lng"]), abs=2e-7)


STREET = {1: (at(0, 0),), 2: (at(0, 300),)}


def count_edges(build, tags, node=None):
    nodes = {**STREET, 3: (at(0, 600),), 4: (at(0, 900), node or {}), 5: (at(0, 1200),)}
    return len(build(nodes, [([1, 2, 3], FOOT), ([3, 4, 5], tags)])["edges"]) - 2


@pytest.mark.parametrize("tags", [
    *({"highway": kind} for kind in ("footway", "path", "pedestrian", "steps", "living_street", "residential",
                                     "service", "unclassified", "track", "road")),
    {"highway": "footway", "footway": "crossing"},
    {"highway": "cycleway", "foot": "designated"}, {"highway": "cycleway", "foot": "yes"},
    {"highway": "busway", "foot": "permissive"},
    {"highway": "service", "access": "private", "foot": "yes"},
    {"highway": "residential", "oneway": "yes"},
])
def test_walkable_ways_are_kept(build, tags):
    assert count_edges(build, tags) == 2


@pytest.mark.parametrize("tags", [
    *({"highway": kind + link, "sidewalk": "yes", "foot": "yes"}
      for kind in ("motorway", "trunk", "primary", "secondary", "tertiary") for link in ("", "_link")),
    *({"highway": "footway", "foot": foot} for foot in ("no", "private", "use_sidepath")),
    *({"highway": "footway", "access": access} for access in ("no", "private")),
    {"highway": "footway", "indoor": "yes"}, {"highway": "cycleway"},
    *({"highway": kind, "foot": "yes"} for kind in ("corridor", "elevator", "platform", "construction", "proposed")),
])
def test_other_ways_are_left_out(build, tags):
    assert count_edges(build, tags) == 0


@pytest.mark.parametrize("node, kept", [
    ({"barrier": "gate", "access": "private"}, 0), ({"barrier": "gate", "access": "no"}, 0),
    ({"foot": "no"}, 0), ({"foot": "private"}, 0), ({"barrier": "gate", "locked": "yes", "foot": "yes"}, 0),
    ({"barrier": "gate", "access": "private", "foot": "yes"}, 2), ({"barrier": "gate"}, 2),
])
def test_blocked_points_cut_the_way(build, node, kept):
    assert count_edges(build, FOOT, node) == kept


def test_way_leaving_the_area_is_not_joined_straight(build):
    outside = {"lat": walking.NORTH + 0.001, "lng": LNG}
    top = {"lat": walking.NORTH - 0.0005, "lng": LNG}
    beside = {"lat": walking.NORTH - 0.0005, "lng": LNG + 0.001}
    made = build({1: (top,), 2: (outside,), 3: (beside,), 4: ({**beside, "lng": LNG + 0.002},)},
                 [([1, 2, 3, 4], FOOT)])
    assert len(made["points"]) == 2 and len(made["edges"]) == 1


def test_only_the_largest_part_is_saved(build):
    nodes = {**STREET, 3: (at(500, 0),), 4: (at(500, 100),), 5: (at(500, 200),)}
    assert len(build(nodes, [([1, 2], FOOT), ([3, 4, 5], FOOT)])["points"]) == 3


def test_same_input_makes_the_same_bytes(tmp_path, monkeypatch):
    osm = write_osm(tmp_path / "roads.osm", {**STREET, 3: (at(80, 300),)}, [([3, 2, 1], FOOT), ([1, 2], FOOT)])
    outs = [tmp_path / "a.gz", tmp_path / "b.gz"]
    pack(osm, outs[0])
    monkeypatch.setattr(time, "time", lambda: 2_000_000_000)
    pack(osm, outs[1])
    assert outs[0].read_bytes() == outs[1].read_bytes()


def test_route_follows_the_way(build):
    build({**STREET, 3: (at(400, 300),)}, [([1, 2, 3], FOOT)])
    found = walk(at(0, 0), at(400, 300))
    assert found["status"] == "OK"
    assert found["walk_seconds"] == round(700 / 1.2)
    assert line_of(found) == [near(at(0, 0)), near(at(0, 300)), near(at(400, 300))]


def test_same_place_takes_no_time():
    place = at(0, 0)
    assert walk(place, dict(place)) == {"status": "OK", "walk_seconds": 0, "polyline": [place, place], "crossing": None}


def test_within_ten_meters_is_straight():
    here, pickup = at(0, 0), at(0, 9)
    assert walk(here, pickup) == {"status": "OK", "walk_seconds": round(9 / 1.2), "polyline": [here, pickup], "crossing": None}


def test_same_place_across_the_date_line():
    east, west = {"lat": 0, "lng": 180}, {"lat": 0, "lng": -180}
    assert walk(east, west) == {"status": "OK", "walk_seconds": 0, "polyline": [east, west], "crossing": None}


def test_both_places_on_the_same_spot_of_a_way(build):
    build(STREET, [([1, 2], FOOT)])
    found = walk(at(30, 150), at(-30, 150))
    assert found["walk_seconds"] == round(60 / 1.2)
    assert line_of(found) == [near(at(0, 150))] * 2


@pytest.mark.parametrize("off, status", [(149, "OK"), (151, "NO_ROUTE")])
def test_way_must_be_within_150_meters(build, off, status):
    build(STREET, [([1, 2], FOOT)])
    for pair in (at(off, 100), at(0, 200)), (at(0, 200), at(off, 100)):
        found = walk(*pair)
        assert found["status"] == status
        assert status == "OK" or found == NO_ROUTE


def test_ways_that_do_not_meet(build):
    made = build({**STREET, 3: (at(0, 600),), 4: (at(0, 900),)}, [([1, 2, 3, 4], FOOT)])
    made["edges"] = [edge for edge in made["edges"] if edge[:2] != [1, 2]]
    walking.MAP_FILE.write_bytes(gzip.compress(json.dumps(made).encode()))
    assert walk(at(0, 0), at(0, 900)) == NO_ROUTE


SECRET = {"lat": 37.5123456, "lng": 127.0876543}


def assert_no_place(text):
    assert not any(part in text for part in ("37.5", "127.0", "5123456", "0876543"))


@pytest.mark.parametrize("break_map", [
    lambda path: path.unlink(),
    lambda path: path.write_bytes(path.read_bytes()[:-9]),
    lambda path: path.write_bytes(b"not a map"),
    lambda path: path.write_bytes(gzip.compress(b"{}")),
])
def test_unreadable_map_is_none(build, caplog, break_map):
    build(STREET, [([1, 2], FOOT)])
    break_map(walking.MAP_FILE)
    assert walk(SECRET, at(0, 0)) is None
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    assert_no_place(caplog.text)


@pytest.mark.parametrize("outside", [{"lat": 37.4899, "lng": 127.1}, {"lat": 37.5401, "lng": 127.1},
                                     {"lat": 37.51, "lng": 127.0399}, {"lat": 37.51, "lng": 127.1501}])
def test_outside_the_area_is_none(build, caplog, outside):
    build(STREET, [([1, 2], FOOT)])
    assert walk(SECRET, outside) is None and walk(outside, SECRET) is None
    assert [r.levelname for r in caplog.records] == ["WARNING"] * 2
    assert_no_place(caplog.text)


def test_failed_calculation_is_none(build, caplog, monkeypatch):
    def fail(here, pickup):
        raise RuntimeError(f"{here} {pickup}")
    monkeypatch.setattr(walking, "_find", fail)
    assert walk(SECRET, at(0, 0)) is None
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    assert_no_place(caplog.text)


@pytest.mark.parametrize("wrong", [
    {}, None, {"lat": 37.5123456}, {"lng": 127.0876543}, {**SECRET, "lat": None}, {**SECRET, "lat": "37.5123456"},
    {**SECRET, "lat": True}, {**SECRET, "lat": math.nan}, {**SECRET, "lng": math.inf}, {**SECRET, "lng": 10 ** 400},
    {**SECRET, "lat": 90.1}, {**SECRET, "lng": -180.1},
])
def test_wrong_places_raise(caplog, wrong):
    for pair in (wrong, SECRET), (SECRET, wrong):
        with pytest.raises(ValueError) as caught:
            walk(*pair)
        assert_no_place(str(caught.value) + caplog.text)


def test_oneway_can_be_walked_backwards(build):
    build(STREET, [([1, 2], {"highway": "residential", "oneway": "yes"})])
    assert walk(at(0, 300), at(0, 0))["walk_seconds"] == 250


@pytest.mark.parametrize("side", [30, 120])
def test_the_faster_of_stairs_and_detour_wins(build, side):
    nodes = {1: (at(0, 0),), 2: (at(0, 100),), 3: (at(0, 200),), 4: (at(0, 300),),
             5: (at(side, 100),), 6: (at(side, 200),)}
    build(nodes, [([1, 2], FOOT), ([2, 3], {"highway": "steps"}), ([3, 4], FOOT), ([2, 5, 6, 3], FOOT)])
    found = walk(at(0, 0), at(0, 300))
    around, stairs = (300 + 2 * side) / 1.2, 200 / 1.2 + 100 / 0.6
    assert found["walk_seconds"] == round(min(around, stairs))
    assert (near(at(side, 100)) in line_of(found)) == (around < stairs)


def test_same_segment_walks_only_between(build):
    build(STREET, [([1, 2], FOOT)])
    found = walk(at(0, 200), at(0, 80))
    assert found["walk_seconds"] == 100
    assert line_of(found) == [near(at(0, 200)), near(at(0, 80))]


def test_distance_to_the_way_counts_but_is_not_drawn(build):
    build(STREET, [([1, 2], FOOT)])
    found = walk(at(60, 50), at(-36, 200))
    assert found["walk_seconds"] == round((60 + 150 + 36) / 1.2)
    assert line_of(found) == [near(at(0, 50)), near(at(0, 200))]


def test_map_is_read_once_on_its_own_threads(build, monkeypatch):
    build(STREET, [([1, 2], FOOT)])
    opened, names = [], set()
    real_open, real_find = gzip.open, walking._find

    def slow_open(*args, **kwargs):
        opened.append(args)
        time.sleep(0.1)
        return real_open(*args, **kwargs)

    def find(*args):
        names.add(threading.current_thread().name)
        return real_find(*args)
    monkeypatch.setattr(gzip, "open", slow_open)
    monkeypatch.setattr(walking, "_find", find)

    async def ask():
        return await asyncio.gather(*(find_walk_route(at(0, 0), at(0, 100 + n)) for n in range(8)))
    assert [found["status"] for found in asyncio.run(ask())] == ["OK"] * 8
    assert len(opened) == 1
    assert len(names) <= 2 and all(name.startswith("nav-walk") for name in names)


def test_cancelled_request_never_starts(monkeypatch):
    started, release = [], threading.Event()

    def find(here, pickup):
        started.append(here)
        release.wait(5)
        return dict(NO_ROUTE)
    monkeypatch.setattr(walking, "_find", find)

    async def ask():
        busy = [asyncio.create_task(find_walk_route(at(0, 0), at(0, 100))) for _ in range(2)]
        while len(started) < 2:
            await asyncio.sleep(0.01)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(find_walk_route(at(0, 50), at(0, 100)), 0.05)
        release.set()
        await asyncio.gather(*busy)
        await find_walk_route(at(0, 0), at(0, 100))
    try:
        asyncio.run(ask())
    finally:
        release.set()
    assert started == [(LAT, LNG)] * 3


@pytest.mark.parametrize("here", [(37.5110, 127.0735), (37.5113, 127.0863), (37.5133, 127.1000)])
def test_real_map_reaches_the_demo_pickup(here):
    found = walk({"lat": here[0], "lng": here[1]}, {"lat": 37.5154, "lng": 127.0731})
    assert found["status"] == "OK"
    straight = walking.meters(here, (37.5154, 127.0731))
    assert straight / 1.2 <= found["walk_seconds"] + 1 <= straight / 1.2 * 3


CROSSING = {"highway": "footway", "footway": "crossing"}
BIG = {"highway": "primary"}
OVER = {**STREET, 9: (at(0, 150),), 10: (at(50, 150),), 11: (at(-50, 150),)}


def over_big_road(build, *kinds, road=BIG):
    ways = [([1, 9, 2], kind) for kind in kinds]
    made = build(OVER, [*ways, ([10, 9, 11], road)])
    assert build(OVER, [([10, 9, 11], road), *ways]) == made
    return [mark for *_, mark in made["edges"]]


@pytest.mark.parametrize("tags, mark", [
    (FOOT, 0), ({"highway": "steps"}, 1), (CROSSING, 2), ({"highway": "path", "path": "crossing"}, 2),
    ({"highway": "crossing", "foot": "yes"}, 2), ({"highway": "steps", "footway": "crossing"}, 3),
    ({"highway": "footway", "footway": "sidewalk", "crossing": "no"}, 0),
])
def test_stairs_and_crossings_are_marked(build, tags, mark):
    assert over_big_road(build, tags) == [mark, mark]


@pytest.mark.parametrize("one, other, mark", [
    (CROSSING, CROSSING, 2), (CROSSING, FOOT, 0), (CROSSING, {"highway": "steps"}, 0),
    ({"highway": "steps", "footway": "crossing"}, CROSSING, 2),
])
def test_a_mark_stays_only_when_every_way_has_it(build, one, other, mark):
    assert over_big_road(build, one, other) == over_big_road(build, other, one) == [mark, mark]


@pytest.mark.parametrize("kind, mark", [
    *((kind + link, 2) for kind in ("motorway", "trunk", "primary", "secondary", "tertiary") for link in ("", "_link")),
    ("service", 0), ("residential", 0), ("unclassified", 0), ("living_street", 0), ("construction", 0),
])
def test_only_crossings_over_a_big_road_are_marked(build, kind, mark):
    made = build(OVER, [([1, 9, 2], CROSSING), ([10, 9, 11], {"highway": kind, "foot": "no"})])
    assert [m for *_, m in made["edges"]] == [mark, mark]


def test_crossing_under_a_bridge_is_not_marked(build):
    made = build(OVER, [([1, 2], CROSSING), ([10, 11], {**BIG, "bridge": "yes", "layer": "1"})])
    assert made["edges"] == [[0, 1, 0]]


ROAD = {1: (at(0, 0),), 2: (at(0, 100),), 3: (at(0, 110),), 4: (at(0, 120),), 5: (at(0, 200),),
        6: (at(0, 230),), 7: (at(0, 300),), 8: (at(300, 0),), 9: (at(0, 215),), 10: (at(50, 110),), 11: (at(50, 215),),
        12: (at(0, 30),), 13: (at(0, 50),)}
ROAD_WAYS = [([10, 3], BIG), ([11, 9], {"highway": "tertiary"}), ([8, 1, 12], FOOT), ([12, 13], CROSSING), ([13, 2], FOOT),
             ([2, 3, 4], CROSSING), ([4, 5], FOOT), ([5, 9, 6], CROSSING), ([6, 7], FOOT)]


@pytest.mark.parametrize("here, pickup, place, far", [
    (at(0, 0), at(0, 300), at(0, 100), 100),
    (at(0, 300), at(0, 0), at(0, 230), 70),
    (at(0, 150), at(0, 0), at(0, 120), 30),
    (at(0, 37.4), at(0, 160), at(0, 100), 63),
    (at(40, 60), at(0, 160), at(0, 100), 40),
    (at(200, 0), at(0, 160), at(0, 100), 300),
    (at(0, 60), at(0, 105), at(0, 100), 40),
    (at(0, 105), at(0, 300), at(0, 105), 0),
    (at(0, 105), at(0, 0), at(0, 105), 0),
    (at(0, 202), at(0, 228), at(0, 202), 0),
    (at(0, 100), at(0, 300), at(0, 100), 0),
], ids=["처음 것", "반대로 걸으면 반대쪽 것", "가운데에서 반대쪽", "선분 중간에서 출발", "길에서 떨어져 출발", "모퉁이를 돌아서",
        "횡단보도 위에서 도착", "횡단보도 중간에서 출발", "중간에서 되돌아 나옴", "같은 횡단보도 안", "횡단보도 끝에서 건넘"])
def test_first_crossing_on_the_way(build, here, pickup, place, far):
    build(ROAD, ROAD_WAYS)
    found = walk(here, pickup)["crossing"]
    assert set(found) == {"lat", "lng", "meters"} and type(found["meters"]) is int
    assert (found["lat"], found["lng"]) == near(place)
    assert found["meters"] == pytest.approx(far, abs=1)


@pytest.mark.parametrize("here, pickup", [
    (at(0, 20), at(0, 80)), (at(0, 120), at(0, 200)), (at(0, 100), at(0, 0)), (at(0, 0), at(0, 100)),
    (at(40, 110), at(-40, 110)), (at(0, 106), at(0, 114)),
], ids=["같은 쪽", "횡단보도 사이", "횡단보도 끝에서 반대로", "횡단보도 앞에서 도착", "붙인 점이 같음", "10m 안"])
def test_no_crossing_on_the_way(build, here, pickup):
    build(ROAD, ROAD_WAYS)
    assert walk(here, pickup)["crossing"] is None


def test_crossing_is_walked_at_flat_speed(build):
    assert over_big_road(build, CROSSING) == [2, 2]
    assert walk(at(0, 0), at(0, 300))["walk_seconds"] == 250
    assert over_big_road(build, {"highway": "steps", "footway": "crossing"}) == [3, 3]
    walking._read.cache_clear()
    assert walk(at(0, 0), at(0, 300))["walk_seconds"] == 500


DEMO_PICKUPS = [(37.51547, 127.07485), (37.5154, 127.0731), (37.5154, 127.07684), (37.51092, 127.07472)]
WALKS = [
    (37.515, 127.1138, 3497), (37.5188, 127.1106, 3533), (37.5097, 127.0898, 1672), (37.5164, 127.096, 2227),
    (37.5153, 127.1042, 2575), (37.5189, 127.1278, 5027), (37.5073, 127.0906, 1518), (37.5217, 127.0652, 2692),
    (37.5116, 127.1228, 4278), (37.5246, 127.093, 2771), (37.5093, 127.1269, 4582), (37.5053, 127.1063, 2832),
    (37.5123, 127.1172, 3953), (37.5197, 127.0857, 1621), (37.5167, 127.1022, 2295), (37.5094, 127.0932, 1899),
    (37.5125, 127.1111, 3320), (37.5183, 127.1004, 2907), (37.5117, 127.1142, 3484), (37.5082, 127.0889, 1664)]


def test_real_map_keeps_its_times_and_lines():
    lines = []
    for number, (lat, lng, seconds) in enumerate(WALKS):
        here, pickup = {"lat": lat, "lng": lng}, dict(zip(("lat", "lng"), DEMO_PICKUPS[number % 4]))
        found = walk(here, pickup)
        assert found["walk_seconds"] == seconds
        lines.append([[p["lat"], p["lng"]] for p in found["polyline"]])
        [answer] = asyncio.run(walker()(here, [{"pickup_point_id": "p", **pickup}]))
        assert answer == {"pickup_point_id": "p", "status": "OK", "walk_seconds": seconds, "source": "ROUTE"}
    assert hashlib.sha256(json.dumps(lines).encode()).hexdigest() == "0a50ae98764e49b8ac156b7c5f397f18f665f9fede2d188b639fc745d322599e"


def test_real_map_keeps_its_shape():
    made = json.loads(gzip.decompress(walking.MAP_FILE.read_bytes()))
    shape = [made["points"], [[a, b, mark & 1] for a, b, mark in made["edges"]]]
    assert (len(made["points"]), len(made["edges"]), sum(mark & 1 for *_, mark in made["edges"])) == (27907, 32752, 358)
    assert hashlib.sha256(json.dumps(shape).encode()).hexdigest() == "99ddfaf54d107a02225dbff543282bfdd2d592d2112dfedc15f4ce5912bb907a"
    assert sum(mark >> 1 for *_, mark in made["edges"]) > 500


@pytest.mark.parametrize("here, pickup, place", [
    ((37.5114653, 127.0746982), DEMO_PICKUPS[3], (37.5108179, 127.0708949)),
    ((37.511368, 127.074077), DEMO_PICKUPS[3], (37.5108179, 127.0708949)),
    ((37.5106988, 127.0738822), DEMO_PICKUPS[3], None),
    ((37.5121306, 127.0758076), DEMO_PICKUPS[0], None),
], ids=["올림픽로 건너편", "진입로 횡단보도 옆", "같은 쪽", "같은 쪽에서 진입로를 지남"])
def test_real_map_skips_driveway_crossings(here, pickup, place):
    found = walk(*(dict(zip(("lat", "lng"), spot)) for spot in (here, pickup)))["crossing"]
    assert (found and (found["lat"], found["lng"])) == place
