"""즉시 단독 호출의 구역 범위와 도보 시간을 실제 수집기에 넣어 본다. 도보 경로 계산(#395)은 대역이다."""
import asyncio
import os
from contextlib import asynccontextmanager

import psycopg
import pytest
from test_dispatch_solo_inputs import CALL, Sources, add_solo, control, points, said
from test_dispatch_store import dsn, run, w  # noqa: F401

from dispatch import solo_inputs, solo_places

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
NO_ROUTE = {"status": "NO_ROUTE"}


def OK(seconds):
    return {"status": "OK", "walk_seconds": seconds}


def connect_to(w):
    @asynccontextmanager
    async def connect():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            yield conn
    return connect


async def venue(call_id):
    return "VENUE-1"


def give(w, answer=OK(120), venue_of=None, demo=False):
    """(area의 답, collect의 답, 물어본 도착지 수). answer는 도보 경로의 답이나 그것을 만드는 함수."""
    asked = []

    async def route(origin, to):
        assert origin == {"lat": 37.5154, "lng": 127.0731} and set(to) == {"lat", "lng"}
        asked.append(to)
        found = answer(len(asked)) if callable(answer) else answer
        if isinstance(found, BaseException):
            raise found
        return found
    sources = Sources(w)

    async def step(conn):
        area = await solo_places.area_source(connect_to(w), venue_of)(CALL)
        return area, await solo_inputs.collect(conn, CALL, area=area, walks=solo_places.walk_source(route), legs=sources.legs,
                                               cost_version=sources.cost_version, demo=demo), len(asked)
    return run(w, step)


def test_preferred_zone_is_the_only_area(w):
    add_solo(w, zone="B")
    area, found, asked = give(w, venue_of=venue)
    assert area == {"zone_ids": ["B"], "until": w.at("13:20:00")}  # 대기 마감 13:19 + 정차 60초
    assert (said(found), points(found), asked) == (("READY", None), ["POINT-01"], 1)
    assert (found["pickups"][0]["walk_seconds"], found["pickups"][0]["walk_source"]) == (120, "ROUTE")


@pytest.mark.parametrize("close", [lambda w: w.sql("update zones set status = 'CLOSED' where zone_id = 'B'"), lambda w: control(w, "13:00:00", "14:00:00")])
def test_closed_preferred_zone_is_not_replaced(w, close):
    add_solo(w, zone="B")
    close(w)
    area, found, asked = give(w, venue_of=venue)
    assert (area["zone_ids"], said(found), asked) == (["B"], ("EMPTY", "NO_OPEN_SPACE"), 0)


def test_without_a_preferred_zone_the_venue_is_searched(w):
    add_solo(w, zone=None)
    w.add("event_venues", event_venue_id="VENUE-2", name="다른 행사장")
    w.add("zones", zone_id="FAR", event_venue_id="VENUE-2", name="먼 구역", location="SRID=4326;POINT(127 37.5)", status="OPEN")
    area, found, _ = give(w, venue_of=venue)
    assert (area["zone_ids"], points(found)) == (["A", "B"], ["POINT-02", "POINT-01"])
    control(w, "13:00:00", "14:00:00")  # 통제된 B만 빠진다
    assert points(give(w, venue_of=venue)[1]) == ["POINT-02"]


def test_unknown_venue_is_held(w):
    async def nowhere(call_id):
        return None
    add_solo(w, zone=None)
    for venue_of in (None, nowhere):
        area, found, asked = give(w, venue_of=venue_of)
        assert (area, said(found), asked) == (None, ("HELD", "AREA_UNKNOWN"), 0)


def test_no_way_on_foot_is_not_a_missing_answer(w):
    add_solo(w, zone="B")
    assert said(give(w, NO_ROUTE)[1]) == ("EMPTY", "UNREACHABLE")


@pytest.mark.parametrize("answer", [
    TimeoutError(), RuntimeError("공급 실패"), None, {}, {"status": "TIMEOUT"}, {"status": "ERROR", "walk_seconds": 0},
    OK(None), OK(12.5), OK(True),
])
def test_missing_answer_is_never_zero_seconds(w, answer):
    add_solo(w, zone="B")
    assert said(give(w, answer)[1]) == ("HELD", "WALK_MISSING")
    assert give(w, answer, demo=True)[1]["pickups"][0]["walk_source"] == "ESTIMATE"  # 시연에서만 추정으로 표시된다


def test_same_place_is_really_zero_seconds(w):
    add_solo(w, zone="B")
    assert give(w, OK(0))[1]["pickups"][0]["walk_seconds"] == 0
    assert give(w, {"walk_seconds": 7, "polyline": []})[1]["pickups"][0]["walk_seconds"] == 7  # #357이 받기로 한 모양


def test_one_missing_point_holds_the_whole_venue(w):
    add_solo(w, zone=None)
    assert said(give(w, lambda n: OK(60) if n == 1 else TimeoutError(), venue_of=venue)[1]) == ("HELD", "WALK_MISSING")


def test_slow_route_does_not_wait_forever(monkeypatch):
    monkeypatch.setattr(solo_places, "TIME_LIMIT_SECONDS", 0.01)

    async def slow(origin, to):
        await asyncio.sleep(5)
    places = [{"pickup_point_id": str(n), "lat": 37.5, "lng": 127.0} for n in range(6)]
    assert asyncio.run(asyncio.wait_for(solo_places.walk_source(slow)({"lat": 37.5, "lng": 127.0}, places), 2)) == []


def test_unknown_call_has_no_area(w):
    assert run(w, lambda conn: solo_places.area_source(connect_to(w), venue)("C-NONE")) is None
