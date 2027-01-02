"""계획을 계산하거나 답을 확인하는 동안, 또는 그 뒤에 지점·기사·호출·약속이 달라진 경우. 저장하는 순간의 값만 믿는지 실제 DB로 확인한다."""
import asyncio
import json

import psycopg
import pytest
from planning_world import ORIGIN, add_curb, add_place, connect_to, control, estimate, forecast, offers, walk
from psycopg import IsolationLevel
from test_dispatch_store import dsn, run, w  # noqa: F401
from test_planning_ledger import (answer, apply_controls, closed, finish, hold, keep, p, plan, promise, read_ledger, respond, waiting)  # noqa: F401
from test_planning_race import accept, asked, cycle_with, held_up

from planning import cycle
from planning.contract import PlanningError
from planning.supply import calls, controls, ledger

LATEST = "from planning_targets join planning_runs using (plan_id) where is_published"


def totals(p, columns="secured_count, pending_count"):  # noqa: F811
    return p.sql(f"select {', '.join(f'sum({c})' for c in columns.split(', '))} {LATEST}")[0]


def doing(p, *queries):  # noqa: F811
    """예측을 기다리는 동안 일어난 일"""
    async def go():
        for q in queries:
            p.sql(q)
    return go


def pair(p, pickup="13:15:00", expires="13:04:30", ready="13:15:00"):  # noqa: F811
    """두 대표가 모두 동의해 기사를 찾는 동승. 만나는 곳은 A다."""
    for call in ("C-1042", "C-1043"):
        waiting(p, call, ready=ready, mode="EXTERNAL_POOL")
    p.sql("set session_replication_role = replica")
    proposal = p.add("proposals", pickup_at=p.at(pickup), expires_at=p.at(expires), status="DRIVER_PENDING", route_plan="{}", entrance="동문")
    p.add("dispatch_context", proposal_id=proposal, job_id="J", candidate_id="c", zone_id="A", held_at=p.at("13:03:00"), secure_by=p.at("13:10:00"),
          quote_id="q", quote_until=p.at("13:10:00"), snapshot=json.dumps(p.sql(
              "select json_build_object('location', location::text, 'policy_revision', revision) from zones join dispatch_pickup_policy using (zone_id)"
              " where zone_id = 'A'")[0][0]))
    p.sql("update calls set status = 'PROVISIONAL', active_proposal_id = %s where call_id in ('C-1042', 'C-1043')", proposal)
    p.sql("set session_replication_role = origin")
    return proposal


def reserve(p, bay, start="13:15:00", end="13:20:00"):  # noqa: F811
    p.sql("set session_replication_role = replica")
    p.add("reservations", bay_id=bay, proposal_id=f"other-{bay}-{start}", start_at=p.at(start), end_at=p.at(end), seat_count=1, status="RESERVED",
          expires_at=p.at("14:00:00"))
    p.sql("set session_replication_role = origin")


def move_to(point, where="true"):
    return f"update dispatch_presence set seq = seq + 1, position = 'SRID=4326;POINT({point})' where {where}"


# 지점이 달라진 경우

def test_a_control_is_seen_even_when_the_connection_reads_one_snapshot(p):  # noqa: F811
    plan(p)
    step = accept(p)

    async def repeatable(conn):
        await conn.set_isolation_level(IsolationLevel.REPEATABLE_READ)
        return await step(conn)
    assert str(held_up(p, "update zones set status = 'CLOSED' where event_venue_id = 'VENUE-1'", repeatable)) == "CLOSED"


@pytest.mark.parametrize("change", ["update bays set status = 'CLOSED'", "update planning_places set permission = 'UNKNOWN'",
                                    "update dispatch_pickup_policy set revision = 2"])
def test_a_place_cannot_change_between_the_check_and_the_answer(p, monkeypatch, change):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    check, refused = ledger._find_end, []

    async def change_after_the_check(*args):
        found = await check(*args)
        with psycopg.connect(p.dsn) as other:
            other.execute("set lock_timeout = '100ms'")
            try:
                other.execute(change)
            except psycopg.errors.LockNotAvailable:
                refused.append(1)
        return found
    monkeypatch.setattr(ledger, "_find_end", change_after_the_check)
    assert run(p, accept(p)) == "ACCEPTED" and refused


@pytest.mark.parametrize("change", [
    "update planning_places set zone_id = 'C' where place_id = 'A'", "update planning_places set approach_heading = 270 where place_id = 'A'",
    "update zones set location = 'SRID=4326;POINT(127.0745 37.5154)' where zone_id = 'A'"], ids=["구역", "방향", "좌표"])
@pytest.mark.parametrize("is_worker_first", [True, False])
def test_a_place_that_became_another_place_ends_the_recommendation(p, change, is_worker_first):  # noqa: F811
    p.sql("delete from planning_places where place_id = 'B'")
    p.zone("C", "POINT-C", "C-1")
    plan(p, ask=forecast((1, 0)))
    p.sql(change)
    if is_worker_first:
        assert apply_controls(p) == 1
    else:
        with pytest.raises(PlanningError, match="CLOSED"):
            run(p, accept(p))
    assert set(closed(p).values()) == {"PLACE_CHANGED"}


