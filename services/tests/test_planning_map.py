"""DB의 지점·도로 구간이 지도가 되는지, 실제 보행망·내비와 이어지는지, 워커와 마이그레이션이 안전한지."""
import asyncio
import time

import psycopg
import pytest
from planning_world import ORIGIN, add_curb, add_sites, connect_to, control, estimate, forecast, offers, walk
from test_dispatch_store import dsn, run, w  # noqa: F401
from test_migrations import world  # noqa: F401
from test_nav_engine import at, build  # noqa: F401

import worker_plan
from navigation.engine import find_paths_to
from navigation.graph import distance_meters
from navigation.walking import find_walk_route
from planning.contract import PlanningError
from planning.spatial import site_map
from planning.supply import controls, ledger


def read_map(w, origins=(ORIGIN,), walk=walk):  # noqa: F811
    async def go(conn):
        centers = await site_map.read_centers(conn, origins)
        raw = await site_map.read(conn, await site_map.read_places(conn, "VENUE-1"), w.at("13:15:00"), await controls.read_blocks(conn, "VENUE-1", w.at("13:04:02")))
        return centers, await site_map.build(raw, centers, walk)
    return run(w, go)


def test_a_grid_center_is_where_the_forecast_grid_is(w):  # noqa: F811
    centers, _ = read_map(w, ["다사62004575", "다사62254600"])
    (lng, lat), (east, north) = centers.values()
    assert 127.06 < lng < east < 127.08 and 37.50 < lat < north < 37.52


def test_the_real_walking_map_gives_times_that_grow_with_distance(w):  # noqa: F811
    add_sites(w, "A")
    _, geo = read_map(w, ["다사62254600", "다사61754600"], find_walk_route)
    near, far = (geo["candidates"][0]["walk_sec"][o] for o in ("다사62254600", "다사61754600"))
    assert 0 < near < far < 3600


def test_an_unreachable_site_has_no_walking_time_instead_of_zero(w):  # noqa: F811
    async def blocked(here, pickup):
        return {"status": "NO_ROUTE", "walk_seconds": None}
    add_sites(w, "A")
    assert read_map(w, walk=blocked)[1]["candidates"][0]["walk_sec"] == {}


def test_a_walk_that_could_not_be_computed_stops_the_round_but_a_grid_off_the_map_does_not(w, monkeypatch):  # noqa: F811
    async def unknown(here, pickup):
        return None
    add_sites(w, "A")
    with pytest.raises(PlanningError, match="WALK_UNKNOWN"):
        read_map(w, walk=unknown)
    assert list(read_map(w, ["다사62254600", "다사92254600"], site_map.find_walk)[1]["candidates"][0]["walk_sec"]) == ["다사62254600"]
    monkeypatch.setattr("navigation.walking.find_walk_route", unknown)
    with pytest.raises(PlanningError, match="WALK_UNKNOWN"):
        read_map(w, ["다사62254600"], site_map.find_walk)


def test_bays_of_a_fixed_stand_are_kept_clear_on_the_curb(w):  # noqa: F811
    add_curb(w)
    w.sql("update zones set location = 'SRID=4326;POINT(127.073 37.51102)' where zone_id = 'A'")
    add_sites(w, "A")
    (start, end), = read_map(w)[1]["curbs"][0]["blocked_m"]
    assert end - start == 8 and 170 < start < end < 185  # 구간의 가운데에 승차장 칸 하나


