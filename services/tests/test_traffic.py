import asyncio
import hashlib
import json
import logging
import math
import os
import threading
import time
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from navigation import service, traffic
from navigation.traffic import (
    LinkSpeed, make_traffic, read_items, read_matches, with_congestion)
from test_nav_engine import at, build  # noqa: F401
from test_navigation import NoDatabase, route

KEY = "fake-key-1234"
NOW = datetime(2026, 12, 27, 12, 40, tzinfo=timezone.utc)
ROAD = {"a": (0, 0), "b": (360, 0)}
ONE_WAY = {1: ("ab", {"highway": "primary", "oneway": "yes"})}


def item(link_id="L", speed="36", minutes_ago=0, now=NOW, **extra):
    korea = (now - timedelta(minutes=minutes_ago)).astimezone(timezone(timedelta(hours=9)))
    return {"linkId": link_id, "speed": speed,
            "createdDate": korea.strftime("%Y%m%d%H%M%S"), **extra}


def speeds(**kmh):
    return {name: LinkSpeed(value, NOW) for name, value in kmh.items()}


def kmh_of(links):
    return {name: speed.kmh for name, speed in links.items()}


def test_link_speed_replaces_fixed_time_and_signal(build):  # noqa: F811
    graph = build(ROAD, ONE_WAY, signals="b")
    [edge] = graph.edges
    assert edge.signal_seconds == 2
    made = make_traffic(graph, {0: (("L", 0, 1),)}, speeds(L=36))
    assert made.seconds == pytest.approx((36,), abs=.1)
    assert made.graph_version == graph.version
    assert made.top_speed == pytest.approx(10, abs=.01)
    assert not made.pieces


def test_two_links_on_one_road(build):  # noqa: F811
    graph = build(ROAD, ONE_WAY, signals="b")
    made = make_traffic(graph, {0: (("fast", 0, .4), ("slow", .4, 1))},
                        speeds(fast=36, slow=18))
    assert made.seconds == pytest.approx((14.4 + 43.2,), abs=.1)
    assert made.between(0, 0, .4) == pytest.approx(14.4, abs=.1)
    assert made.between(0, .4, 1) == pytest.approx(43.2, abs=.1)
    assert made.between(0, .2, .7) == pytest.approx(7.2 + 21.6, abs=.1)
    assert made.between(0, .5, .5) == 0
    assert made.between(0, 0, 1) == made.seconds[0]
    assert made.top_speed == pytest.approx(10, abs=.01)


def test_uncovered_part_keeps_fixed_speed_and_its_signal_share(build):  # noqa: F811
    graph = build(ROAD, ONE_WAY, signals="b")
    [edge] = graph.edges
    made = make_traffic(graph, {0: (("L", .2, .6), ("gone", .6, 1))}, speeds(L=36))
    assert made.seconds == pytest.approx((14.4 + edge.seconds * .6,), abs=.1)
    parts = made.pieces[0]
    assert parts[0][0] == 0 and parts[-1][1] == 1
    assert all(a[1] == b[0] for a, b in zip(parts, parts[1:]))
    assert made.between(0, 0, .2) == pytest.approx(edge.seconds * .2)


def test_only_the_other_direction_is_jammed(build):  # noqa: F811
    graph = build(ROAD, {1: ("ab", {"highway": "primary"})})
    made = make_traffic(graph, {0: (("go", 0, 1),), 1: (("back", 0, 1),)},
                        speeds(go=36, back=6))
    assert made.seconds == pytest.approx((36, 216), abs=.5)


def test_matched_road_without_news_slows_like_its_neighbors(build):  # noqa: F811
    graph = build({**ROAD, "c": (720, 0)}, {**ONE_WAY, 2: ("bc", ONE_WAY[1][1])})
    made = make_traffic(graph, {0: (("jam", 0, 1),), 1: (("gone", 0, 1),)}, speeds(jam=5))
    assert made.seconds[1] == pytest.approx(graph.edges[1].seconds * 8, rel=.01)


