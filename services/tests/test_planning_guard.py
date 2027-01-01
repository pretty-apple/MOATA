"""확인한 것이 저장할 때까지 그대로인지, 일부가 느리거나 끊겨도 나머지가 도는지. 지도 변경과 수락의 순서, 구간이 밀릴 때의 중복 추천도 여기서 본다."""
import asyncio
import json

import psycopg
import pytest
from planning_world import ORIGIN, add_curb, add_place, connect_to, control, estimate, forecast, offers, walk
from test_dispatch_store import dsn, run, w  # noqa: F401
from test_migrations import world  # noqa: F401
from test_planning_ledger import answer, apply_controls, closed, finish, hold, keep, p, plan, promise, read_ledger, respond, waiting  # noqa: F401
from test_planning_race import accept, asked
from test_planning_recheck import doing, move_to, pair, reserve, totals, work

from planning import cycle
from planning.contract import PlanningError
from planning.supply import calls, controls, ledger

LINE = "SRID=4326;LINESTRING(127.071 37.511, 127.075 37.511)"


def only(p, *vehicles):  # noqa: F811
    """이 차들만 근무한다."""
    p.sql("update shifts set duty_status = 'OFFLINE', offline_at = clock_timestamp() where vehicle_id <> all(%s)", list(vehicles))


def next_venue(p, location="SRID=4326;POINT(127.0731 37.5154)"):  # noqa: F811
    """옆 행사장과 그 고정 승차장 Z2"""
    p.add("event_venues", event_venue_id="VENUE-2", name="옆 행사장")
    p.add("zones", zone_id="Z2", event_venue_id="VENUE-2", name="옆", location=location, status="OPEN")
    p.sql("insert into dispatch_pickup_policy select (jsonb_populate_record(d, '{\"zone_id\": \"Z2\", \"pickup_point_id\": \"POINT-Z2\"}')).*"
          " from dispatch_pickup_policy d where zone_id = 'A'")
    p.add("bays", bay_id="Z2-1", zone_id="Z2", bay_no="1", status="OPEN")
    add_place(p, "Z2", "Z2", event_venue_id="VENUE-2", kind="SITE", walk_point="SRID=4326;POINT(127.0731 37.5154)")


def venue_2(p, **given):  # noqa: F811
    run(p, lambda c: ledger.apply_controls(c, "VENUE-2"))
    return asyncio.run(cycle.run(connect_to(p), "VENUE-2", [ORIGIN], given.get("ask") or forecast((1, 0)), estimate(), walk=walk))[:2]


def spot_point(p):  # noqa: F811
    return p.one("select st_astext(vehicle_point) from planning_targets order by plan_id limit 1")


def slow_writes(p, seconds):  # noqa: F811
    p.sql(f"create function slow() returns trigger language plpgsql as $$ begin perform pg_sleep({seconds}); return new; end $$")
    p.sql("create trigger slow before update on zone_recommendations for each row execute function slow()")


@pytest.fixture
def slow(p):  # noqa: F811
    yield lambda seconds: slow_writes(p, seconds)
    p.sql("drop function if exists slow() cascade")


# 지도를 바꾸는 쪽과 확인하는 쪽

@pytest.mark.parametrize("change", [
    "update zones set location = location where zone_id = 'A'", "update planning_lanes set max_cars = 0", "update planning_places set waiting_people = 1",
    "update planning_curbs set bays = 1", "insert into bays (bay_id, zone_id, bay_no, status) values ('A-9', 'A', '9', 'OPEN')",
    "delete from planning_curbs", "truncate planning_curbs"])