def test_a_fixed_stand_on_a_bent_curb_is_cut_out_where_it_stands(w):  # noqa: F811
    line = "SRID=4326;LINESTRING(127.071 37.511, 127.075 37.511, 127.075 37.514)"
    add_curb(w, curb_line=line, sidewalk_line=line)
    w.sql("update zones set location = 'SRID=4326;POINT(127.075 37.5125)' where zone_id = 'A'")
    add_sites(w, "A")
    segment = read_map(w)[1]["curbs"][0]
    (start, end), = segment["blocked_m"]
    offset = round((start + end) / 10) * 5
    lng, lat = segment["points"][offset // 5][0]
    assert abs(distance_meters((lat, lng), (37.5125, 127.075)) - abs(offset - (start + end) / 2)) < .1


def test_the_lane_limit_and_the_walk_to_a_chosen_spot_come_from_the_map(w):  # noqa: F811
    async def slow_in_the_east(here, pickup):
        return {"status": "OK", "walk_seconds": 50 + round((pickup["lng"] - 127.071) * 10_000) ** 2}
    add_curb(w)
    w.sql("update planning_lanes set max_cars = 3")
    centers, geo = read_map(w, walk=slow_in_the_east)
    assert geo["lane_limits"] == {"R": 3}
    spot = {"passenger_point": [127.073, 37.511]}
    asyncio.run(site_map.measure([spot], centers, slow_in_the_east))
    assert spot["walk_sec"] == {ORIGIN: 450}


def test_a_bay_held_by_the_waiting_call_itself_stays_free_for_it(w):  # noqa: F811
    w.sql("set session_replication_role = replica")
    w.add("reservations", bay_id="A-2", proposal_id="mine", start_at=w.at("13:16:00"), end_at=w.at("13:17:00"), seat_count=1, status="HELD",
          expires_at=w.at("13:17:00"))
    w.sql("set session_replication_role = origin")
    counts = [run(w, lambda c, own=own: site_map.count_free(c, ["A"], w.at("13:15:00"), own)) for own in ([], ["mine"])]
    assert counts == [{}, {"A": 1}]


def test_the_map_version_ignores_controls_and_free_bays(w):  # noqa: F811
    add_sites(w)
    first = read_map(w)[1]["map_version"]
    control(w, "A")
    w.sql("update bays set status = 'CLOSED' where zone_id = 'B'")
    changed = read_map(w)[1]
    assert changed["map_version"] == first and changed["candidates"][1]["bays"] == 0
    w.sql("update planning_places set approach_heading = 270 where place_id = 'A'")
    assert read_map(w)[1]["map_version"] != first


def test_a_bay_held_by_a_trip_is_not_offered(w):  # noqa: F811
    add_sites(w)
    w.sql("set session_replication_role = replica")
    w.add("reservations", bay_id="A-2", proposal_id="x", start_at=w.at("13:16:00"), end_at=w.at("13:17:00"), seat_count=1, status="RESERVED",
          expires_at=w.at("13:17:00"))
    w.sql("set session_replication_role = origin")
    assert {c["candidate_id"]: c["bays_by_slot"] for c in read_map(w)[1]["candidates"]} == {"A": [0, 1], "B": [1, 1]}


@pytest.mark.parametrize("heading, meters", [(90, 300), (270, None), (30, 300), (29, None), (None, 300)])
def test_a_car_must_arrive_on_the_side_the_site_faces(build, heading, meters):  # noqa: F811
    graph = build({"a": (0, 0), "b": (500, 0)}, {1: (["a", "b"], {"oneway": "yes"})})
    (_, path), = find_paths_to(graph, [(at(100, 0), None)], at(400, 0), arrival_heading=heading)
    assert (path and round(path.meters)) == meters


@pytest.mark.parametrize("gap, meters", [(10, 300), (60, None)])
def test_the_lane_facing_the_site_is_used_even_when_the_opposite_one_is_nearer(build, gap, meters):  # noqa: F811
    """반대 방향 차로가 1m 앞에 있다. 맞는 차로가 너무 멀면 다른 길로 본다."""
    graph = build({"a": (0, 0), "b": (500, 0), "c": (500, gap), "d": (0, gap)},
                  {1: (["a", "b"], {"oneway": "yes"}), 2: (["b", "c"], {}), 3: (["c", "d"], {"oneway": "yes"}), 4: (["d", "a"], {})})
    (_, path), = find_paths_to(graph, [(at(100, 0), 90)], at(400, gap - 1), arrival_heading=90)
    assert (path and round(path.meters)) == meters


def test_a_road_that_only_starts_at_the_site_is_not_the_way_in(build):  # noqa: F811
    graph = build({"a": (0, 0), "b": (500, 0), "c": (500, 300)}, {1: (["a", "b"], {"oneway": "yes"}), 2: (["b", "c"], {"oneway": "yes"})})
    east, north = (next(find_paths_to(graph, [(at(100, 0), None)], at(500, 0), arrival_heading=h))[1] for h in (90, 0))
    assert east and round(east.meters) == 400 and north is None


def test_a_car_on_a_two_way_road_goes_around_to_face_the_site(build):  # noqa: F811
    graph = build({"a": (0, 0), "b": (500, 0), "c": (500, 200), "d": (0, 200), "e": (700, 0), "f": (700, 200)},
                  {1: (["a", "b"], {}), 2: (["b", "c", "d", "a"], {}), 3: (["b", "e", "f", "c"], {})})
    straight, around = (next(find_paths_to(graph, [(at(100, 0), 90)], at(400, 0), arrival_heading=h))[1].meters for h in (90, 270))
    assert around > straight + 100


# 워커

def work(w, seconds=5, until=lambda: False, **given):  # noqa: F811
    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(worker_plan.run(connect_to(w), stop, "VENUE-1", [ORIGIN], walk=walk, interval=.02, **given))
        for _ in range(int(seconds / .02)):
            if await asyncio.to_thread(until):
                break
            await asyncio.sleep(.02)
        stop.set()
        await asyncio.wait_for(task, 5)
    asyncio.run(go())


def test_the_worker_applies_controls_while_the_forecast_hangs(w):  # noqa: F811
    add_sites(w)
    w.driver("V2")
    w.sql("update calls set status = 'CANCELED'")
    work(w, read_forecast=forecast(), estimate=estimate(), until=lambda: w.count("zone_recommendations") > 0)
    assert {o[2] for o in offers(w)} == {"OFFERED"}
    hanging, seen, controlled = [], [], []

    def is_closed():
        """예측이 멈춘 뒤에 통제를 넣는다"""
        if hanging and not controlled:
            controlled.extend({o[1] for o in offers(w)})
            for zone in controlled:
                control(w, zone)
        return bool(controlled and hanging) and w.count("zone_recommendations", "closed_at is null") == 0 and not seen.append(1)

    async def hang(*_):
        hanging.append(1)
        try:
            await asyncio.Event().wait()
        finally:
            hanging.pop()
    work(w, read_forecast=hang, estimate=estimate(), until=is_closed)
    assert seen and {o[3] for o in offers(w)} == {"STOP_CONTROL"}


@pytest.mark.parametrize("step", ["generate", "build_zones"])
def test_controls_are_applied_while_a_large_plan_is_being_computed(w, monkeypatch, step):  # noqa: F811
    from planning import cycle
    add_sites(w)
    w.sql("update calls set status = 'CANCELED'")
    began = []
    monkeypatch.setattr(cycle, step, lambda *a, **k: (began.append(time.monotonic()), time.sleep(3)))

    def is_applied():
        if began and not w.count("zone_controls"):
            control(w, "A")
        return w.one("select max(control_version) from planning_controls") == 2
    applied = []
    work(w, read_forecast=forecast(), estimate=estimate(), until=lambda: is_applied() and (applied.append(time.monotonic()) or True))
    assert applied[0] - began[0] < 2.9


def test_a_control_change_starts_a_plan_without_waiting_a_minute(w):  # noqa: F811
    add_sites(w)
    w.sql("update calls set status = 'CANCELED'")
    changed = []

    def is_replanned():
        if w.count("planning_runs") and not changed:
            changed.append(w.one("select max(control_version) from planning_runs"))
            control(w, "A")
        return bool(changed) and w.one("select max(control_version) from planning_runs") > changed[0]
    work(w, read_forecast=forecast(), estimate=estimate(), until=is_replanned)
    assert is_replanned()


def test_without_arrival_times_the_worker_only_reads_controls(w):  # noqa: F811
    add_sites(w)
    work(w, until=lambda: w.count("planning_controls") > 0)
    assert w.count("planning_controls") == 1 and w.count("planning_runs") == 0


# 마이그레이션

def test_the_downgrade_keeps_allocation_recommendations_and_refuses_to_drop_answers(world):  # noqa: F811
    from sqlalchemy.exc import DBAPIError
    from test_migrations import tables
    from test_zone_allocation_tables import allocation, recommendation
    w = world  # noqa: F811
    recommendation(w, allocation(w))
    w.down("0020")
    indexes = "select indexname, indexdef from pg_indexes where schemaname = 'public' order by 1"
    before = tables(w.conn), w.sql(indexes)
    w.up("head")
    w.down("0020")
    assert (tables(w.conn), w.sql(indexes)) == before
    w.up("head")
    w.add("planning_call_holds", call_id="C-1042", event_venue_id="VENUE-1", slot_at=w.at("13:15:00"), candidate_id="A", place_key="k", version=1, status="PAUSED", control_version=1, updated_at=w.at("13:00:00"))
    with pytest.raises(DBAPIError, match="약속"):
        w.down("0020")
    assert w.count("planning_call_holds") == 1


def test_one_car_and_one_driver_hold_one_open_recommendation(world):  # noqa: F811
    from test_zone_allocation_tables import allocation, recommendation
    w = world  # noqa: F811
    add_sites(w)
    w.sql("""insert into planning_runs (plan_id, event_venue_id, generation, forecast_id, control_version, map_version, model_version, fleet_id, signature,
             issued_at, valid_until, bucket_at, unplaced_teams, review_teams, later_teams, unknown_cells, idle_taxi_count)
             values ('p1', 'VENUE-1', 1, 'f', 1, 'm', 'm', 'f', 's', %s, %s, %s, 0, 0, 0, 0, 0)""", w.at("13:04:00"), w.at("13:06:00"), w.at("13:15:00"))
    planned = {"allocation_id": None, "plan_id": "p1", "event_venue_id": "VENUE-1", "driver_id": "D-V1", "vehicle_id": "V1", "zone_id": "A", "area_id": "A",
               "candidate_id": "A", "place_key": "k", "slot_at": w.at("13:15:00"),
               "slot_end": w.at("13:25:00"), "control_version": 1, "policy_revision": 1, "seat_count": 1, "is_pool": False, "taxi_type": "MEDIUM"}
    recommendation(w, **planned)
    w.sql("update shifts set duty_status = 'OFFLINE', offline_at = clock_timestamp()")
    w.add("shifts", shift_id="S-again", driver_id="D-V1", vehicle_id="V1", registration_id="REG-V1", online_at=w.at("13:03:00"))
    with pytest.raises(psycopg.errors.UniqueViolation):
        recommendation(w, **{**planned, "shift_id": "S-again"})
    for wrong in ({"allocation_id": allocation(w)}, {"plan_id": None}, {"policy_revision": None}):
        with pytest.raises(psycopg.errors.CheckViolation):
            recommendation(w, **{**planned, **wrong})
    w.driver("V2")
    w.sql("update zone_recommendations set status = 'CLOSED', closed_at = clock_timestamp()")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):  # 근무와 다른 기사·차량을 적을 수 없다
        recommendation(w, **{**planned, "shift_id": "S-V2", "vehicle_id": "V2"})