@pytest.mark.parametrize("kmh, slower", [(20, 2), (80, 1)])
def test_unmatched_road_slows_like_its_neighbors(build, kmh, slower):  # noqa: F811
    nodes = {**ROAD, "c": (360, 200), "x": (9000, 0), "y": (9300, 0)}
    alley = {"highway": "residential", "oneway": "yes"}
    graph = build(nodes, {**ONE_WAY, 2: ("bc", alley), 3: ("xy", alley),
                          4: ("ca", alley)})
    made = make_traffic(graph, {0: (("L", 0, 1),)}, speeds(L=kmh))
    fixed = {e.way_id: e for e in graph.edges}
    for way_id in (2, 4):
        edge = fixed[way_id]
        assert made.seconds[edge.id] == pytest.approx(edge.seconds * slower, rel=.01)
    assert made.seconds[fixed[3].id] == fixed[3].seconds


def test_unmatched_road_uses_the_median(build):  # noqa: F811
    nodes = {"a": (0, 0), "b": (100, 0), "c": (200, 0), "d": (300, 0), "e": (300, 100)}
    main = {"highway": "primary", "oneway": "yes"}
    graph = build(nodes, {1: ("ab", main), 2: ("bc", main), 3: ("cd", main), 4: ("de", {
        "highway": "residential", "oneway": "yes"})})
    made = make_traffic(graph, {i: ((name, 0, 1),) for i, name in enumerate("LMN")},
                        speeds(L=20, M=10, N=1))
    assert made.seconds[3] == pytest.approx(graph.edges[3].seconds * 4, rel=.01)


def test_nothing_usable_is_none(build):  # noqa: F811
    graph = build(ROAD, ONE_WAY)
    assert make_traffic(graph, {0: (("L", 0, 1),)}, {}) is None
    assert make_traffic(graph, {0: (("L", 0, 1),)}, speeds(other=30)) is None


def test_observed_at_is_the_newest_used(build):  # noqa: F811
    graph = build(ROAD, ONE_WAY)
    old, new = NOW - timedelta(minutes=9), NOW - timedelta(minutes=4)
    made = make_traffic(graph, {0: (("a", 0, .5), ("b", .5, 1))}, {
        "a": LinkSpeed(30, old), "b": LinkSpeed(30, new), "unused": LinkSpeed(30, NOW)})
    assert made.observed_at == new


def test_values_are_finite_with_zero_length_road(build):  # noqa: F811
    graph = build({**ROAD, "c": (360, 0)}, {**ONE_WAY, 2: ("bc", ONE_WAY[1][1])})
    made = make_traffic(graph, {0: (("L", 0, 1),)}, speeds(L=.01))
    assert made.seconds[1] == 0
    assert all(map(math.isfinite, (*made.seconds, made.top_speed)))
    assert made.seconds[0] > 0 and made.top_speed > 0


def test_snapshot_does_not_change(build):  # noqa: F811
    graph = build(ROAD, ONE_WAY)
    matches, links = {0: (("a", 0, .5), ("b", .5, 1))}, speeds(a=36, b=18)
    made = make_traffic(graph, matches, links)
    before = made.seconds, dict(made.pieces)
    links["a"] = LinkSpeed(1, NOW)
    matches.clear()
    assert (made.seconds, dict(made.pieces)) == before
    with pytest.raises(FrozenInstanceError):
        made.seconds = ()
    with pytest.raises(TypeError):
        made.pieces[0] = ()


def test_time_is_korean():
    found = read_items([{"linkId": "L", "speed": "36", "createdDate": "20261227213500"}],
                       {}, NOW)
    assert found == {"L": LinkSpeed(36, datetime(2026, 12, 27, 12, 35, tzinfo=timezone.utc))}


def test_each_link_has_its_own_age():
    found = read_items([item("fresh", minutes_ago=15), item("old", minutes_ago=15.1),
                        item("soon", minutes_ago=-5), item("future", minutes_ago=-5.1)],
                       {}, NOW)
    assert set(found) == {"fresh", "soon"}


def test_missing_link_keeps_the_last_value_for_15_minutes():
    first = read_items([item("L", "36"), item("M", "20")], {}, NOW)
    later = NOW + timedelta(minutes=15)
    assert kmh_of(read_items([item("M", "25", now=later)], first, later)) == {"L": 36, "M": 25}
    assert read_items([], first, later + timedelta(seconds=1)) == {}


def test_repeated_link():
    found = read_items([item("L", "10", 5), item("L", "30", 0), item("L", "20", 5),
                        item("same", "40"), item("same", "40.0"),
                        item("differs", "40"), item("differs", "50")], {}, NOW)
    assert kmh_of(found) == {"L": 30, "same": 40}


