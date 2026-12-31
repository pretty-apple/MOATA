"""배분의 저장, 워커 회차, 운영자 조회 (#499). J17 시험 세계의 지금은 13:04:02라 배분 구간은 13:10이다."""
import asyncio
import logging
import math
import os
import threading
import time
from datetime import timedelta

import pytest
from test_dispatch_admin_api import client, get, operator  # noqa: F401
from test_dispatch_pipeline import connect, w  # noqa: F401
from test_dispatch_store import dsn, run  # noqa: F401
from test_dispatch_worker import run_worker

from core import permissions
from dispatch import zone_allocations, zone_supply
from prediction import replays

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
VENUE = "venue_z_jamsil"
ZONES = ["zone_jamsil_arena", "zone_jamsil_east", "zone_jamsil_station"]
BUCKET = "2026-12-24T13:10:00Z"
QUERY = f"/zone-allocations?event_venue_id={VENUE}"
SAVED = ("select zone_id, expected_taxi_people, capacity, existing_taxi_count, assigned_taxi_count, total_taxi_count,"
         " unassigned_taxi_count from zone_allocations order by computed_at, zone_id")


@pytest.fixture
def jamsil(w):  # noqa: F811
    w.add("event_venues", event_venue_id=VENUE, name="잠실 재생")
    for zone in ZONES:
        w.add("zones", zone_id=zone, event_venue_id=VENUE, name=f"{zone} 승차장",
              location="SRID=4326;POINT(127.07 37.515)", status="OPEN")
    w.driver("V2", zone="zone_jamsil_east", phase="WAITING", arrived="13:00:00")
    w.operator = w.one("insert into operators (auth_subject, password_hash, display_name, role) values ('op-replay', 'x', '재생', 'ADMIN')"
                       " returning operator_id")
    return w


def change(w, call, *args):  # noqa: F811
    async def go(conn):
        async with conn.transaction():
            return await call(conn, w.operator, *args)
    return run(w, go)


def start(w, extra=29):  # noqa: F811
    body = replays.ReplayIn(scenario_id="jamsil-2024-08-03", event_venue_id=VENUE, started_at=w.at("13:04:02"), extra_taxi_count=extra)
    return change(w, replays._start, body)["replay_id"]


def refresh(connect):  # noqa: F811
    return asyncio.run(zone_allocations.refresh(connect, VENUE))


def move_clock(w, replay_id, minutes=0):  # noqa: F811
    """이야기 속 시작 + minutes가 지금이 되게 옮긴다. 시험 시계는 멈춰 있어 minutes가 같으면 그동안 시계가 흘러야 시작 시각이 바뀐다."""
    story = replays.SCENARIOS["jamsil-2024-08-03"].story_started_at + timedelta(minutes=minutes)
    change(w, replays._move_clock, replay_id, story)


def count(w):  # noqa: F811
    return w.count("zone_allocations")


def test_a_replay_saves_one_row_per_zone_once(jamsil, connect):  # noqa: F811
    replay_id = start(jamsil)

    async def forecast(conn):
        return await replays.load_egress_forecast(conn, VENUE)
    people = {z["pickup_zone_id"]: next(b["taxi_people"] for b in z["buckets"] if b["from"] == BUCKET)
              for z in run(jamsil, forecast)["zones"]}

    assert refresh(connect) is True and refresh(connect) is False  # 같은 초의 예측은 다시 저장하지 않는다

    rows = jamsil.sql(SAVED)
    assert [r[0] for r in rows] == ZONES and sum(people.values()) > 0
    for zone, expected, capacity, existing, assigned, total, unassigned in rows:
        assert (expected, capacity, existing) == (people[zone], 10, int(zone == "zone_jamsil_east"))
        assert assigned == max(existing, min(math.ceil(people[zone] / 1.5), 10))
        assert (total, unassigned) == (30, 30 - sum(r[4] for r in rows))  # 기다리는 V2와 모의 차량 29대
    assert jamsil.sql("select distinct replay_id, event_venue_id, bucket_at, arrive_by, people_per_taxi::float from zone_allocations") == [
        (replay_id, VENUE, jamsil.at("13:10:00"), jamsil.at("13:10:00"), 1.5)]


def test_a_closed_zone_is_saved_with_no_capacity(jamsil, connect):  # noqa: F811
    start(jamsil)
    jamsil.sql("update zones set status = 'CLOSED' where zone_id = 'zone_jamsil_east'")
    refresh(connect)
    assert jamsil.sql("select capacity, existing_taxi_count, assigned_taxi_count from zone_allocations where zone_id = 'zone_jamsil_east'") == [
        (0, 1, 1)]


def test_without_a_replay_nothing_is_saved(jamsil, connect):  # noqa: F811
    assert refresh(connect) and count(jamsil) == 0


@pytest.mark.parametrize("zone, reason", [("zone_not_in_scenario", "ZONES_MISMATCH"), (None, "PICKUP_ZONES_NOT_READY")],
                         ids=["예측에 없는 승차장", "예측에 쓸 승차장 없음"])