def test_an_allocation_recommendation_holds_the_same_car_and_driver(world):  # noqa: F811
    from test_zone_allocation_tables import allocation, recommendation
    w = world  # noqa: F811
    recommendation(w, allocation(w))
    filled = w.sql("select r.driver_id = s.driver_id, r.vehicle_id = s.vehicle_id, event_venue_id, zone_id, slot_at is not null"
                   " from zone_recommendations r join shifts s using (shift_id)")
    assert filled[0][:2] == (True, True) and None not in filled[0]
    w.down("0020")
    w.up("head")  # 이미 있던 추천도 채운다
    assert w.one("select count(*) from zone_recommendations where driver_id is not null and slot_end - slot_at = interval '10 minutes'") == 1


def test_an_allocation_for_a_zone_of_another_venue_stops_the_upgrade(world):  # noqa: F811
    from sqlalchemy.exc import DBAPIError
    from test_zone_allocation_tables import allocation
    w = world  # noqa: F811
    w.add("event_venues", event_venue_id="VENUE-2", name="옆")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        allocation(w, event_venue_id="VENUE-2")
    w.down("0020")
    wrong = allocation(w, event_venue_id="VENUE-2")
    with pytest.raises(DBAPIError, match="행사장"):
        w.up("head")
    w.sql("delete from zone_allocations where allocation_id = %s", wrong)
    w.up("head")