def test_older_news_does_not_replace_newer():
    before = {"L": LinkSpeed(30, NOW)}
    assert read_items([item("L", "10", 5)], before, NOW) == before


BAD_SPEEDS = ["1e-320", 1e-310, "0", 0, "-5", -5, "", None, "빠름", "NaN", "Infinity", "-Infinity",
              math.nan, math.inf, -math.inf, "150.1", 151, [], {}, True]


@pytest.mark.parametrize("bad", BAD_SPEEDS)
def test_bad_speed_drops_only_that_link(bad):
    before = {"L": LinkSpeed(30, NOW - timedelta(minutes=5))}
    assert kmh_of(read_items([item("L", bad), item("M", "150")], before, NOW)) == {"M": 150}


@pytest.mark.parametrize("bad", [
    None, "글자", [], {}, {"linkId": "L"}, item(None), item(["L"]),
    {**item(), "createdDate": None}, {**item(), "createdDate": "어제"},
    {**item(), "createdDate": "00010101000000"}])
def test_broken_item_is_skipped(bad):
    assert kmh_of(read_items([bad, item("M", "20")], {}, NOW)) == {"M": 20}


def save(tmp_path, graph, rows="0,L,0,1\n", header="edge_id,link_id,begin,finish\n", **info):
    text = header + rows
    (tmp_path / "traffic_links.csv").write_text(text, encoding="utf-8")
    osm = tmp_path / "roads.osm"
    (tmp_path / "traffic_links.json").write_text(json.dumps({
        "graph_version": graph.version,
        "osm_sha256": hashlib.sha256(osm.read_bytes()).hexdigest(),
        "links_sha256": hashlib.sha256(text.encode()).hexdigest(), **info}))
    return str(osm)


def test_reads_matches(build, tmp_path):  # noqa: F811
    graph = build(ROAD, {1: ("ab", {"highway": "primary"})})
    osm = save(tmp_path, graph, "0,L,0.0,0.4\n0,M,0.4,1.0\n1,N,0.1,0.9\n")
    assert read_matches(graph, osm) == {0: (("L", 0, .4), ("M", .4, 1)), 1: (("N", .1, .9),)}


BAD_FILES = [
    {"rows": "2,L,0,1\n"}, {"rows": "-1,L,0,1\n"}, {"rows": "x,L,0,1\n"},
    {"rows": "0,,0,1\n"}, {"rows": "0,L,-0.1,1\n"}, {"rows": "0,L,0,1.1\n"},
    {"rows": "0,L,nan,1\n"}, {"rows": "0,L,0,nan\n"}, {"rows": "0,L,0.5,0.5\n"},
    {"rows": "0,L,0.6,0.5\n"}, {"rows": "0,L,0,0.5\n0,M,0.4,1\n"},
    {"rows": "0,M,0.5,1\n0,L,0,0.5\n"}, {"rows": "0,L,0\n"}, {"rows": ""},
    {"header": "edge_id,link_id,begin\n"},
    {"graph_version": "x"}, {"osm_sha256": "x"}, {"links_sha256": "x"},
    {"graph_version": None}]


@pytest.mark.parametrize("bad", BAD_FILES)
def test_rejects_the_whole_bad_file(build, tmp_path, bad):  # noqa: F811
    graph = build(ROAD, {1: ("ab", {"highway": "primary"})})
    osm = save(tmp_path, graph, **bad)
    with pytest.raises(ValueError):
        read_matches(graph, osm)


class Its:
    seoul = None

    def __init__(self, answer):
        self.answer, self.requests, self.ready = answer, [], asyncio.Event()

    async def __call__(self, request):
        self.requests.append(request)
        self.ready.set()
        if request.url.host == "openapi.seoul.go.kr":
            found = self.seoul(request)
        else:
            found = self.answer(len(self.requests))
        if asyncio.iscoroutine(found):
            found = await found
        if isinstance(found, Exception):
            raise found
        return found


def reply(*items):
    return httpx.Response(200, json={"header": {"resultCode": 0},
                                     "body": {"totalCount": len(items), "items": items}})


def news(speed="18", **extra):
    return reply(item("L", speed, now=datetime.now(timezone.utc), **extra))