def test_zones_that_do_not_match_the_forecast_hold_the_plan(jamsil, connect, caplog, zone, reason):  # noqa: F811
    start(jamsil)
    if zone:
        jamsil.add("zones", zone_id=zone, event_venue_id=VENUE, name="새 승차장", location="SRID=4326;POINT(127 37.5)", status="OPEN")
    else:
        jamsil.sql("update zones set event_venue_id = 'VENUE-1' where event_venue_id = %s", VENUE)
    with caplog.at_level(logging.WARNING, "uvicorn.error"):
        assert refresh(connect)
    assert count(jamsil) == 0 and reason in caplog.text


def test_rows_are_saved_all_or_none(jamsil, connect, monkeypatch):  # noqa: F811
    start(jamsil)
    save = zone_allocations.allocate

    def broken(*args):
        plan = save(*args)
        plan["zones"][-1]["taxi_people"] = -1
        return plan
    monkeypatch.setattr(zone_allocations, "allocate", broken)
    with pytest.raises(Exception, match="expected_taxi_people"):
        refresh(connect)
    assert count(jamsil) == 0


@pytest.mark.parametrize("between", ["종료", "시계 이동", "구간 경계"])
def test_nothing_is_saved_when_the_replay_or_bucket_changes_after_the_supply_is_read(jamsil, connect, monkeypatch, between):  # noqa: F811
    replay_id = start(jamsil)
    load = zone_supply.load

    async def then_change(*args):
        found = await load(*args)

        def apply():
            if between == "종료":
                change(jamsil, replays._end, replay_id)
            elif between == "시계 이동":
                move_clock(jamsil, replay_id, minutes=1)
            else:
                jamsil.set("13:10:00")
        await asyncio.to_thread(apply)
        return found
    monkeypatch.setattr(zone_supply, "load", then_change)
    assert refresh(connect) is False and count(jamsil) == 0


def test_ending_the_replay_waits_for_the_save_in_progress(client, jamsil, connect, monkeypatch):  # noqa: F811
    replay_id = start(jamsil)
    save, ending = zone_allocations.allocate, []

    def while_ending(*args):
        ending.append(threading.Thread(target=change, args=(jamsil, replays._end, replay_id)))
        ending[0].start()
        until = time.monotonic() + 10
        while not jamsil.one("select count(*) from pg_stat_activity where datname = current_database() and wait_event_type = 'Lock'"):
            assert time.monotonic() < until, "종료가 저장을 기다리지 않음"
            time.sleep(0.01)
        return save(*args)
    monkeypatch.setattr(zone_allocations, "allocate", while_ending)
    assert refresh(connect)
    ending[0].join(10)
    assert count(jamsil) == 3 and jamsil.one("select ended_at from event_replays where replay_id = %s", replay_id)
    assert get(client, operator(jamsil), QUERY) is None


def test_the_operator_reads_the_latest_plan_and_changes_nothing(client, jamsil, connect):  # noqa: F811
    token = operator(jamsil)
    assert get(client, token, QUERY) is None
    replay_id = start(jamsil)
    assert get(client, token, QUERY) is None
    refresh(connect)
    before = jamsil.sql("select * from zone_allocations order by allocation_id")

    found = get(client, token, QUERY)

    assert jamsil.sql("select * from zone_allocations order by allocation_id") == before
    zones = found.pop("zones")
    assert found == {"computed_at": jamsil.z("13:04:02"), "forecast_computed_at": jamsil.z("13:04:02"), "bucket_at": BUCKET,
                     "arrive_by": BUCKET, "is_replay": True, "people_per_taxi": 1.5, "total_taxi_count": 30,
                     "unassigned_taxi_count": jamsil.one("select distinct unassigned_taxi_count from zone_allocations")}
    assert [z["pickup_zone_id"] for z in zones] == ZONES
    assert set(zones[0]) == {"pickup_zone_id", "name", "capacity", "expected_taxi_people", "existing_taxi_count", "assigned_taxi_count"}
    assert zones[1]["name"] == "zone_jamsil_east 승차장" and zones[1]["existing_taxi_count"] == 1

    jamsil.set("13:04:03")
    move_clock(jamsil, replay_id, minutes=1)
    refresh(connect)
    assert count(jamsil) == 6 and get(client, token, QUERY)["computed_at"] == jamsil.z("13:04:03")

    jamsil.set("13:19:59")
    assert get(client, token, QUERY) is not None
    jamsil.set("13:20:00")  # 13:10 구간이 지났다
    assert get(client, token, QUERY) is None
    jamsil.set("13:04:03")
    change(jamsil, replays._end, replay_id)
    assert get(client, token, QUERY) is None


def assert_adds_up(plan, total):
    assert plan["total_taxi_count"] == total == sum(z["assigned_taxi_count"] for z in plan["zones"]) + plan["unassigned_taxi_count"]