def test_a_refusal_made_before_the_upgrade_still_rests_the_driver(world):  # noqa: F811
    from test_zone_allocation_tables import allocation, recommendation
    w = world  # noqa: F811
    w.down("0020")
    recommendation(w, allocation(w), status="DECLINED", responded_at="2027-01-05T05:02:00Z", closed_at="2027-01-05T05:02:00Z")
    w.up("head")
    assert w.one("select 1 from zone_recommendations where driver_id is not null and status = 'DECLINED'") == 1


@pytest.mark.parametrize("keep, name", [("update planning_places set permission = 'BLOCKED'", "승차 지점"), ("delete from planning_places", "진입로")])
def test_the_downgrade_stops_while_anything_of_0021_is_left(world, keep, name):  # noqa: F811
    from sqlalchemy.exc import DBAPIError
    add_sites(world, "A")
    world.sql(keep)
    with pytest.raises(DBAPIError, match=name):
        world.down("0020")


@pytest.mark.parametrize("change, error", [
    *((f"update planning_curbs set {wrong}", "CheckViolation") for wrong in (
        "bay_meters = 'NaN'", "bay_meters = 101", "margin_meters = 'NaN'", "margin_meters = 1001", "bays = 0", "bays = 101")),
    ("update planning_places set valid_to = 'infinity'", "CheckViolation"), ("update planning_places set valid_from = '-infinity'", "CheckViolation"),
    ("update planning_places set event_venue_id = 'VENUE-2' where place_id = 'A'", "ForeignKeyViolation"),
    ("update planning_places set place_id = 'B' where place_id = 'A'", "UniqueViolation"),
    ("update planning_places set zone_id = 'B' where place_id = 'A'", "UniqueViolation"),
    ("update planning_places set place_id = 'road@10' where place_id = 'A'", "CheckViolation"),
    *((f"update planning_curbs set blocked_meters = '{wrong}'", "CheckViolation") for wrong in (
        '{"a": 1}', "[[0, 1e5000]]", "[[0, 100001]]", "[1]", "[[1]]", "[[1, 2, 3]]", '[["1", "2"]]', "[[5, 5]]", "[[9, 2]]", "[[-1, 2]]", "[[null, 2]]", "[[0, 1], [3]]"))])