@pytest.fixture
def server(build, monkeypatch, tmp_path):  # noqa: F811
    import api
    graph = build(ROAD, ONE_WAY)
    save(tmp_path, graph)
    monkeypatch.setenv("NAV_GRAPH_FILE", str(tmp_path / "roads.osm"))
    monkeypatch.setenv("NAV_TRAFFIC", "1")
    monkeypatch.setenv("ITS_API_KEY", KEY)
    monkeypatch.setattr(api, "db", NoDatabase())
    monkeypatch.setattr(traffic, "UPDATE_SECONDS", .01)

    def run(answer, check):
        async def inside():
            its = Its(answer)
            monkeypatch.setattr(traffic, "transport", httpx.MockTransport(its))
            async with api.lifespan(api.app):
                await check(its)
            assert traffic.current() is None
            assert asyncio.all_tasks() == {asyncio.current_task()}
            return its.requests
        return asyncio.run(asyncio.wait_for(inside(), 10))
    run.graph, run.folder = graph, tmp_path
    yield run
    service._load.cache_clear()


async def until(true):
    while not true():
        await asyncio.sleep(.005)


def test_server_updates_and_swaps_snapshots(server):
    seen = []

    async def check(its):
        await until(lambda: traffic.current())
        seen.append(traffic.current())
        await until(lambda: traffic.current().seconds != seen[0].seconds)
        seen.append(traffic.current())

    requests = server(lambda count: news("18" if count == 1 else "9"), check)
    assert [s.seconds[0] for s in seen] == pytest.approx([72, 144], abs=.5)
    assert seen[0].id != seen[1].id
    asked = requests[0].url
    assert (asked.scheme, asked.host, asked.port, asked.path) == (
        "https", "openapi.its.go.kr", 9443, "/newTrafficInfo")
    assert dict(asked.params) == {
        "apiKey": KEY, "type": "all", "getType": "json", "minX": "126.76",
        "maxX": "127.19", "minY": "37.42", "maxY": "37.7"}


def failures():
    return [httpx.ConnectTimeout(f"https://x/?apiKey={KEY}"), RuntimeError(KEY),
            httpx.Response(500, text=KEY), httpx.Response(302, headers={"location": "/x"}),
            httpx.Response(200, text="{깨짐" + KEY),
            httpx.Response(200, json=[]), httpx.Response(200, json={"body": None}),
            httpx.Response(200, json={"body": {"items": "글자"}}), reply()]


def test_keeps_going_after_every_failure_without_leaking_the_key(server, caplog):
    caplog.set_level(logging.DEBUG)
    bad = failures()

    async def check(its):
        await until(lambda: traffic.current())

    requests = server(lambda count: bad[count - 1] if count <= len(bad) else news(), check)
    assert len(requests) > len(bad)
    text = caplog.text + "".join(str(r.__dict__) for r in caplog.records)
    assert "500" in text and "ConnectTimeout" in text
    assert KEY not in text and "its.go.kr" not in text and "apiKey" not in text


def test_failure_waits_for_the_next_turn(server, monkeypatch):
    monkeypatch.setattr(traffic, "UPDATE_SECONDS", 300)

    async def check(its):
        await its.ready.wait()
        await asyncio.sleep(.2)

    assert len(server(lambda count: httpx.Response(500), check)) == 1


SEOUL_KEY = "fake-seoul-5678"


def seoul(link_id="L", speed="18.0", **road):
    now = datetime.now(timezone(timedelta(hours=9)))
    return httpx.Response(200, json={"CITYDATA": {"ROAD_TRAFFIC_STTS": {
        "AVG_ROAD_DATA": {"ROAD_TRAFFIC_TIME": now.strftime("%Y-%m-%d %H:%M")},
        "ROAD_TRAFFIC_STTS": [{"LINK_ID": link_id, "SPD": speed}], **road}}})


@pytest.fixture
def two_sources(server, monkeypatch):
    monkeypatch.setenv("SEOUL_API_KEY", SEOUL_KEY)

    def run(its, answer, check):
        monkeypatch.setattr(Its, "seoul", staticmethod(answer))
        return server(lambda count: its, check)
    return run