def test_the_map_waits_while_an_answer_is_being_checked(p, change):  # noqa: F811
    add_curb(p)

    async def go(conn):
        async with controls.locked(conn), await psycopg.AsyncConnection.connect(p.dsn) as other:
            await controls.lock_map(conn)
            await other.execute("set lock_timeout = '100ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                await other.execute(change)
            await other.rollback()
            await other.execute("update zones set status = status")  # 지도가 아닌 것은 기다리지 않는다
    run(p, go)


@pytest.mark.parametrize("step", ["수락", "재동의", "계획"])
def test_every_check_of_the_map_holds_it(p, monkeypatch, step):  # noqa: F811
    asked(p)
    held = []
    lock = controls.lock_venue

    async def watch(conn, venue_id):
        await lock(conn, venue_id)
        held.append(p.one("select count(*) from pg_locks where locktype = 'advisory' and mode = 'ShareLock' and granted"
                          " and database = (select oid from pg_database where datname = current_database())"))
    plan(p, ask=forecast((1, 0)))
    monkeypatch.setattr(controls, "lock_venue", watch)
    if step == "수락":
        run(p, accept(p))
    elif step == "재동의":
        answer(p, 1, "ACCEPT")
    else:
        plan(p)
    assert held == [1]


@pytest.mark.parametrize("is_next_venue", [False, True])
def test_a_fixed_stand_put_on_a_recommended_spot_does_not_get_a_second_car(p, is_next_venue):  # noqa: F811
    """통제 반복이 돌기 전에 새 계획이 먼저 나와도 같은 자리에 두 대를 보내지 않는다."""
    p.sql("update planning_places set permission = 'UNKNOWN'")
    add_curb(p)
    apply_controls(p)
    plan(p, ask=forecast((1, 0)))
    run(p, accept(p))
    assert offers(p)[0][1].startswith("road@")
    if is_next_venue:
        next_venue(p, f"SRID=4326;{spot_point(p)}")
        venue_2(p)
    else:
        p.sql("update planning_places set permission = 'APPROVED' where place_id = 'B'")
        p.sql(f"update zones set location = 'SRID=4326;{spot_point(p)}' where zone_id = 'B'")
    plan(p, ask=forecast((1, 0)))
    at = p.sql("select place_id, count(*) from zone_recommendations join (values ('road'), ('B'), ('Z2')) v(place_id) on candidate_id like place_id || '%%'"
               " where closed_at is null and candidate_id in (%s, 'B', 'Z2') group by 1", offers(p)[0][1])
    assert closed(p)["D-V1" if offers(p)[0][0] == "D-V1" else offers(p)[0][0]] == "PLACE_CHANGED" and sum(n for _, n in at) == 1


@pytest.mark.parametrize("is_accepted", [True, False])
def test_a_recommendation_for_a_place_that_turned_around_is_not_counted_by_the_next_plan(p, is_accepted):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    driver = offers(p)[0][0]
    if is_accepted:
        respond(p, driver, "ACCEPTED")
    p.sql("update planning_places set approach_heading = 270")
    plan(p, ask=forecast((1, 0)))
    assert closed(p) == {driver: "PLACE_CHANGED"} and totals(p) == (0, 1)


def test_an_allocation_cannot_be_pointed_at_another_place_after_recommending(p):  # noqa: F811
    from test_zone_allocation_tables import allocation, recommendation
    made = allocation(p)
    recommendation(p, made)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        p.sql("update zone_allocations set zone_id = 'B' where allocation_id = %s", made)
    other = allocation(p, zone_id="B")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        p.sql("update zone_recommendations set allocation_id = %s", other)


def test_an_allocation_recommendation_ends_with_the_approval_of_its_place(p):  # noqa: F811
    from test_zone_allocation_tables import allocation, recommendation
    made = allocation(p, bucket_at=p.at("13:10:00"), arrive_by=p.at("13:10:00"))
    recommendation(p, made, created_at=p.at("13:04:00"), expires_at=p.at("13:06:00"))
    assert apply_controls(p) == 0
    p.sql("update planning_places set valid_to = %s where place_id = 'A'", p.at("13:19:59"))
    assert apply_controls(p) == 1 and set(closed(p).values()) == {"PLACE_CHANGED"}


# 일부가 느리거나 끊긴 경우

def test_controls_end_every_recommendation_even_when_each_write_is_slow(p, slow, monkeypatch):  # noqa: F811
    plan(p, ask=forecast((3, 0)))
    for zone in "AB":
        control(p, zone)
    monkeypatch.setattr(controls, "HOLD_SECONDS", 1)
    slow(.4)
    assert apply_controls(p) == 3 and set(closed(p).values()) == {"STOP_CONTROL"}


def test_dispatches_end_every_recommendation_even_when_each_write_is_slow(p, slow, monkeypatch):  # noqa: F811
    plan(p, ask=forecast((3, 0)))
    only(p)
    monkeypatch.setattr(controls, "HOLD_SECONDS", 1)
    slow(.4)
    assert finish(p) == 3


def test_a_broken_map_does_not_keep_a_controlled_place_open(p, monkeypatch):  # noqa: F811
    plan(p, ask=forecast((2, 0)))
    for zone in "AB":
        control(p, zone)

    async def broken(*args):
        raise ZeroDivisionError
    monkeypatch.setattr("planning.spatial.site_map.read_places", broken)
    with pytest.raises(ZeroDivisionError):
        apply_controls(p)
    assert set(closed(p).values()) == {"STOP_CONTROL"} and len(closed(p)) == 2


def test_the_worker_applies_controls_and_stops_while_calls_cannot_be_read(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    zone = offers(p)[0][1]
    with psycopg.connect(p.dsn) as other:
        other.execute("lock table calls in access exclusive mode")
        control(p, zone)
        work(p, lambda: closed(p))
        assert set(closed(p).values()) == {"STOP_CONTROL"}


def test_reading_every_driver_does_not_hold_the_zones(p, monkeypatch):  # noqa: F811
    load, tried = ledger.repo.load_drivers, []

    async def watch(conn, *args):
        with psycopg.connect(p.dsn) as other:
            other.execute("set lock_timeout = '100ms'")
            other.execute("select 1 from zones for update")
            tried.append(1)
        return await load(conn, *args)
    monkeypatch.setattr(ledger.repo, "load_drivers", watch)
    plan(p, ask=forecast((1, 0)))
    assert len(tried) >= 3 and offers(p)


@pytest.mark.parametrize("teams", [(1, 0), (0, 0)])
def test_losing_every_position_while_planning_saves_nothing(p, teams):  # noqa: F811
    plan(p, ask=forecast((1, 0)))

    async def later():
        p.sql("update dispatch_presence set recorded_at = recorded_at - interval '5 minutes', received_at = received_at - interval '5 minutes'")
    with pytest.raises(PlanningError, match="SUPPLY_UNKNOWN"):
        plan(p, ask=forecast(teams, before=later))
    assert p.count("planning_runs") == 1 and [o[2] for o in offers(p)] == ["OFFERED"]


def test_forecasts_that_never_end_do_not_pile_up(p, monkeypatch):  # noqa: F811
    import worker_plan
    monkeypatch.setattr(worker_plan, "CANCEL_SECONDS", .01)
    asks, rounds = [], []

    async def main():
        release = asyncio.Event()

        async def stuck(request):
            asks.append(1)
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass
        monkeypatch.setattr(worker_plan.log, "warning", lambda *args: rounds.append(args))
        stop = asyncio.Event()
        task = asyncio.create_task(worker_plan.run(
            connect_to(p), stop, "VENUE-1", [ORIGIN], forecast=stuck, estimate=estimate(), walk=walk, interval=.02, plan_interval=.02, plan_limit=.1))
        for _ in range(500):
            if len([r for r in rounds if "FORECAST_STUCK" in map(str, r)]) > 2:
                break
            await asyncio.sleep(.02)
        stop.set()
        is_left = await asyncio.wait_for(task, 10)
        release.set()
        assert is_left
    asyncio.run(main())
    assert len(asks) == worker_plan.MAX_STUCK


@pytest.mark.parametrize("change, is_urgent", [("update bays set status = 'OPEN' where zone_id = 'A'", True), ("수락", False)])
def test_a_reopened_bay_and_an_accepted_offer_wake_the_next_plan(p, change, is_urgent):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    p.sql("update bays set status = 'CLOSED' where zone_id = 'A'")
    before = run(p, lambda c: ledger.read_signal(c, "VENUE-1"))
    if is_urgent:
        p.sql(change)
    else:
        driver = offers(p)[0][0]
        p.sql("update bays set status = 'OPEN' where zone_id = (select zone_id from zone_recommendations)")
        before = run(p, lambda c: ledger.read_signal(c, "VENUE-1"))
        respond(p, driver, "ACCEPTED")
    after = run(p, lambda c: ledger.read_signal(c, "VENUE-1"))
    assert (before[0] != after[0], before[1] != after[1]) == (is_urgent, not is_urgent)


def test_a_control_starting_within_the_second_after_the_slot_is_not_early(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    respond(p, offers(p)[0][0], "ACCEPTED")
    control(p, offers(p)[0][1])
    p.sql("update zone_controls set starts_at = %s::timestamptz + interval '900 milliseconds'", p.at("13:20:00"))
    for clock, count in (("13:20:00", 0), ("13:20:01", 1)):
        p.set(clock)
        assert apply_controls(p) == count


# 확보와 제안을 세는 법

def test_a_recommended_car_cannot_move_while_the_plan_is_being_saved(p, monkeypatch):  # noqa: F811
    only(p, "V1")
    plan(p, ask=forecast((1, 0)))
    respond(p, "D-V1", "ACCEPTED")
    lock = controls.lock_venue

    async def move(conn, venue_id):
        with psycopg.connect(p.dsn) as other:
            other.execute("set lock_timeout = '100ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                other.execute(move_to("127.0790 37.5153"))
        await lock(conn, venue_id)
    monkeypatch.setattr(ledger.controls, "lock_venue", move)
    plan(p, ask=forecast((1, 0)))
    assert totals(p) == (1, 0)


def test_an_arrived_car_that_drove_away_is_not_carried_over(p):  # noqa: F811
    only(p, "V1")
    plan(p, ask=forecast((1, 0)))
    respond(p, "D-V1", "ACCEPTED")
    zone = offers(p)[0][1]
    p.set("13:20:01")
    p.sql(move_to("127.0790 37.5153"))
    p.seen("V1", "13:20:00")
    p.sql("update dispatch_presence set phase = 'WAITING', zone_id = %s, arrived_at = %s", zone, p.at("13:14:00"))
    plan(p, ask=forecast((1, 0)), eta=estimate(5000))
    assert closed(p) == {"D-V1": "WINDOW_END"} and totals(p) == (0, 0)


def test_a_car_that_lost_its_place_in_the_next_slot_keeps_its_own_record(p):  # noqa: F811
    """A에 온 두 대 가운데 한 대만 이어 가고, 남은 차는 B로 새로 부른다. 끝난 추천에는 처음 구간이 남는다."""
    only(p, "V1", "V2")
    p.sql("update planning_places set permission = 'UNKNOWN' where place_id = 'B'")
    plan(p, ask=forecast((2, 0)))
    for driver in ("D-V1", "D-V2"):
        respond(p, driver, "ACCEPTED")
    p.sql("update planning_places set permission = 'APPROVED', waiting_people = 4")  # 한 지점에 한 대
    p.set("13:20:01")
    p.sql("update dispatch_presence set seq = seq + 1, position = (select location from zones where zone_id = 'A')")
    for vehicle in ("V1", "V2"):
        p.seen(vehicle, "13:20:00")
    plan(p, ask=forecast((2, 0)))
    found = p.sql("select candidate_id, status, close_reason, to_char(slot_at at time zone 'utc', 'HH24:MI') from zone_recommendations order by created_at, status")
    assert found == [("A", "ACCEPTED", None, "13:35"), ("A", "CLOSED", "WINDOW_END", "13:15"), ("B", "OFFERED", None, "13:35")]
    assert p.sql("select candidate_id, secured_count, pending_count from planning_targets join planning_runs using (plan_id)"
                 " where is_published and target_count > 0 order by 1") == [("A", 1, 0), ("B", 0, 1)]


def test_a_slot_that_moves_on_does_not_bring_a_second_car_for_the_same_call(p):  # noqa: F811
    waiting(p, ready="13:04:00")
    plan(p, ask=forecast((0, 0)))
    driver = offers(p)[0][0]
    respond(p, driver, "ACCEPTED")
    p.set("13:06:00")
    for vehicle in ("V1", "V2", "V3"):
        p.seen(vehicle, "13:05:59")
    plan(p, ask=forecast((0, 0)))
    assert [o[:1] + o[2:3] for o in offers(p)] == [(driver, "ACCEPTED")] and totals(p) == (1, 0)
    assert p.one("select slot_at from zone_recommendations") == p.at("13:20:00")
    plan(p, ask=forecast((1, 0)))  # 예측한 다른 사람에게는 새 차가 간다
    assert [o[2] for o in offers(p)] == ["ACCEPTED", "OFFERED"]


def test_an_offer_reused_for_a_pair_takes_the_conditions_of_the_pair(p):  # noqa: F811
    only(p, "V1")
    p.sql("update planning_places set permission = 'UNKNOWN' where place_id = 'B'")
    plan(p, ask=forecast((1, 0)))
    pair(p)
    plan(p, ask=forecast((0, 0)))
    assert offers(p, "status, is_pool, seat_count") == [("OFFERED", True, 3)]
    p.sql("update drivers set is_pool_dispatch_enabled = false")
    with pytest.raises(PlanningError, match="CLOSED"):
        respond(p, "D-V1", "ACCEPTED")


def test_a_bay_taken_by_a_pair_formed_while_planning_is_not_used_for_others(p):  # noqa: F811
    p.sql("delete from planning_places where place_id = 'B'")
    p.sql("update dispatch_pickup_policy set stop_seconds = 300")

    async def later():
        proposal = pair(p)
        for bay, in p.sql("select bay_id from bays where zone_id = 'A'"):
            reserve(p, bay)
        p.sql("set session_replication_role = replica")
        p.sql("update reservations set proposal_id = %s", proposal)
        p.sql("set session_replication_role = origin")
    plan(p, ask=forecast((1, 0), before=later))
    assert not offers(p) and p.sql("select unplaced_teams from planning_runs") == [(1,)]


def test_a_bay_kept_by_a_pair_that_left_the_plan_is_not_given_to_others(p):  # noqa: F811
    p.sql("delete from planning_places where place_id = 'B'")
    proposal = pair(p, expires="13:30:00")
    for bay, in p.sql("select bay_id from bays where zone_id = 'A'"):
        reserve(p, bay)
    p.sql("set session_replication_role = replica")
    p.sql("update reservations set proposal_id = %s", proposal)
    p.sql("set session_replication_role = origin")
    plan(p, ask=forecast((2, 0)))
    assert totals(p, "target_count") == (3,)
    plan(p, ask=forecast((2, 0), before=doing(p, "update call_conditions set headcount = 1 where call_id = 'C-1042'")))
    assert not p.sql("select 1 from planning_targets join planning_runs using (plan_id) where is_published and target_count > 0")
    assert p.one("select unplaced_teams from planning_runs where is_published") == 2


def test_fewer_bays_do_not_lower_a_room_limited_by_the_waiting_space(p):  # noqa: F811
    p.sql("delete from planning_places where place_id = 'B'")
    p.sql("update planning_places set waiting_people = 12")
    p.add("bays", bay_id="A-9", zone_id="A", bay_no="9", status="OPEN")
    plan(p, ask=forecast((3, 0), before=lambda: asyncio.to_thread(reserve, p, "A-9")), bays=2)
    assert p.sql("select target_count, capacity from planning_targets order by slot_at")[0] == (3, 3)


@pytest.mark.parametrize("what", ["동승", "유지한 제안"])
def test_a_plan_is_not_saved_when_something_it_counted_ran_out_while_writing(p, monkeypatch, what):  # noqa: F811
    only(p, "V1")
    if what == "동승":
        pair(p, expires="13:04:20")
    else:
        plan(p, ask=forecast((1, 0)))
    runs, save = p.count("planning_runs"), ledger._save_offers

    async def late(*args):
        await save(*args)
        p.set("13:04:21" if what == "동승" else "13:04:33")
    monkeypatch.setattr(ledger, "_save_offers", late)
    with pytest.raises(PlanningError, match="STALE_PLAN"):
        plan(p, ask=forecast((0, 0) if what == "동승" else (1, 0)))
    assert p.count("planning_runs") == runs


@pytest.mark.parametrize("change, is_asked", [
    ("update zone_recommendations set status = 'DECLINED', responded_at = clock_timestamp(), closed_at = clock_timestamp()", False),
    ("update zone_recommendations set status = 'CLOSED', closed_at = clock_timestamp()", True)])
def test_a_refusal_written_by_an_older_version_rests_the_driver_too(p, change, is_asked):  # noqa: F811
    only(p, "V1")
    plan(p, ask=forecast((1, 0)))
    p.sql(change)
    plan(p, ask=forecast((1, 0)))
    assert (len(offers(p)) == 2) is is_asked


# 실제 호출

def test_a_call_without_a_walking_limit_is_planned(p):  # noqa: F811
    waiting(p)
    p.sql("update call_conditions set walk_limit = null")
    plan(p, ask=forecast((0, 0)))
    assert read_ledger(p)[0]["walk_limit_s"] is None and len(offers(p)) == 1


def test_a_call_walks_from_where_it_was_made_not_from_its_grid(p):  # noqa: F811
    waiting(p)
    (lat, lng), = p.sql("select st_y(origin::geometry), st_x(origin::geometry) from calls where call_id = 'C-1042'")
    steps = []

    async def far(here, pickup):
        is_call = (here["lat"], here["lng"]) == (lat, lng)
        steps.append(is_call)
        return {"status": "OK", "walk_seconds": 400 if is_call else 1}
    zones = asyncio.run(cycle.run(connect_to(p), "VENUE-1", [ORIGIN], forecast((1, 0)), estimate(), walk=far))[0]
    assert True in steps and zones["rows"][0]["unplaced"] == ["C-1042"] and len(offers(p)) == 1
    assert "walks" not in json.dumps(zones)


def test_a_forecast_does_not_see_where_a_call_was_made(p):  # noqa: F811
    waiting(p)
    seen, ask = [], forecast((0, 0))

    async def watch(request):
        seen.append(json.dumps(request["ledger"]))
        return await ask(request)
    plan(p, ask=watch)
    assert "C-1042" in seen[0] and "point" not in seen[0] and "proposal_id" not in seen[0]


def test_a_call_already_counted_stays_with_its_venue_when_the_next_one_moves_closer(p):  # noqa: F811
    waiting(p)
    plan(p, ask=forecast((0, 0)))
    next_venue(p)
    p.sql("update zones set location = (select origin from calls where call_id = 'C-1042') where zone_id = 'Z2'")
    p.sql("update zones set location = 'SRID=4326;POINT(127.0745 37.5154)' where event_venue_id = 'VENUE-1'")
    venue_2(p, ask=forecast((0, 0)))
    assert len(offers(p)) == 1 and [c["call"] for c in read_ledger(p)] == ["C-1042"]
    p.sql("delete from planning_places where event_venue_id = 'VENUE-1'")  # 맡던 행사장에 탈 곳이 없어지면 넘어간다
    assert read_ledger(p) == [] and [c["call_id"] for c in run(p, lambda c: calls._read_calls(c, "VENUE-2"))] == ["C-1042"]


@pytest.mark.parametrize("zone, place", [("A", "A"), ("B", "B")])
def test_a_call_is_picked_up_only_in_the_zone_it_asked_for(p, zone, place):  # noqa: F811
    waiting(p)
    p.sql("update call_conditions set zone_id = %s where call_id = 'C-1042'", zone)
    plan(p, ask=forecast((0, 0)))
    assert [o[1] for o in offers(p)] == [place]
    control(p, zone)
    apply_controls(p)
    plan(p, ask=forecast((0, 0)))
    assert len(offers(p)) == 1 and not p.count("planning_call_holds")
    assert p.one("select unplaced_teams from planning_runs where is_published") == 1


def test_a_call_that_left_no_longer_keeps_its_spot(p):  # noqa: F811
    p.sql("update planning_places set permission = 'UNKNOWN'")
    add_curb(p)
    for call, spot in (("C-1042", "road@100"), ("C-1043", "road@200")):
        promise(p, spot, call=call)
    p.sql("update calls set status = 'CANCELED' where call_id = 'C-1042'")

    async def pinned(conn):
        return (await cycle._snapshot(conn, "VENUE-1", [ORIGIN]))["pinned"]
    assert run(p, pinned) == {"road": 200}
    p.sql("update calls set status = 'CANCELED'")
    assert run(p, pinned) == {}


def test_a_promised_spot_stays_where_the_passenger_agreed(p):  # noqa: F811
    p.sql("update planning_places set permission = 'UNKNOWN'")
    add_curb(p)
    plan(p, ask=forecast((3, 0)))
    offset = int(offers(p)[0][1].split("@")[1]) if offers(p) else 150
    spot = f"road@{offset + 40}"
    promise(p, spot)
    apply_controls(p)
    zones, _ = plan(p, ask=forecast((3, 0)))
    assert [s["candidate_id"] for s in zones["rows"][0]["selected"]] == [spot] and not zones["review"]


@pytest.mark.parametrize("limit, slots", [(None, [1]), ("13:21:00", [1]), ("13:20:30", [1]), ("13:20:00", []), ("13:19:00", [])])
def test_a_reservation_that_stops_waiting_before_its_slot_is_not_counted(p, limit, slots):  # noqa: F811
    waiting(p)
    p.sql("update calls set scheduled_at = %s, wait_limit_at = %s where call_id = 'C-1042'", p.at("13:21:00"), limit and p.at(limit))
    assert [c["slot"] for c in read_ledger(p)] == slots


# 재동의

def moved_reservation(p):  # noqa: F811
    """13:15 예약에 B를 물은 뒤 예약이 13:21로 바뀐다."""
    promise(p)
    p.sql("update calls set scheduled_at = %s, wait_limit_at = null where call_id = 'C-1042'", p.at("13:15:00"))
    return lambda: p.sql("update calls set scheduled_at = %s where call_id = 'C-1042'", p.at("13:21:00"))


def moved_pair(p):  # noqa: F811
    """13:15 동승에 B를 물은 뒤 13:21 동승으로 바뀐다."""
    proposal = pair(p, expires="13:30:00")
    return lambda: p.sql("update proposals set pickup_at = %s where proposal_id = %s", p.at("13:21:00"), proposal)


@pytest.mark.parametrize("prepare", [moved_reservation, moved_pair])
def test_an_answer_to_a_question_about_another_slot_is_refused(p, prepare):  # noqa: F811
    change = prepare(p)
    control(p, "A")
    apply_controls(p)
    plan(p, ask=forecast((0, 0)))
    assert hold(p)[3] == "RECONSENT_REQUIRED"
    change()
    control(p, "B", starts="13:20:00", ends="13:25:00")
    with pytest.raises(PlanningError, match="CLOSED"):
        answer(p, 1, "ACCEPT")
    assert answer(p, 1, "DECLINE")["state"] == "PAUSED"


@pytest.mark.parametrize("change", ["update zones set location = 'SRID=4326;POINT(127.0745 37.5154)' where zone_id = 'A'",
                                    "update dispatch_pickup_policy set revision = 2 where zone_id = 'A'", "delete from planning_places where place_id = 'A'"])
def test_a_pair_is_asked_again_when_its_meeting_place_is_not_the_one_agreed(p, change):  # noqa: F811
    pair(p)
    assert not any(c["is_hold_moved"] for c in read_ledger(p))
    p.sql(change)
    assert all(c["is_hold_moved"] and c["hold"] == "A" for c in read_ledger(p))
    plan(p, ask=forecast((0, 0)))
    assert hold(p)[1] in "AB" and hold(p)[2:] == (1, "RECONSENT_REQUIRED")  # 옮긴 A도 새로 물어볼 수 있다


def test_an_answer_written_after_the_slot_is_refused(p, monkeypatch):  # noqa: F811
    asked(p)
    clock = calls.repo.clock

    async def late(conn):
        now = await clock(conn)
        if len(times) == 1:
            p.set("13:20:00")  # 마지막 확인을 마친 뒤 저장이 늦어졌다
        times.append(now)
        return now
    times = []
    monkeypatch.setattr(calls.repo, "clock", late)
    with pytest.raises(PlanningError, match="CLOSED"):
        answer(p, 1, "ACCEPT")
    assert hold(p) == ("A", "B", 1, "RECONSENT_REQUIRED")


def test_a_reservation_that_will_not_wait_until_its_time_is_not_asked(p):  # noqa: F811
    asked(p)
    p.sql("update calls set scheduled_at = %s, wait_limit_at = %s where call_id = 'C-1042'", p.at("13:19:00"), p.at("13:16:00"))
    p.set("13:16:00")
    with pytest.raises(PlanningError, match="CLOSED"):
        answer(p, 1, "ACCEPT")


def test_an_unanswered_question_becomes_a_new_one_when_its_slot_has_passed(p):  # noqa: F811
    asked(p)
    p.set("13:10:00")
    for vehicle in ("V1", "V2", "V3"):
        p.seen(vehicle, "13:09:59")
    plan(p)
    assert hold(p)[2] == 1 and p.one("select slot_at from planning_call_holds") == p.at("13:20:00")  # 구간만 밀린 것은 같은 질문이다
    p.set("13:25:00")
    for vehicle in ("V1", "V2", "V3"):
        p.seen(vehicle, "13:24:59")
    plan(p)
    assert hold(p)[2:] == (2, "RECONSENT_REQUIRED")
    with pytest.raises(PlanningError, match="STALE"):
        answer(p, 1, "ACCEPT")


def test_promises_move_with_the_plan_so_their_cars_are_counted(p):  # noqa: F811
    asked(p)
    for n in range(5):
        p.call(f"C-{n}", f"PT-{n}", p.at("13:00:00"), p.at("14:00:00"), [(f"P3-{n}", 0)], mode="SOLO")
        keep(p, f"C-{n}", "B")
    p.set("13:09:00")
    for vehicle in ("V1", "V2", "V3"):
        p.seen(vehicle, "13:08:59")
    plan(p, ask=forecast((0, 0)))
    assert p.sql("select distinct slot_at from planning_call_holds where status = 'HELD'") == [(p.at("13:20:00"),)]
    with pytest.raises(PlanningError, match="CLOSED"):
        answer(p, hold(p)[2], "ACCEPT")


def test_a_pair_that_moved_away_from_its_agreed_place_takes_two_cars(p):  # noqa: F811
    """A에서 만나기로 한 동승 두 팀이 각각 B를 받아들이면 더는 한 대가 아니다."""
    pair(p, expires="13:30:00")
    asked_of = ("C-1042", "C-1043")
    for call in asked_of:
        keep(p, call, "B")
    p.call("C-9", "PT-9", p.at("13:00:00"), p.at("14:00:00"), [("P3-9", 0)], mode="SOLO")
    keep(p, "C-9", "A")

    async def count(conn):
        return await (await conn.execute(calls.PROMISED, {"venue": "VENUE-1", "spot": "B", "slot": p.at("13:15:00"), "call": "C-9", "zone": "B", "lane": "B"})).fetchone()
    assert run(p, count) == (2, 2)
    p.sql("set session_replication_role = replica")
    p.sql("update dispatch_context set zone_id = 'B'")
    p.sql("set session_replication_role = origin")
    assert run(p, count) == (1, 1)


def test_both_of_a_pair_are_planned_again_when_one_changed():
    before = [{"call": c, "pool_id": "P", "slot": 0} for c in "ab"] + [{"call": "c", "pool_id": None, "slot": 0}]
    after = [{"call": "a", "pool_id": "P", "slot": 1}, *before[1:]]
    assert calls.find_gone(before, after) == {"a", "b"}


def test_settings_given_to_a_plan_are_the_ones_it_is_saved_with(p):  # noqa: F811
    settings = {"bays": 2}
    p.sql("delete from planning_places where place_id = 'B'")
    p.sql("update dispatch_pickup_policy set stop_seconds = 300")

    async def change():
        settings["bays"] = 0
    asyncio.run(cycle.run(connect_to(p), "VENUE-1", [ORIGIN], forecast((1, 0), before=change), estimate(), walk=walk, settings=settings))
    assert totals(p, "target_count, capacity") == (1, 1)


# 마이그레이션

def test_the_migration_refuses_to_read_an_old_snapshot(world):  # noqa: F811
    from sqlalchemy.exc import DBAPIError
    name = world.one("select current_database()")
    world.sql(f"alter database \"{name}\" set default_transaction_isolation = 'repeatable read'")
    try:
        with pytest.raises(DBAPIError, match="READ COMMITTED"):
            world.down("0020")
    finally:
        world.sql(f'alter database "{name}" reset default_transaction_isolation')
    world.down("0020")
    world.up("head")


def test_an_endless_recommendation_made_before_the_upgrade_gets_a_date(world):  # noqa: F811
    from test_zone_allocation_tables import allocation, recommendation
    world.down("0020")
    recommendation(world, allocation(world))
    world.sql("update zone_recommendations set expires_at = 'infinity'")
    world.up("head")
    assert world.one("select expires_at from zone_recommendations").year == 2199
    with pytest.raises(psycopg.errors.CheckViolation):
        world.sql("update zone_recommendations set expires_at = 'infinity'")


@pytest.mark.parametrize("wrong", ["curb_line = 'SRID=4326;LINESTRING(127.071 37.511, 127.071 37.511)'", "sidewalk_line = 'SRID=4326;LINESTRING EMPTY'",
                                   "bay_meters = 0.001", "margin_meters = -1"])
def test_a_road_without_length_cannot_be_registered(p, wrong):  # noqa: F811
    add_curb(p, curb_line=LINE)
    with pytest.raises(psycopg.errors.CheckViolation):
        p.sql(f"update planning_curbs set {wrong}")