def test_the_map_cannot_hold_places_that_would_break_control_checks(w, change, error):  # noqa: F811
    add_sites(w)
    add_curb(w, blocked_meters="[[0, 10.5], [20, 30]]")
    w.add("event_venues", event_venue_id="VENUE-2", name="옆")
    with pytest.raises(getattr(psycopg.errors, error)):
        w.sql(change)


def test_the_downgrade_keeps_approved_places_and_waits_for_a_promise_being_saved(world):  # noqa: F811
    from sqlalchemy.exc import DBAPIError
    from test_migrations import wait_for_lock
    w = world  # noqa: F811
    add_sites(w, "A")
    with pytest.raises(DBAPIError, match="승차 지점"):
        w.down("0020")
    w.sql("delete from planning_places")
    w.sql("delete from planning_lanes")

    async def main():
        async with await psycopg.AsyncConnection.connect(w.dsn) as other:
            await other.execute("insert into planning_call_holds (call_id, event_venue_id, candidate_id, place_key, slot_at, version, status, control_version, updated_at)"
                                " values ('C-1042', 'VENUE-1', 'A', 'k', now(), 1, 'HELD', 1, now())")
            task = asyncio.create_task(asyncio.to_thread(w.down, "0020"))
            await asyncio.to_thread(wait_for_lock, w)
            await other.commit()
            return (await asyncio.gather(task, return_exceptions=True))[0]
    assert "약속" in str(asyncio.run(main())) and w.count("planning_call_holds") == 1


def test_applying_controls_and_answering_at_once_leaves_one_ending(w):  # noqa: F811
    add_sites(w)
    w.sql("update calls set status = 'CANCELED'")
    w.sql("update dispatch_presence set phase = 'NEARBY', zone_id = null, arrived_at = null")
    run(w, lambda c: ledger.apply_controls(c, "VENUE-1"))
    from planning import cycle
    asyncio.run(cycle.run(connect_to(w), "VENUE-1", [ORIGIN], forecast((1, 0)), estimate(), walk=walk))
    (offer, driver, zone), = w.sql("select recommendation_id, driver_id, zone_id from zone_recommendations")
    control(w, zone)
    applied, answered = run(w, lambda c: ledger.apply_controls(c, "VENUE-1"), lambda c: ledger.respond(c, offer, driver, "ACCEPTED"))
    assert applied in (0, 1) and isinstance(answered, PlanningError) and str(answered) == "CLOSED"
    assert offers(w) == [(driver, zone, "CLOSED", "STOP_CONTROL")]