def test_seoul_fills_in_when_its_is_unreachable(two_sources, caplog):
    from core import metrics
    caplog.set_level(logging.DEBUG)

    def answer(request):
        return httpx.ConnectTimeout(SEOUL_KEY) if "%EC%97%AD" in str(request.url) else seoul()

    async def check(_):
        await until(lambda: traffic.current())
        assert traffic.current().seconds[0] == pytest.approx(72, abs=.5)
        assert metrics.traffic_links._value.get() == 1

    seen = two_sources(httpx.ConnectTimeout(KEY), answer, check)
    asked = [r.url for r in seen if r.url.host == "openapi.seoul.go.kr"]
    assert (asked[0].scheme, asked[0].port) == ("http", 8088)
    assert asked[0].path == f"/{SEOUL_KEY}/json/citydata/1/5/{traffic.SEOUL_AREAS[0]}"
    assert SEOUL_KEY not in caplog.text and KEY not in caplog.text


@pytest.mark.parametrize("useless", [
    lambda: reply(item("L", "18", now=datetime.now(timezone.utc) - timedelta(hours=1))), lambda: news("-")])
def test_seoul_fills_in_when_its_has_no_usable_speed(two_sources, useless):
    async def check(_):
        await until(lambda: traffic.current())
        assert traffic.current().seconds[0] == pytest.approx(72, abs=.5)

    two_sources(useless(), lambda request: seoul(), check)


def test_its_can_take_back_a_speed_even_when_seoul_has_none(server, monkeypatch):
    monkeypatch.setenv("SEOUL_API_KEY", SEOUL_KEY)
    monkeypatch.setattr(Its, "seoul", staticmethod(lambda request: httpx.Response(500)))

    async def check(its):
        await until(lambda: traffic.current())
        await until(lambda: traffic.current() is None)

    server(lambda count: news() if count == 1 else news("-"), check)


def test_a_broken_seoul_road_does_not_stop_the_rest(two_sources):
    def answer(request):
        return seoul(["L"]) if "%EC%97%AD" in str(request.url) else seoul()

    async def check(_):
        await until(lambda: traffic.current())

    two_sources(httpx.ConnectTimeout(KEY), answer, check)


def test_seoul_is_not_asked_while_its_answers(two_sources):
    async def check(_):
        await until(lambda: traffic.current())

    seen = two_sources(news(), lambda request: seoul(speed="1"), check)
    assert {r.url.host for r in seen} == {"openapi.its.go.kr"}


@pytest.mark.parametrize("bad", [
    httpx.Response(500), httpx.Response(200, text="{깨짐"), httpx.Response(200, json={"RESULT": {}}),
    seoul(ROAD_TRAFFIC_STTS=None), seoul(AVG_ROAD_DATA={}), seoul(speed="-"), httpx.ReadTimeout("x")])
def test_fixed_speed_when_both_sources_fail(two_sources, bad):
    async def check(_):
        await check_fixed(None)

    assert len(two_sources(httpx.Response(500), lambda request: bad, check)) > 1


def test_old_links_drop_out_while_requests_fail(server, monkeypatch):
    ahead = [timedelta(0)]
    monkeypatch.setattr(traffic, "_now", lambda: datetime.now(timezone.utc) + ahead[0])

    async def check(its):
        await until(lambda: traffic.current())
        first = traffic.current()
        await until(lambda: traffic.current().id != first.id)
        ahead[0] = timedelta(minutes=16)
        await until(lambda: traffic.current() is None)

    server(lambda count: news() if count == 1 else httpx.Response(500), check)


def test_links_expire_between_requests(server, monkeypatch):
    save(server.folder, server.graph, "0,L,0,0.5\n0,M,0.5,1\n")
    monkeypatch.setattr(traffic, "UPDATE_SECONDS", 300)
    monkeypatch.setattr(traffic, "MAX_AGE", timedelta(seconds=2))
    fixed = server.graph.edges[0].seconds

    def answer(count):
        now = datetime.now(timezone.utc)
        return reply(item("L", "18", now=now), item("M", "18", -1, now=now))

    async def check(its):
        await until(lambda: traffic.current())
        first = traffic.current()
        assert first.seconds[0] == pytest.approx(72, abs=.5)
        await until(lambda: traffic.current() is not first)
        assert traffic.current().seconds[0] == pytest.approx(36 + fixed / 2, abs=.5)
        assert first.seconds[0] == pytest.approx(72, abs=.5)

    assert len(server(answer, check)) == 1


def test_snapshot_failure_falls_back_to_fixed_speed(server, monkeypatch):
    make, broken = traffic.make_traffic, [False]

    def sometimes(*args):
        if broken[0]:
            raise RuntimeError("고장")
        return make(*args)

    monkeypatch.setattr(traffic, "make_traffic", sometimes)

    async def check(its):
        await until(lambda: traffic.current())
        broken[0] = True
        await until(lambda: traffic.current() is None)
        broken[0] = False
        await until(lambda: traffic.current())

    server(lambda count: news(), check)


