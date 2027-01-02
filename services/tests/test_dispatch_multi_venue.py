import asyncio

import pytest
from test_dispatch_party_flow import CALL as PARTY_CALL
from test_dispatch_party_flow import add_party
from test_dispatch_reservation_worker import JOB, cycle, prepare, venue
from test_dispatch_solo_inputs import CALL, FAR, control
from test_dispatch_solo_resume import needs_db, worker as worker
from test_dispatch_solo_sources import start
from test_dispatch_store import dsn as dsn, run, w as w

import worker_dispatch
from dispatch import pipeline
from dispatch.solo_sources import venue_sources
from navigation.schemas import RouteIn, RouteOut

VENUES = "VENUE-1,VENUE-2"


def split_venues(w) -> None:
    w.add("event_venues", event_venue_id="VENUE-2", name="두 번째 행사장")
    w.sql(
        "update zones set event_venue_id = 'VENUE-2', location = %s where zone_id = 'A'",
        FAR,
    )


@needs_db
def test_solo_and_party_use_their_own_venues_in_one_cycle(w, worker) -> None:
    split_venues(w)
    w.sql("update calls set origin = %s where call_id = %s", FAR, CALL)
    w.driver("V2", zone="A", phase="WAITING", arrived="13:00:00")
    add_party(w)

    async def find(here: dict, pickup: dict) -> dict:
        return {"status": "OK", "walk_seconds": 0 if here == pickup else 200}

    async def calculate(req: RouteIn, traffic) -> RouteOut:
        return RouteOut(status="OK", distance_meters=1200, duration_seconds=180)

    async def current() -> None:
        return None

    given = venue_sources(VENUES, "MAP-2", find=find, calculate=calculate, current=current)
    asyncio.run(pipeline.start_solo(worker.connect, given))
    worker.cycle()
    calls = w.sql("select request_body -> 'calls' -> 0 from dispatch_jobs")
    assert {
        c["call_id"]: [p["zone_id"] for p in c["pickup_candidates"]] for (c,) in calls
    } == {CALL: ["A"], PARTY_CALL: ["B"]}
    assert w.sql(
        "select zone_id, seat_count from reservations join bays using (bay_id) "
        "order by zone_id"
    ) == [("A", 1), ("B", 3)]
    assert w.count("driver_requests") == 2


@needs_db
def test_reservation_uses_the_second_venue_on_equal_walk_times(w, monkeypatch) -> None:
    prepare(w, monkeypatch)
    split_venues(w)
    assert cycle(w, venue(venue_id=VENUES))[JOB]["outcome"] == "APPLIED"
    assert w.one("select zone_id from reservations join bays using (bay_id)") == "A"
    assert w.count("driver_requests") == 1


@needs_db
@pytest.mark.parametrize("other", [240, 180, None, "NO_ROUTE"])
def test_shortest_walk_keeps_all_zones_at_only_that_venue(w, worker, other) -> None:
    split_venues(w)
    w.zone("C", "POINT-03", "C-1")
    w.sql(
        "update zones set event_venue_id = 'VENUE-2', location = %s where zone_id = 'C'",
        FAR,
    )

    async def find(here: dict, pickup: dict) -> dict | None:
        seconds = other if here == pickup else 180
        if seconds == "NO_ROUTE":
            return {"status": "NO_ROUTE", "walk_seconds": None}
        return None if seconds is None else {"status": "OK", "walk_seconds": seconds}

    sources = venue_sources(VENUES, "MAP-2", find=find)
    made = run(w, lambda conn: sources.build(conn, CALL))
    assert asyncio.run(made.area(CALL))["zone_ids"] == ["A", "C"]


@needs_db
def test_chosen_zone_wins_and_never_falls_back(w, worker) -> None:
    split_venues(w)
    w.sql("update call_conditions set zone_id = 'B' where call_id = %s", CALL)
    start(worker, venue="VENUE-2")
    assert w.count("dispatch_jobs") == 0
    start(worker, venue=VENUES, seconds=301)
    assert w.one("select zone_id from reservations join bays using (bay_id)") == "B"


@needs_db
def test_empty_venue_and_missing_policy_do_not_block_dispatch(w, worker) -> None:
    split_venues(w)
    w.add("event_venues", event_venue_id="EMPTY", name="빈 행사장")
    w.sql("delete from dispatch_pickup_policy where zone_id = 'A'")
    w.sql("update call_conditions set zone_id = 'A' where call_id = %s", CALL)
    start(worker, venue="EMPTY,VENUE-2,VENUE-1")
    assert w.count("dispatch_jobs") == 0
    w.sql("update call_conditions set zone_id = null where call_id = %s", CALL)
    start(worker, venue="EMPTY,VENUE-2,VENUE-1")
    assert w.one("select zone_id from reservations join bays using (bay_id)") == "B"


@needs_db
def test_worker_skips_and_logs_bad_ids_once(w, worker, monkeypatch, caplog) -> None:
    monkeypatch.setenv("DISPATCH_ROUTE_COST_VERSION", "MAP-2")
    monkeypatch.setenv("DISPATCH_SOLO_VENUE_ID", " UNKNOWN, , VENUE-1 ,VENUE-1")
    sources = worker_dispatch.solo_sources()
    for _ in range(2):
        made = run(w, lambda conn: sources.build(conn, CALL))
        assert asyncio.run(made.area(CALL))["zone_ids"] == ["A", "B"]
    assert caplog.text.count("빈 행사장 ID") == 1
    assert caplog.text.count("중복 행사장 ID를 건너뜀: VENUE-1") == 1
    assert caplog.text.count("등록되지 않은 행사장 ID를 건너뜀: UNKNOWN") == 1


def test_only_empty_ids_disable_dispatch(monkeypatch, caplog) -> None:
    monkeypatch.setenv("DISPATCH_ROUTE_COST_VERSION", "MAP-2")
    monkeypatch.setenv("DISPATCH_SOLO_VENUE_ID", " , ")
    assert worker_dispatch.solo_sources() is None
    assert "빈 행사장 ID" in caplog.text


@needs_db
@pytest.mark.parametrize(
    "closed, blocked, farther, expected",
    [
        ("A", None, 200, ["B"]),
        (None, ("12:00:00", None), 200, ["B"]),
        (None, ("14:00:00", None), 200, ["A"]),
        ("AB", None, 200, ["A"]),
        ("A", None, None, None),
    ],
)
def test_nearest_venue_is_chosen_among_usable_zones(
    w, worker, closed, blocked, farther, expected
) -> None:
    split_venues(w)
    for zone in closed or "":
        w.sql("update zones set status = 'CLOSED' where zone_id = %s", zone)
    if blocked:
        control(w, *blocked, zone="A")

    async def find(here: dict, pickup: dict) -> dict | None:
        seconds = farther if here == pickup else 100
        return None if seconds is None else {"status": "OK", "walk_seconds": seconds}

    sources = venue_sources(VENUES, "MAP-2", find=find)
    made = run(w, lambda conn: sources.build(conn, CALL))
    assert (made and asyncio.run(made.area(CALL))["zone_ids"]) == expected