@pytest.mark.parametrize("change", [
    "update planning_curbs set blocked_meters = '[[0, 400]]'", "update planning_curbs set margin_meters = 170",
    "update planning_curbs set curb_line = 'SRID=4326;LINESTRING(127.071 37.511, 127.07108 37.511)'",
    "update zones set location = (select vehicle_point from planning_targets limit 1) where zone_id = 'B'"], ids=["금지 구간", "여유", "길이", "고정 승차장"])
def test_a_spot_on_a_curb_is_checked_like_a_new_one(p, change):  # noqa: F811
    p.sql("delete from planning_places where place_id = 'A'")
    p.sql("update planning_places set permission = 'BLOCKED' where place_id = 'B'")
    add_curb(p)
    apply_controls(p)
    plan(p, ask=forecast((1, 0)))
    assert offers(p)[0][1].startswith("road@")
    p.sql(change)
    with pytest.raises(PlanningError, match="CLOSED"):
        run(p, accept(p))
    assert set(closed(p).values()) == {"PLACE_CHANGED"}


def test_a_spot_on_a_bent_road_is_measured_in_the_same_metres_as_the_bays_around_it(p):  # noqa: F811
    from planning.spatial import site_map
    add_curb(p, curb_line="SRID=4326;LINESTRING(127.071 37.511, 127.075 37.511, 127.075 37.514)")
    found = run(p, lambda c: site_map.read_places(c, "VENUE-1"))["curbs"][0]
    for n in (0, 150, 300, 400, 600):
        lng, lat = found["points"][n // 5][0]
        at = p.one("select st_linelocatepoint(l, st_transform(st_setsrid(st_makepoint(%s, %s), 4326), 5179)) * st_length(l)"
                   " from (select st_transform(curb_line::geometry, 5179) as l from planning_curbs) c", lng, lat)
        assert abs(at - n) < .05


def test_an_allocation_recommendation_is_checked_too(p):  # noqa: F811
    from test_zone_allocation_tables import allocation, recommendation

    def one(**changed):
        made = allocation(p, bucket_at=p.at("13:10:00"), arrive_by=p.at("13:10:00"), **changed)
        return recommendation(p, made, created_at=p.at("13:04:00"), expires_at=p.at("13:06:00"))
    one()
    p.sql("update bays set status = 'CLOSED' where zone_id = 'A'")
    assert apply_controls(p) == 1 and set(closed(p).values()) == {"PLACE_CHANGED"}
    p.sql("update bays set status = 'OPEN'")
    offer = one(computed_at=p.at("13:04:00"), forecast_computed_at=p.at("13:03:00"))
    control(p, "A", "13:16:00", "13:19:00")  # 배분의 구간은 10분이다
    with pytest.raises(PlanningError, match="CLOSED"):
        respond(p, "D-V1", "ACCEPTED", offer)


@pytest.mark.parametrize("zone, ends", [("A", "'infinity'"), ("B", "'infinity'"), ("B", "'20000-01-01'")])
def test_an_endless_control_does_not_stop_the_others(p, zone, ends):  # noqa: F811
    plan(p)
    control(p, "A")
    control(p, zone, starts="13:01:00")
    p.sql(f"update zone_controls set ends_at = {ends} where zone_id = %s and starts_at = %s", zone, p.at("13:01:00"))
    apply_controls(p)
    assert "A" not in {o[1] for o in offers(p) if o[2] == "OFFERED"}


def test_a_locked_recommendation_does_not_keep_the_others_open(p):  # noqa: F811
    plan(p)
    for zone in "AB":
        control(p, zone)

    async def main():
        async with await psycopg.AsyncConnection.connect(p.dsn) as other, await psycopg.AsyncConnection.connect(p.dsn) as conn:
            await other.execute("select 1 from zone_recommendations where driver_id = (select min(driver_id) from zone_recommendations) for update")
            return await ledger.apply_controls(conn, "VENUE-1")
    assert asyncio.run(main()) == 1 and apply_controls(p) == 1


@pytest.mark.parametrize("change, is_urgent", [
    ("update planning_curbs set blocked_meters = '[[0, 50]]'", True), ("update planning_curbs set blocked_meters = '[]'", False),
    ("update calls set status = 'CANCELED' where call_id = 'C-1042'", False),
    ("update calls set scheduled_at = '2026-12-24T13:21:00Z' where call_id = 'C-1042'", False),
    ("update call_conditions set ready_at = ready_at + interval '6 minutes' where call_id = 'C-1042' /* calls */", False),
    ("update call_conditions set walk_limit = 3 where call_id = 'C-1042' /* calls */", False)])
def test_what_wakes_the_next_plan(p, change, is_urgent):  # noqa: F811
    add_curb(p)
    waiting(p)
    before = run(p, lambda c: ledger.read_signal(c, "VENUE-1"))
    p.sql(change)
    after = run(p, lambda c: ledger.read_signal(c, "VENUE-1"))
    assert (before[0] != after[0]) is is_urgent and (before[1] != after[1]) is ("calls" in change)


# 기사가 달라진 경우

@pytest.mark.parametrize("is_accepted, change, counted", [
    (False, move_to("127.0790 37.5153"), (0, 1)), (True, move_to("127.0790 37.5153"), (1, 0)), (True, "update drivers set status = 'SUSPENDED'", (0, 0))])
def test_a_recommended_car_is_still_counted_after_moving_while_planning(p, is_accepted, change, counted):  # noqa: F811
    p.sql("delete from dispatch_presence where shift_id <> 'S-V1'")
    plan(p, ask=forecast((1, 0)))
    if is_accepted:
        respond(p, "D-V1", "ACCEPTED")
    plan(p, ask=forecast((1, 0), before=doing(p, change)))
    assert totals(p) == counted and [o[2] for o in offers(p)] == ["ACCEPTED" if is_accepted else "OFFERED"]


@pytest.mark.parametrize("leaves", [True, False])
def test_only_a_car_still_at_the_place_moves_to_the_next_slot(p, leaves):  # noqa: F811
    p.sql("delete from dispatch_presence where shift_id <> 'S-V1'")
    plan(p, ask=forecast((1, 0)))
    respond(p, "D-V1", "ACCEPTED")
    p.set("13:19:59")
    p.seen("V1", "13:19:59")

    async def late():
        p.set("13:20:15")
        p.seen("V1", "13:20:14")
        if leaves:
            p.sql(move_to("127.0790 37.5153"))
    plan(p, ask=forecast((1, 0), before=late))
    assert totals(p) == ((0, 0) if leaves else (1, 0))
    assert offers(p, "status, close_reason") == [("CLOSED", "WINDOW_END") if leaves else ("ACCEPTED", None)]


@pytest.mark.parametrize("is_accepted", [True, False])
def test_a_car_seen_again_while_planning_keeps_its_recommendation(p, is_accepted):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    driver = offers(p)[0][0]
    vehicle, others = driver.replace("D-", ""), {"V1", "V2", "V3"} - {driver.replace("D-", "")}
    if is_accepted:
        respond(p, driver, "ACCEPTED")
    p.seen(vehicle, "13:03:36")
    p.set("13:04:08")
    for other in others:
        p.seen(other, "13:04:07")

    async def appear():
        p.seen(vehicle, "13:04:08")
    plan(p, ask=forecast((1, 0), before=appear))
    assert [o[:3:2] for o in offers(p)] == [(driver, "ACCEPTED" if is_accepted else "OFFERED")]
    assert totals(p) == ((1, 0) if is_accepted else (0, 1))


def test_a_car_seen_again_at_the_place_when_its_slot_ends_covers_the_next_one(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    driver = offers(p)[0][0]
    respond(p, driver, "ACCEPTED")
    p.sql(f"update dispatch_presence set position = (select location from zones where zone_id = 'A') where shift_id = '{driver.replace('D-', 'S-')}'")
    p.seen(driver.replace("D-", ""), "13:19:20")
    p.set("13:20:02")
    for vehicle in {"V1", "V2", "V3"} - {driver.replace("D-", "")}:
        p.seen(vehicle, "13:20:01")

    async def appear():
        p.seen(driver.replace("D-", ""), "13:20:02")
    plan(p, ask=forecast((1, 0), before=appear))
    assert [o[:3:2] for o in offers(p)] == [(driver, "ACCEPTED")] and totals(p) == (1, 0)


def test_a_car_between_two_places_is_at_both(p):  # noqa: F811
    p.sql("update zones set location = 'SRID=4326;POINT(127.0731 37.5154)' where zone_id = 'A'")
    p.sql("update zones set location = 'SRID=4326;POINT(127.0734 37.5154)' where zone_id = 'B'")
    p.sql("delete from dispatch_presence where shift_id <> 'S-V1'")
    p.sql("update planning_places set permission = 'UNKNOWN' where place_id = 'A'")
    plan(p, ask=forecast((1, 0)))
    respond(p, "D-V1", "ACCEPTED")
    p.sql("update planning_places set permission = 'APPROVED'")
    p.set("13:20:01")
    p.sql(move_to("127.0731 37.5154"))
    p.seen("V1", "13:20:00")
    plan(p, ask=forecast((8, 0)))
    assert offers(p) == [("D-V1", "B", "ACCEPTED", None)]


def test_a_car_whose_seats_were_cut_while_planning_is_not_sent_to_a_large_party(p):  # noqa: F811
    cut = doing(p, "update vehicles set capacity = 2")
    plan(p, ask=forecast((1, 0), size=3, before=cut))
    assert not offers(p) and totals(p, "target_count, pending_count") == (1, 0)


def test_two_venues_wanting_the_same_car_both_get_one(p):  # noqa: F811
    p.add("event_venues", event_venue_id="VENUE-2", name="옆")
    p.add("zones", zone_id="Z2", event_venue_id="VENUE-2", name="옆", location="SRID=4326;POINT(127.0731 37.5154)", status="OPEN")
    p.add("bays", bay_id="Z2-1", zone_id="Z2", bay_no="1", status="OPEN")
    p.add("dispatch_pickup_policy", zone_id="Z2", pickup_point_id="Z2", stop_seconds=60, cutoff_lead_seconds=0, revision=1)
    add_place(p, "Z2", "Z2", event_venue_id="VENUE-2", kind="SITE", walk_point="SRID=4326;POINT(127.0731 37.5154)")
    run(p, lambda c: ledger.apply_controls(c, "VENUE-2"))

    waiting_now = "select count(distinct pid) from pg_locks join pg_stat_activity using (pid) where not granted and datname = current_database()"

    async def main():
        all_read = asyncio.Barrier(2)
        async with await psycopg.AsyncConnection.connect(p.dsn) as other:
            await other.execute("select 1 from drivers for update")
            both = [asyncio.create_task(cycle.run(connect_to(p), v, [ORIGIN], forecast((1, 0), before=all_read.wait), estimate(), walk=walk))
                    for v in ("VENUE-1", "VENUE-2")]
            async with asyncio.timeout(20):
                while True:
                    await other.execute("select pg_stat_clear_snapshot()")
                    if (await (await other.execute(waiting_now)).fetchone())[0] >= 2:
                        break
                    assert not any(t.done() for t in both)  # 둘 다 기다리고 있어야 겹친 것이다
                    await asyncio.sleep(.02)
            await other.commit()
            await asyncio.gather(*both)
    asyncio.run(main())
    assert len({o[0] for o in offers(p)}) == 2 and p.one(f"select count(*) {LATEST} and pending_count = 1") == 2


def test_cars_that_cannot_be_seen_are_not_zero_cars(p):  # noqa: F811
    plan(p)
    p.sql("update dispatch_presence set recorded_at = recorded_at - interval '5 minutes', received_at = received_at - interval '5 minutes'")
    with pytest.raises(PlanningError, match="SUPPLY_UNKNOWN"):
        plan(p)
    assert {o[2] for o in offers(p)} == {"OFFERED"}


def test_a_car_in_another_city_does_not_stand_in_for_lost_cars_nearby(p):  # noqa: F811
    p.sql("update dispatch_presence set position = 'SRID=4326;POINT(129.06 35.18)' where shift_id = 'S-V3'")
    lose = "update dispatch_presence set recorded_at = recorded_at - interval '5 minutes', received_at = received_at - interval '5 minutes' where shift_id {} 'S-V3'"
    p.sql(lose.format("<>"))
    with pytest.raises(PlanningError, match="SUPPLY_UNKNOWN"):
        plan(p)


@pytest.mark.parametrize("is_logged_out", [False, True], ids=["위치 끊김", "로그아웃"])
def test_a_car_lost_in_another_city_does_not_stop_the_plan(p, is_logged_out):  # noqa: F811
    p.sql("update shifts set offline_at = %s, duty_status = 'OFFLINE' where shift_id <> 'S-V3'", p.at("13:04:00"))
    p.sql("update dispatch_presence set position = 'SRID=4326;POINT(129.06 35.18)' where shift_id = 'S-V3'")
    if is_logged_out:
        p.add("sessions", driver_id="D-V3", refresh_token_hash="h", expires_at=p.at("23:00:00"), revoked_at=p.at("13:04:01"))
    else:
        p.sql("update dispatch_presence set recorded_at = recorded_at - interval '5 minutes' where shift_id = 'S-V3'")
    plan(p)
    assert p.one("select idle_taxi_count from planning_runs") == 0 and not offers(p)


def test_an_accepted_car_on_its_way_is_not_replaced_for_one_missing_arrival_time(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    driver = offers(p)[0][0]
    respond(p, driver, "ACCEPTED")

    async def eta(pickup, cars, depart_at, *, deadline=None):
        return [{"driver_id": c["driver_id"], "vehicle_id": c["vehicle_id"], "status": "TIMEOUT" if c["driver_id"] == driver else "OK",
                 "duration_seconds": 300, "distance_meters": 1000} for c in cars]

    async def move():
        p.sql("update dispatch_presence set position = st_translate(position::geometry, 0.003, 0)::geography where shift_id = %s", driver.replace("D-", "S-"))
    plan(p, ask=forecast((1, 0)), eta=eta)
    plan(p, ask=forecast((1, 0), before=move))
    assert [o[:3:2] for o in offers(p)] == [(driver, "ACCEPTED")]


def ask_to_dispatch(p, driver):  # noqa: F811
    """다른 손님의 실제 배차 요청을 보내고 답을 기다린다."""
    p.sql("set session_replication_role = replica")
    p.add("driver_requests", proposal_id="other", attempt_no=1, shift_id=driver.replace("D-", "S-"), driver_id=driver, vehicle_id=driver.replace("D-", ""),
          requested_at=p.at("13:04:01"), expires_at=p.at("13:04:20"))
    p.sql("set session_replication_role = origin")


DECLINE = "update driver_requests set decision = 'DECLINED', replied_at = '2026-12-24T13:04:02Z', closed_at = '2026-12-24T13:04:02Z', close_reason = 'DECLINED'"


@pytest.mark.parametrize("declines", [False, True], ids=["답하는 중", "계산하는 동안 거절함"])
def test_nobody_is_called_in_place_of_an_accepted_driver_answering_a_dispatch_request(p, declines):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    driver = offers(p)[0][0]
    respond(p, driver, "ACCEPTED")
    ask_to_dispatch(p, driver)
    plan(p, ask=forecast((1, 0), before=doing(p, DECLINE) if declines else None))
    assert [o[:3:2] for o in offers(p)] == [(driver, "ACCEPTED")] and totals(p) == (int(declines), 0)


def test_an_accepted_driver_answering_out_of_sight_is_replaced(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    driver = offers(p)[0][0]
    respond(p, driver, "ACCEPTED")
    ask_to_dispatch(p, driver)
    p.sql("update dispatch_presence set recorded_at = recorded_at - interval '5 minutes' where shift_id = %s", driver.replace("D-", "S-"))
    plan(p, ask=forecast((1, 0)))
    assert sorted(o[2] for o in offers(p)) == ["ACCEPTED", "OFFERED"]


def see_all(p, at):  # noqa: F811
    for vehicle in ("V1", "V2", "V3"):
        p.seen(vehicle, at)


def timeout_for(driver):
    async def eta(pickup, cars, depart_at, *, deadline=None):
        return [{"driver_id": c["driver_id"], "vehicle_id": c["vehicle_id"], "status": "TIMEOUT" if c["driver_id"] == driver else "OK",
                 "duration_seconds": 300, "distance_meters": 1000} for c in cars]
    return eta


def test_an_accepted_car_far_away_keeps_its_place_while_it_can_come_before_the_slot_ends(p):  # noqa: F811
    plan(p, ask=forecast((0, 1)))
    (driver, *_), = offers(p)
    respond(p, driver, "ACCEPTED")
    p.sql(move_to("127.0731 37.272", f"shift_id = '{driver.replace('D-', 'S-')}'"))  # 약 27km. 13:20 시작에는 늦고 13:25 전에는 닿는다

    async def eta(pickup, cars, depart_at, *, deadline=None):
        return [{"driver_id": c["driver_id"], "vehicle_id": c["vehicle_id"], "status": "OK", "duration_seconds": 1100 if c["driver_id"] == driver else 300,
                 "distance_meters": 1000} for c in cars]
    plan(p, ask=forecast((0, 1)), eta=eta)
    assert [o[:3:2] for o in offers(p)] == [(driver, "ACCEPTED")]


def test_a_closed_place_named_like_the_zone_of_an_open_one_does_not_stop_the_plan(p):  # noqa: F811
    p.sql("delete from planning_places")
    site = {"kind": "SITE", "walk_point": "SRID=4326;POINT(127.0731 37.5154)"}
    add_place(p, "east", "A", area_id="east", **site)
    add_place(p, "A", "B", area_id="west", **site)
    p.sql("update zones set status = 'CLOSED' where zone_id = 'B'")
    apply_controls(p)
    plan(p, ask=forecast((1, 0)))
    assert [o[1:3] for o in offers(p)] == [("east", "OFFERED")]


def test_an_accepted_car_that_never_comes_is_let_go_when_the_slot_it_took_ends(p):  # noqa: F811
    waiting(p)
    plan(p, ask=forecast((0, 0)))
    (driver, *_), = offers(p)
    respond(p, driver, "ACCEPTED")
    p.sql(move_to("127.0790 37.5153", f"shift_id = '{driver.replace('D-', 'S-')}'"))
    for minute in ("05", "10", "15"):
        p.set(f"13:{minute}:02")
        see_all(p, f"13:{minute}:01")
        plan(p, ask=forecast((0, 0)), eta=timeout_for(driver))
        assert [o[2] for o in offers(p)] == ["ACCEPTED"] and totals(p) == (1, 0)
    p.set("13:20:02")
    see_all(p, "13:20:01")
    plan(p, ask=forecast((0, 0)), eta=timeout_for(driver))
    assert sorted(o[2:] for o in offers(p)) == [("CLOSED", "WINDOW_END"), ("OFFERED", None)]


@pytest.mark.parametrize("requested, count", [("13:04:30", 1), ("13:05:03", 2)], ids=["앞 계획이 센 호출", "새로 들어온 호출"])
def test_a_new_call_does_not_take_the_car_coming_for_an_earlier_one(p, requested, count):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    respond(p, offers(p)[0][0], "ACCEPTED")
    waiting(p, ready="13:06:00")
    p.sql("update calls set requested_at = %s where call_id = 'C-1042'", p.at(requested))
    p.set("13:05:05")
    see_all(p, "13:05:04")
    plan(p, ask=forecast((0, 0)))
    assert len(offers(p)) == count


def test_an_accepted_car_that_stops_waiting_without_leaving_keeps_its_place(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    (driver, *_), = offers(p)
    respond(p, driver, "ACCEPTED")
    there = f"where shift_id = '{driver.replace('D-', 'S-')}'"
    p.sql(f"update dispatch_presence set phase = 'WAITING', zone_id = 'A', arrived_at = recorded_at {there}")
    plan(p, ask=forecast((1, 0), before=doing(p, f"update dispatch_presence set phase = 'NEARBY', zone_id = null, arrived_at = null {there}")))
    assert [o[:3:2] for o in offers(p)] == [(driver, "ACCEPTED")] and totals(p) == (1, 0)


def test_one_call_crossing_the_slot_edge_is_not_offered_to_two_cars(p):  # noqa: F811
    waiting(p, ready="13:15:00")
    p.set("13:04:50")
    see_all(p, "13:04:49")
    plan(p, ask=forecast((0, 0)))
    (driver, *_), = offers(p)
    p.set("13:05:05")
    see_all(p, "13:05:04")
    plan(p, ask=forecast((0, 0)), eta=timeout_for(driver))
    assert [o[:3:2] for o in offers(p)] == [(driver, "OFFERED")] and totals(p) == (0, 1)


def test_an_unknown_route_does_not_withdraw_an_offer_but_ends_it_with_the_plan(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    driver = offers(p)[0][0]

    async def eta(pickup, cars, depart_at, *, deadline=None):
        return [{"driver_id": c["driver_id"], "vehicle_id": c["vehicle_id"], "status": "TIMEOUT" if c["driver_id"] == driver else "OK",
                 "duration_seconds": 300, "distance_meters": 1000} for c in cars]
    plan(p, ask=forecast((1, 0), valid_until=p.at("13:04:07")), eta=eta)
    assert [(o[0], o[2]) for o in offers(p)] == [(driver, "OFFERED")] and p.one("select expires_at from zone_recommendations") == p.at("13:04:07")


def test_a_kept_offer_does_not_outlive_the_new_plan(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    plan(p, ask=forecast((1, 0), valid_until=p.at("13:04:07")))
    p.set("13:04:08")
    with pytest.raises(PlanningError, match="EXPIRED"):
        run(p, accept(p))


def test_an_offer_that_would_have_to_leave_now_is_withdrawn(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    plan(p, ask=forecast((1, 0)), eta=estimate(658))  # 13:15에 닿으려면 지금 13:04:02에 떠나야 한다
    assert offers(p, "status, close_reason") == [("CLOSED", "RECHECK")] and totals(p) == (0, 0)


def test_a_driver_who_turned_pooling_off_cannot_accept_a_pair(p):  # noqa: F811
    pair(p)
    plan(p, ask=forecast((0, 0)))
    assert offers(p, "is_pool, seat_count") == [(True, 3)]
    p.sql("update drivers set is_pool_dispatch_enabled = false")
    with pytest.raises(PlanningError, match="CLOSED"):
        run(p, accept(p))


@pytest.mark.parametrize("has_deluxe", [True, False])
def test_a_deluxe_call_is_served_only_by_a_deluxe_car(p, has_deluxe):  # noqa: F811
    waiting(p)
    p.sql("update call_conditions set taxi_type = 'DELUXE' where call_id = 'C-1042'")
    if has_deluxe:
        for table in ("vehicles", "registrations"):
            p.sql(f"update {table} set taxi_type = 'DELUXE' where vehicle_id = 'V3'")
    plan(p, ask=forecast((0, 0)))
    assert [o[0] for o in offers(p)] == (["D-V3"] if has_deluxe else []) and totals(p, "target_count, pending_count") == (1, int(has_deluxe))
    if has_deluxe:
        assert run(p, accept(p)) == "ACCEPTED"


# 시각이 지난 경우

def test_a_plan_whose_time_ran_out_while_writing_is_not_saved(p, monkeypatch):  # noqa: F811
    save = ledger._save_targets

    async def slow(*args):
        await save(*args)
        p.set("13:07:00")
    monkeypatch.setattr(ledger, "_save_targets", slow)
    with pytest.raises(PlanningError, match="STALE_PLAN"):
        plan(p)
    assert not p.count("planning_runs") and not offers(p)


def test_an_answer_whose_time_ran_out_while_writing_is_late(p, monkeypatch):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    change = ledger.repo.change

    async def slow(conn, query, *values):
        if query == ledger.ACCEPT:
            p.set("13:04:33")
        return await change(conn, query, *values)
    monkeypatch.setattr(ledger.repo, "change", slow)
    with pytest.raises(PlanningError, match="EXPIRED"):
        run(p, accept(p))
    assert offers(p)[0][2:] == ("EXPIRED", "EXPIRED")


def test_consent_is_refused_when_the_slot_ends_during_the_check(p, monkeypatch):  # noqa: F811
    asked(p)
    check = calls._has_room

    async def slow(*args):
        found = await check(*args)
        p.set("13:20:00")
        return found
    monkeypatch.setattr(calls, "_has_room", slow)
    with pytest.raises(PlanningError, match="CLOSED"):
        answer(p, 1, "ACCEPT")


@pytest.mark.parametrize("limit, is_late", [("13:18:03", False), ("13:18:00", True)])
def test_consent_is_refused_after_the_call_stopped_waiting(p, limit, is_late):  # noqa: F811
    asked(p)
    p.sql("update calls set wait_limit_at = %s where call_id = 'C-1042'", p.at(limit))
    p.set("13:18:00")
    if is_late:
        with pytest.raises(PlanningError, match="CLOSED"):
            answer(p, 1, "ACCEPT")
    else:
        assert answer(p, 1, "ACCEPT")["hold"] == "B"


# 호출과 약속이 달라진 경우

@pytest.mark.parametrize("decision", ["ACCEPT", "DECLINE"])
def test_an_answer_given_while_planning_takes_the_call_out_of_the_plan(p, decision):  # noqa: F811
    asked(p)
    p.sql("update zone_recommendations set status = 'CLOSED', closed_at = %s", p.at("13:04:02"))
    p.sql("update zone_controls set status = 'ENDED'")
    apply_controls(p)

    async def reply():
        async with await psycopg.AsyncConnection.connect(p.dsn) as conn:
            await calls.answer(conn, "C-1042", 1, decision)
    plan(p, ask=forecast((0, 0), before=reply))
    assert not p.sql(f"select 1 {LATEST}") and {o[2] for o in offers(p)} == {"CLOSED"}
    assert hold(p)[3] == ("HELD" if decision == "ACCEPT" else "PAUSED")


def test_a_call_that_came_to_belong_to_the_next_venue_while_planning_is_left_out(p):  # noqa: F811
    waiting(p)
    p.add("event_venues", event_venue_id="VENUE-2", name="옆 행사장")
    p.add("zones", zone_id="Z2", event_venue_id="VENUE-2", name="옆", location="SRID=4326;POINT(127.0800 37.5154)", status="OPEN")
    add_place(p, "Z2", "Z2", event_venue_id="VENUE-2", kind="SITE", walk_point="SRID=4326;POINT(127.0800 37.5154)")
    nearer = "update zones set location = (select origin from calls where call_id = 'C-1042') where zone_id = 'Z2'"
    p.sql("update calls set origin = 'SRID=4326;POINT(127.0745 37.5154)' where call_id = 'C-1042'")
    plan(p, ask=forecast((0, 0), before=doing(p, nearer)))
    assert not offers(p) and not p.sql(f"select 1 {LATEST}")


def test_a_call_stays_with_the_venue_it_answered(p):  # noqa: F811
    asked(p)
    answer(p, 1, "DECLINE")
    p.add("event_venues", event_venue_id="VENUE-2", name="옆 행사장")
    p.sql("update zones set event_venue_id = event_venue_id")
    p.add("zones", zone_id="Z2", event_venue_id="VENUE-2", name="옆", location="SRID=4326;POINT(127.0731 37.5154)", status="OPEN")
    add_place(p, "Z2", "Z2", event_venue_id="VENUE-2", kind="SITE", walk_point="SRID=4326;POINT(127.0731 37.5154)")
    p.sql("update zones set location = (select origin from calls where call_id = 'C-1042') where zone_id = 'Z2'")
    p.sql("update zones set location = 'SRID=4326;POINT(127.0745 37.5154)' where event_venue_id = 'VENUE-1'")
    found = run(p, lambda c: calls._read_calls(c, "VENUE-2"))
    assert found == [] and read_ledger(p)[0]["hold_state"] == "PAUSED"


@pytest.mark.parametrize("is_taken", [True, False])
def test_a_bay_taken_while_planning_lowers_the_room(p, is_taken):  # noqa: F811
    p.sql("delete from planning_places where place_id = 'B'")
    plan(p, ask=forecast((1, 0), before=(lambda: asyncio.to_thread(reserve, p, "A-2")) if is_taken else None))
    assert len(offers(p)) == (0 if is_taken else 1)
    assert p.sql("select unplaced_teams from planning_runs") == [(int(is_taken),)]


def test_a_pair_that_expires_during_the_wait_is_not_saved_as_one_car(p):  # noqa: F811
    p.sql("update planning_lanes set max_cars = 1")
    pair(p, expires="13:04:03")
    held_up_plan(p, "13:04:04")
    assert p.sql("select confirmed_pairs, target_count, capacity from planning_targets") == [] and not offers(p)
    assert {c["pool_id"] for c in read_ledger(p)} == {None}


@pytest.mark.parametrize("now, is_open", [("13:04:29", True), ("13:04:31", False)])
def test_an_expired_pair_takes_two_places_before_it_is_cleaned_up(p, now, is_open):  # noqa: F811
    """동승 한 쌍이 A에 있고, B가 막힌 승객이 A로 옮기려 한다. A의 진입로는 두 대까지다."""
    p.sql("update planning_lanes set max_cars = 2 where lane = 'A'")
    pair(p)
    keep(p, "C-1042", "A")
    keep(p, "C-1043", "A")
    p.call("C-1044", "PT-1044", p.at("13:00:00"), p.at("14:00:00"), [("P3-1044", 0)], mode="SOLO")
    promise(p, "B", call="C-1044")
    control(p, "B")
    apply_controls(p)
    plan(p, ask=forecast((0, 0)))
    assert p.sql("select alternative_id from planning_call_holds where call_id = 'C-1044'") == [("A",)]
    p.set(now)
    if is_open:
        answer(p, 1, "ACCEPT", "C-1044")
    else:
        with pytest.raises(PlanningError, match="CLOSED"):
            answer(p, 1, "ACCEPT", "C-1044")


def held_up_plan(p, clock):  # noqa: F811
    async def move_clock(_):
        p.set(clock)
    assert isinstance(held_up(p, "select 1 from drivers for update", cycle_with(p, ask=forecast((0, 0))), move_clock), tuple)


def test_a_canceled_call_without_room_leaves_the_counts(p):  # noqa: F811
    waiting(p)
    p.sql("update planning_lanes set max_cars = 0")
    zones, _ = plan(p, ask=forecast((0, 0), before=doing(p, "update calls set status = 'CANCELED'")))
    assert [r["unplaced"] for r in zones["rows"]] == [[], []] and p.one("select unplaced_teams from planning_runs") == 0


@pytest.mark.parametrize("pickup, slots", [("13:14:59", []), ("13:15:00", [0, 0]), ("13:21:00", [1, 1])])
def test_an_agreed_pair_rides_at_the_agreed_time(p, pickup, slots):  # noqa: F811
    pair(p, pickup, ready="13:04:00")
    assert [c["slot"] for c in read_ledger(p)] == slots


@pytest.mark.parametrize("at, slots", [("13:12:00", []), ("13:20:00", [1])])
def test_a_reservation_is_not_moved_to_a_later_slot(p, at, slots):  # noqa: F811
    waiting(p)
    p.sql("update calls set scheduled_at = %s, wait_limit_at = null where call_id = 'C-1042'", p.at(at))
    assert [c["slot"] for c in read_ledger(p)] == slots


@pytest.mark.parametrize("limit, last", [("13:15:00", None), ("13:15:01", 0), ("13:20:00", 0), ("13:20:01", 1), ("13:50:00", 1)])
def test_a_call_waits_only_until_its_limit(p, limit, last):  # noqa: F811
    waiting(p)
    p.sql("update calls set wait_limit_at = %s where call_id = 'C-1042'", p.at(limit))
    assert [c["last_slot"] for c in read_ledger(p)] == ([] if last is None else [last])


def test_a_call_is_not_asked_to_walk_longer_than_it_agreed(p):  # noqa: F811
    waiting(p)
    p.sql("update call_conditions set walk_limit = 1 where call_id = 'C-1042'")

    async def far(here, pickup):
        return {"status": "OK", "walk_seconds": 300}
    asyncio.run(cycle.run(connect_to(p), "VENUE-1", [ORIGIN], forecast((0, 0)), estimate(), walk=far))
    assert not offers(p) and p.one("select unplaced_teams from planning_runs") == 1


@pytest.mark.parametrize("change", ["update zones set location = 'SRID=4326;POINT(127.0745 37.5154)' where zone_id = 'B'",
                                    "update planning_places set approach_heading = 270 where place_id = 'B'",
                                    "update planning_places set zone_id = 'C' where place_id = 'B'"], ids=["좌표", "방향", "구역"])
def test_an_agreed_place_that_moved_is_asked_again(p, change):  # noqa: F811
    p.zone("C", "POINT-C", "C-1")
    asked(p)
    answer(p, 1, "ACCEPT")
    p.sql(change)
    apply_controls(p)
    plan(p)
    assert hold(p) == ("B", "B", 2, "RECONSENT_REQUIRED")
    assert answer(p, 2, "ACCEPT")["hold"] == "B" and not read_ledger(p)[0]["is_hold_moved"]


def test_another_place_at_the_same_spot_is_another_question(p):  # noqa: F811
    asked(p)
    p.zone("C", "POINT-C", "C-1")
    p.sql("update zones set location = (select location from zones where zone_id = 'B') where zone_id = 'C'")
    add_place(p, "C", "C", kind="SITE", walk_point="SRID=4326;POINT(127.0731 37.5154)")
    control(p, "B")
    apply_controls(p)
    plan(p)
    assert hold(p) == ("A", "C", 2, "RECONSENT_REQUIRED")


def test_a_pair_split_by_the_question_takes_two_cars_at_the_new_place(p):  # noqa: F811
    proposal = pair(p, expires="13:10:00")
    control(p, "A")
    apply_controls(p)
    p.sql("update planning_lanes set max_cars = 1 where lane = 'B'")
    plan(p, ask=forecast((0, 0)))
    assert p.sql("select call_id, alternative_id from planning_call_holds order by 1") == [("C-1042", "B"), ("C-1043", "B")] and proposal
    answer(p, 1, "ACCEPT")
    with pytest.raises(PlanningError, match="CLOSED"):
        answer(p, 1, "ACCEPT", "C-1043")


def test_settings_changed_while_planning_change_nothing(p):  # noqa: F811
    settings = {}

    async def swap():
        control(p, "A")
        async with await psycopg.AsyncConnection.connect(p.dsn) as conn:
            await ledger.apply_controls(conn, "VENUE-1")
        settings["control_version"] = 2
    with pytest.raises(PlanningError, match="STALE_CONTROL"):
        asyncio.run(cycle.run(connect_to(p), "VENUE-1", [ORIGIN], forecast(before=swap), estimate(), walk=walk, settings=settings))


def test_writes_are_refused_inside_an_open_transaction(p):  # noqa: F811
    async def go(conn):
        await conn.execute("select 1")
        async with controls.locked(conn):
            pass
    with pytest.raises(RuntimeError):
        run(p, go)


# 워커

def work(p, until, **given):  # noqa: F811
    import worker_plan

    async def main():
        stop = asyncio.Event()
        task = asyncio.create_task(worker_plan.run(connect_to(p), stop, "VENUE-1", [ORIGIN], estimate=estimate(), walk=walk, interval=.02, **given))
        for _ in range(1000):
            if task.done() or await asyncio.to_thread(until):
                break
            await asyncio.sleep(.02)
        assert not task.done()
        stop.set()
        await asyncio.wait_for(task, 10)
    asyncio.run(main())


def test_a_refusal_brings_the_next_plan_forward(p):  # noqa: F811
    done = []

    def is_replaced():
        if offers(p) and not done:
            done.append(offers(p)[0][0])
            respond(p, done[0], "DECLINED")
        return len(offers(p)) > 1
    work(p, is_replaced, read_forecast=forecast((1, 0)), gather_seconds=.2)
    assert [o[2] for o in offers(p)] == ["DECLINED", "OFFERED"]


def test_many_changes_are_gathered_into_one_plan(p):  # noqa: F811
    count = []

    def keep_changing():
        made = p.count("planning_runs")
        if not made or len(count) > 60:  # 첫 계획 뒤에 바꾸기 시작하고, 모은 변경까지 계산한 뒤에 멈춘다
            return made > 1
        p.sql("update calls set status = case when status = 'CANCELED' then 'REQUESTED' else 'CANCELED' end where call_id = 'C-1042'")
        count.append(1)
    waiting(p)
    work(p, keep_changing, read_forecast=forecast((1, 0)), gather_seconds=.5)
    assert 2 <= p.count("planning_runs") <= 8


def test_an_accepted_car_is_released_one_slot_after_its_slot_when_planning_stopped(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    respond(p, offers(p)[0][0], "ACCEPTED")
    for clock, count in (("13:24:59", 0), ("13:25:00", 1)):
        p.set(clock)
        assert finish(p) == count