def test_slow_answer_does_not_delay_start_or_stop(server):
    async def never():
        await asyncio.sleep(60)

    async def check(its):
        await its.ready.wait()
        assert traffic.current() is None

    began = time.monotonic()
    assert len(server(lambda count: never(), check)) == 1
    assert time.monotonic() - began < 3


def test_whole_request_has_a_time_limit(server, monkeypatch):
    monkeypatch.setattr(traffic, "REQUEST_SECONDS", .05)

    async def never():
        await asyncio.sleep(60)

    async def check(its):
        await until(lambda: traffic.current())

    assert len(server(lambda count: never() if count == 1 else news(), check)) >= 2


def test_reading_matches_does_not_delay_start(server, monkeypatch):
    gate, read = threading.Event(), traffic.read_matches
    monkeypatch.setattr(traffic, "read_matches", lambda *args: gate.wait(5) and read(*args))

    async def check(its):
        assert not its.requests
        gate.set()
        await until(lambda: traffic.current())

    server(lambda count: news(), check)


async def check_fixed(its):
    await asyncio.sleep(.2)
    assert traffic.current() is None
    assert (await asyncio.to_thread(route, at(10, 0), at(350, 0))).status == "OK"


@pytest.mark.parametrize("name", ["ITS_API_KEY", "NAV_TRAFFIC"])
def test_never_asks_without_key_or_switch(server, monkeypatch, name, caplog):
    monkeypatch.delenv(name)
    assert server(lambda count: news(), check_fixed) == []
    assert sum("ITS_API_KEY" in r.getMessage() for r in caplog.records) == (
        name == "ITS_API_KEY")


@pytest.mark.parametrize("broken", [None, "json", "csv", "hash", "road"])
def test_bad_matches_keep_the_server_and_never_ask(server, caplog, broken):
    folder = server.folder
    if broken is None:
        (folder / "traffic_links.json").unlink()
    elif broken == "json":
        (folder / "traffic_links.json").write_text("{깨짐")
    elif broken == "csv":
        (folder / "traffic_links.csv").write_bytes(b"\xff\xfe\x00")
    elif broken == "hash":
        save(folder, server.graph, osm_sha256="x")
    else:
        save(folder, server.graph, "9,L,0,1\n")
    assert server(lambda count: news(), check_fixed) == []
    assert sum("짝짓기" in r.getMessage() for r in caplog.records) == 1


def test_tests_never_hold_the_real_key():
    assert "ITS_API_KEY" not in os.environ
    assert "NAV_TRAFFIC" not in os.environ


def test_reads_what_the_matching_tool_writes(build, tmp_path):  # noqa: F811
    from tools.match_traffic import Matched, write_files
    graph = build(ROAD, ONE_WAY)
    osm = str(tmp_path / "roads.osm")
    write_files(graph, Matched({0: (("L", 0.0, .5),)}, 0, 0), osm, "v", [],
                str(tmp_path / "traffic_links"))
    assert read_matches(graph, osm) == {0: (("L", 0, .5),)}


def test_congestion_is_a_new_snapshot(build):  # noqa: F811
    named = {"highway": "primary", "oneway": "yes", "name": "올림픽로"}
    graph = build({**ROAD, "c": (720, 0)}, {1: ("ab", named), 2: ("bc", ONE_WAY[1][1])})
    base = make_traffic(graph, {0: (("a", 0, .5), ("b", .5, 1)), 1: (("a", 0, 1),)},
                        speeds(a=36, b=18))
    before = base.seconds, dict(base.pieces)
    made = with_congestion(graph, base, "올림픽로", 3.6)
    assert made.seconds == pytest.approx((360, base.seconds[1]), abs=1)
    assert made.between(0, 0, .5) == pytest.approx(180, abs=1)
    assert (made.id != base.id, made.observed_at) == (True, base.observed_at)
    assert (base.seconds, dict(base.pieces)) == before
    fast = with_congestion(graph, None, "올림픽로", 144)
    assert fast.seconds == pytest.approx((9, graph.edges[1].seconds), abs=.1)
    assert fast.top_speed == pytest.approx(40)
    with pytest.raises(ValueError):
        with_congestion(graph, base, "없는길", 5)