def test_supply_read_earlier_but_saved_later_is_not_the_latest(client, jamsil, connect, monkeypatch):  # noqa: F811
    start(jamsil)
    load, stalled = zone_supply.load, []

    async def stall_first(*args):
        found = await load(*args)
        if not stalled:  # A가 읽은 뒤 통제되고, B가 읽어 저장한 다음에야 A가 저장한다
            stalled.append(True)
            jamsil.sql("update zones set status = 'CLOSED' where zone_id = 'zone_jamsil_east'")
            jamsil.set("13:04:03")
            assert await zone_allocations.refresh(connect, VENUE)
            jamsil.set("13:04:04")
        return found
    monkeypatch.setattr(zone_supply, "load", stall_first)
    assert refresh(connect) and count(jamsil) == 6

    found = get(client, operator(jamsil), QUERY)

    assert found["zones"][1]["capacity"] == 0 and found["computed_at"] == jamsil.z("13:04:03")


def test_a_recomputation_in_the_same_second_does_not_mix_into_the_saved_plan(client, jamsil, connect):  # noqa: F811
    jamsil.sql("update zones set event_venue_id = 'VENUE-1' where zone_id = 'zone_jamsil_station'")
    start(jamsil)
    token = operator(jamsil)
    assert refresh(connect)
    jamsil.sql("update zones set event_venue_id = %s where zone_id = 'zone_jamsil_station'", VENUE)
    jamsil.driver("V3")

    assert refresh(connect) is False and count(jamsil) == 2
    assert_adds_up(get(client, token, QUERY), 30)

    jamsil.set("13:04:03")
    assert refresh(connect) is True and count(jamsil) == 5
    found = get(client, token, QUERY)
    assert [z["pickup_zone_id"] for z in found["zones"]] == ZONES
    assert_adds_up(found, 31)


def test_a_clock_moved_in_the_same_second_is_saved_in_the_next_one(jamsil, connect):  # noqa: F811
    replay_id = start(jamsil)
    step = zone_allocations.rounds(connect)
    asyncio.run(step())
    move_clock(jamsil, replay_id, minutes=1)
    asyncio.run(step())
    assert count(jamsil) == 3
    jamsil.set("13:04:03")
    asyncio.run(step())
    assert count(jamsil) == 6


def test_a_plan_is_read_whole_or_not_at_all_as_its_bucket_ends(client, jamsil, connect):  # noqa: F811
    start(jamsil)
    token = operator(jamsil)
    refresh(connect)
    jamsil.sql("create sequence fake.ticks")
    # 시각을 물을 때마다 1초씩 흐른다. 첫 번째 답은 구간이 끝나기 2초 전이다
    jamsil.sql("create or replace function fake.clock_timestamp() returns timestamptz language sql volatile"
               " as $$ select '2026-12-24T13:19:57Z'::timestamptz + nextval('fake.ticks') * interval '1 second' $$")
    try:
        found = get(client, token, QUERY)
    finally:
        jamsil.sql("create or replace function fake.clock_timestamp() returns timestamptz language sql volatile"
                   " as $$ select coalesce((select at from fake.clock), pg_catalog.clock_timestamp()) $$")
        jamsil.sql("drop sequence fake.ticks")
    assert found is None or [z["pickup_zone_id"] for z in found["zones"]] == ZONES


def test_reading_needs_permission(client, jamsil, monkeypatch):  # noqa: F811
    monkeypatch.setitem(permissions.PERMISSIONS, "CUSTOMER_SUPPORT", [])
    get(client, operator(jamsil, "CUSTOMER_SUPPORT"), QUERY, 403, "PERMISSION_DENIED")
    assert client.get("/api/v1/admin" + QUERY).status_code == 401


def test_a_round_computes_only_after_a_change_or_a_minute(jamsil, connect):  # noqa: F811
    replay_id = start(jamsil)
    step = zone_allocations.rounds(connect)

    def at(clock):
        jamsil.set(clock)
        asyncio.run(step())
        return count(jamsil)
    assert [at("13:04:02"), at("13:04:40"), at("13:05:01")] == [3, 3, 3]
    assert at("13:05:02") == 6  # 마지막 계산 뒤 60초
    move_clock(jamsil, replay_id)
    assert at("13:05:10") == 9  # 재생 시계가 옮겨졌다
    assert at("13:09:59") == 12
    assert at("13:10:00") == 15  # 구간이 바뀌었다
    assert at("13:10:01") == 15
    start(jamsil)
    assert at("13:10:02") == 18  # 새 재생


def test_a_venue_that_fails_does_not_stop_the_others(jamsil, connect, monkeypatch):  # noqa: F811
    start(jamsil)
    jamsil.sql("insert into event_replays (scenario_id, event_venue_id, story_started_at, started_at)"
               " select scenario_id, 'VENUE-1', story_started_at, started_at from event_replays")
    load, asked = zone_supply.load, []

    async def fail_first(conn, venue_id, *args):
        asked.append(venue_id)
        if venue_id == "VENUE-1":
            raise RuntimeError
        return await load(conn, venue_id, *args)
    monkeypatch.setattr(zone_supply, "load", fail_first)
    asyncio.run(zone_allocations.rounds(connect)())
    assert asked == ["VENUE-1", VENUE] and count(jamsil) == 3


def test_the_worker_saves_the_plan(jamsil, connect):  # noqa: F811
    start(jamsil)
    run_worker(connect, lambda: count(jamsil) == 3)
