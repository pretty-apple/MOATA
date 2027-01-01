"""계산하거나 답하는 동안 통제·지점·기사·호출이 바뀌면 옛 내용을 저장하지 않는지. 두 연결을 실제로 겹쳐 확인한다."""
import asyncio

import psycopg
import pytest
from planning_world import ORIGIN, add_curb, add_place, add_sites, connect_to, control, estimate, forecast, offers, walk
from test_dispatch_store import dsn, run, w  # noqa: F401
from test_planning_ledger import (answer, apply_controls, closed, finish, hold, p, plan, promise, read_ledger, respond, trip, waiting)  # noqa: F401

from planning import cycle
from planning.contract import PlanningError
from planning.supply import ledger


def held_up(p, first, step):  # noqa: F811
    """first를 커밋하지 않은 채 step을 시작하고 잠시 뒤 커밋한다. step의 결과 또는 오류를 준다."""
    async def main():
        async with await psycopg.AsyncConnection.connect(p.dsn) as other, await psycopg.AsyncConnection.connect(p.dsn) as conn:
            await other.execute(first)
            task = asyncio.create_task(step(conn))
            await asyncio.sleep(.3)
            assert not task.done()  # 실제로 기다리고 있어야 겹친 것이다
            await other.commit()
            return (await asyncio.gather(task, return_exceptions=True))[0]
    return asyncio.run(main())


def accept(p, number=0):  # noqa: F811
    offer, driver = p.sql("select recommendation_id, driver_id from zone_recommendations order by created_at, driver_id")[number]
    return lambda conn: ledger.respond(conn, offer, driver, "ACCEPTED")


def cycle_with(p, **given):  # noqa: F811
    async def step(conn):
        return await cycle.run(connect_to(p), "VENUE-1", [ORIGIN], given.get("ask") or forecast(), given.get("eta") or estimate(), walk=walk)
    return step


def test_a_zone_closed_while_an_answer_waits_refuses_it(p):  # noqa: F811
    plan(p)
    result = held_up(p, "update zones set status = 'CLOSED' where event_venue_id = 'VENUE-1'", accept(p))
    assert str(result) == "CLOSED" and offers(p)[0][2:] == ("CLOSED", "STOP_CONTROL")


def test_a_zone_closed_while_a_plan_waits_is_not_recommended(p):  # noqa: F811
    result = held_up(p, "update zones set status = 'CLOSED' where event_venue_id = 'VENUE-1'", cycle_with(p))
    assert str(result) == "STALE_CONTROL" and not offers(p) and not p.count("planning_runs")


@pytest.mark.parametrize("change, reason", [
    ("update bays set status = 'CLOSED'", "PLACE_CHANGED"), ("update planning_places set permission = 'UNKNOWN'", "PLACE_CHANGED"),
    ("update planning_places set valid_to = '2026-12-24T13:16:00Z'", "PLACE_CHANGED"), ("update dispatch_pickup_policy set revision = 2", "PLACE_CHANGED"),
    ("update drivers set status = 'SUSPENDED'", "DRIVER_INELIGIBLE")])
def test_an_answer_checks_the_place_and_the_driver_again(p, change, reason):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    p.sql(change)
    with pytest.raises(PlanningError, match="CLOSED"):
        run(p, accept(p))
    assert p.sql("select status from zone_recommendations") == [("CLOSED",)]
    if reason == "PLACE_CHANGED":
        assert set(closed(p).values()) == {reason}


@pytest.mark.parametrize("change", ["update bays set status = 'CLOSED'", "update planning_places set permission = 'UNKNOWN'",
                                    "update dispatch_pickup_policy set revision = 2"])
def test_a_place_that_lost_its_approval_ends_recommendations_without_a_new_plan(p, change):  # noqa: F811
    plan(p)
    run(p, accept(p))
    p.sql(change)
    assert apply_controls(p) == 2 and set(closed(p).values()) == {"PLACE_CHANGED"}


def test_an_answer_goes_through_while_the_position_is_briefly_lost(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    p.sql("update dispatch_presence set recorded_at = recorded_at - interval '5 minutes', received_at = received_at - interval '5 minutes'")
    assert run(p, accept(p)) == "ACCEPTED"


def test_a_plan_gives_up_soon_when_a_driver_row_is_locked_and_controls_go_on(p):  # noqa: F811
    async def main():
        async with await psycopg.AsyncConnection.connect(p.dsn) as other:
            await other.execute("select 1 from drivers for update")
            task = asyncio.create_task(cycle_with(p)(None))
            result, = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
            async with await psycopg.AsyncConnection.connect(p.dsn) as conn:
                await asyncio.wait_for(ledger.apply_controls(conn, "VENUE-1"), 1)
            return result
    assert str(asyncio.run(main())) == "BUSY" and not p.count("planning_runs") and not offers(p)


def test_a_recommendation_that_expires_while_the_plan_waits_is_not_counted(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))

    async def main():
        async with await psycopg.AsyncConnection.connect(p.dsn) as other:
            await other.execute("select 1 from drivers for update")
            task = asyncio.create_task(cycle_with(p)(None))
            await asyncio.sleep(.3)
            p.set("13:04:32")
            await other.execute("update dispatch_presence set recorded_at = %s, received_at = %s", (p.at("13:04:30"), p.at("13:04:30")))
            await other.commit()
            await task
    asyncio.run(main())
    assert [o[2] for o in offers(p)] == ["EXPIRED", "OFFERED", "OFFERED"] and len({o[0] for o in offers(p)}) == 3
    assert p.sql("select secured_count, pending_count from planning_targets join planning_runs using (plan_id) where is_published") == [(0, 2)]


def test_an_older_plan_does_not_undo_the_question_of_a_newer_one(p):  # noqa: F811
    promise(p)

    async def newer():
        control(p, "A")
        async with await psycopg.AsyncConnection.connect(p.dsn) as conn:
            await ledger.apply_controls(conn, "VENUE-1")
        await cycle_with(p)(None)
    with pytest.raises(PlanningError, match="STALE"):
        plan(p, ask=forecast(before=newer))
    assert hold(p) == ("A", "B", 1, "RECONSENT_REQUIRED")


@pytest.mark.parametrize("status", ["CANCELED", "CONFIRMED"])
def test_a_call_that_ends_while_planning_is_left_out_without_losing_the_plan(p, status):  # noqa: F811
    promise(p)
    control(p, "A")
    apply_controls(p)

    async def end():
        p.sql("update calls set status = %s where call_id = 'C-1042'", status)
    zones, _ = plan(p, ask=forecast((1, 0), before=end))
    assert not zones["review"] and hold(p) == ("A", None, 1, "HELD")
    assert p.sql("select sum(team_count), sum(target_count), sum(people_count) from planning_targets") == [(1, 1, 1)] and len(offers(p)) == 1


@pytest.mark.parametrize("lng, is_asked", [(127.0741, True), (127.0790, False)])
def test_a_car_that_moved_far_while_planning_is_not_asked(p, lng, is_asked):  # noqa: F811
    p.sql("delete from dispatch_presence where shift_id <> 'S-V1'")
    p.sql("update dispatch_presence set position = 'SRID=4326;POINT(127.0731 37.5153)'")

    async def move():
        p.sql("update dispatch_presence set seq = seq + 1, position = st_setsrid(st_makepoint(%s, 37.5153), 4326)", lng)
    plan(p, ask=forecast((1, 0), before=move))
    assert bool(offers(p)) is is_asked


def test_a_place_blocked_now_is_not_recommended_even_if_it_opens_before_the_slot(p):  # noqa: F811
    control(p, "A", ends="13:10:00")
    apply_controls(p)
    plan(p)
    assert {o[1] for o in offers(p)} == {"B"} and apply_controls(p) == 0


def test_a_longer_drive_brings_the_reply_deadline_forward(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    plan(p, ask=forecast((1, 0)), eta=estimate(640))
    assert p.sql("select expires_at, drive_seconds from zone_recommendations") == [(p.at("13:04:20"), 640)]
    p.set("13:04:20")
    with pytest.raises(PlanningError, match="EXPIRED"):
        run(p, accept(p))


def test_a_control_that_ends_within_the_second_still_holds(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    control(p, offers(p)[0][1])
    p.sql("update zone_controls set ends_at = %s", p.at("13:04:02").replace(microsecond=500_000))
    assert apply_controls(p) == 1


def test_a_car_dispatched_and_released_while_the_worker_was_down_loses_its_recommendation(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    driver = offers(p)[0][0]
    respond(p, driver, "ACCEPTED")
    trip(p, driver[2:])
    p.sql("update trips set status = 'CANCELED'")
    assert finish(p) == 1 and closed(p) == {driver: "ACTUAL_DISPATCH"}


def test_the_control_version_ignores_how_the_same_control_is_written(p):  # noqa: F811
    control(p, "A", ends="13:30:00")
    apply_controls(p)
    first = p.one("select control_version from planning_controls")
    control(p, "A", ends="13:20:00")
    add_curb(p, blocked_meters="[[0, 10], [50, 60]]")
    apply_controls(p)
    p.sql("update planning_curbs set blocked_meters = '[[50, 60], [0, 10]]'")
    apply_controls(p)
    assert p.one("select control_version from planning_controls") == first


def test_settings_cannot_replace_the_snapshot_versions(p):  # noqa: F811
    with pytest.raises(ValueError, match="control_version"):
        plan(p, control_version=9)


def test_a_forecast_that_edits_the_request_is_refused(p):  # noqa: F811
    ask = forecast()

    async def edit(request):
        request["context"]["control_version"] = 9
        return await ask(request)
    with pytest.raises(PlanningError, match="FORECAST_MISMATCH"):
        plan(p, ask=edit)


# 실제 호출과 재동의

def asked(p):  # noqa: F811
    """A의 약속이 막혀 B로 옮길지 묻는 중인 호출"""
    promise(p)
    control(p, "A")
    apply_controls(p)
    plan(p)
    assert hold(p) == ("A", "B", 1, "RECONSENT_REQUIRED")


@pytest.mark.parametrize("change", [
    "update zones set location = 'SRID=4326;POINT(127.0745 37.5154)' where zone_id = 'B'", "update bays set status = 'CLOSED' where zone_id = 'B'",
    "update planning_places set permission = 'UNKNOWN' where place_id = 'B'",
    "update planning_places set walk_point = 'SRID=4326;POINT(127.0745 37.5154)' where place_id = 'B'"], ids=["좌표", "정차 칸", "승인", "보행 지점"])
def test_consent_is_refused_when_the_alternative_is_no_longer_what_was_shown(p, change):  # noqa: F811
    asked(p)
    p.sql(change)
    with pytest.raises(PlanningError, match="CLOSED"):
        answer(p, 1, "ACCEPT")
    assert hold(p) == ("A", "B", 1, "RECONSENT_REQUIRED")


def test_consent_is_refused_when_the_alternative_closes_during_the_slot(p):  # noqa: F811
    asked(p)
    control(p, "B", starts="13:19:00")
    with pytest.raises(PlanningError, match="CLOSED"):
        answer(p, 1, "ACCEPT")


def test_consent_counts_the_cars_already_promised_there(p):  # noqa: F811
    asked(p)
    for n in range(5):
        p.call(f"C-{n}", f"PT-{n}", p.at("13:00:00"), p.at("14:00:00"), [(f"P3-{n}", 0)], mode="SOLO")
        p.add("planning_call_holds", call_id=f"C-{n}", event_venue_id="VENUE-1", slot_at=p.at("13:15:00"), candidate_id="B", version=1, status="HELD",
              control_version=1, updated_at=p.at("13:00:00"))
    with pytest.raises(PlanningError, match="CLOSED"):  # 정차 칸 하나로 5분에 다섯 대다
        answer(p, 1, "ACCEPT")
    p.sql("update calls set status = 'CANCELED' where call_id = 'C-0'")
    assert answer(p, 1, "ACCEPT")["hold"] == "B"


@pytest.mark.parametrize("change", ["update planning_lanes set max_cars = 0 where lane = 'B'", "update planning_places set waiting_people = 3 where place_id = 'B'"])
def test_consent_respects_the_lane_and_the_waiting_space(p, change):  # noqa: F811
    asked(p)
    p.sql(change)
    with pytest.raises(PlanningError, match="CLOSED"):
        answer(p, 1, "ACCEPT")


def test_consent_to_a_spot_on_a_curb_holds_until_the_spot_moves(p):  # noqa: F811
    p.sql("update planning_places set permission = 'UNKNOWN' where place_id = 'B'")
    add_curb(p)
    asked_at = hold_on_curb(p)
    p.sql("update planning_curbs set blocked_meters = '[[0, 400]]'")
    with pytest.raises(PlanningError, match="CLOSED"):
        answer(p, 1, "ACCEPT")
    p.sql("update planning_curbs set blocked_meters = '[]'")
    assert answer(p, 1, "ACCEPT")["hold"] == asked_at


def hold_on_curb(p):  # noqa: F811
    promise(p)
    control(p, "A")
    apply_controls(p)
    plan(p)
    assert hold(p)[1].startswith("road@")
    return hold(p)[1]


def test_a_passenger_can_say_no_after_the_original_place_is_gone(p):  # noqa: F811
    asked(p)
    p.sql("delete from planning_places where place_id = 'A'")
    assert answer(p, 1, "DECLINE")["state"] == "PAUSED"


def test_a_moved_alternative_is_asked_again_with_the_version_it_is_saved_under(p):  # noqa: F811
    asked(p)
    p.sql("update zones set location = 'SRID=4326;POINT(127.0745 37.5154)' where zone_id = 'B'")
    zones, _ = plan(p)
    assert hold(p) == ("A", "B", 2, "RECONSENT_REQUIRED") and zones["review"][0]["version"] == 2


def test_a_call_near_two_venues_belongs_to_the_nearer_one(p):  # noqa: F811
    waiting(p)
    p.add("event_venues", event_venue_id="VENUE-2", name="옆 행사장")
    p.add("zones", zone_id="Z2", event_venue_id="VENUE-2", name="옆", location="SRID=4326;POINT(127.0760 37.5154)", status="OPEN")
    add_place(p, "Z2", "Z2", event_venue_id="VENUE-2", kind="SITE", walk_point="SRID=4326;POINT(127.0760 37.5154)")
    assert [c["call"] for c in read_ledger(p)] == ["C-1042"]
    p.sql("update zones set location = (select origin from calls where call_id = 'C-1042') where zone_id = 'Z2'")
    p.sql("update zones set location = 'SRID=4326;POINT(127.0760 37.5154)' where event_venue_id = 'VENUE-1'")
    assert read_ledger(p) == []


def test_a_call_is_found_at_a_venue_with_only_a_curb(p):  # noqa: F811
    waiting(p)
    add_curb(p, curb_line="SRID=4326;LINESTRING(127.071 37.5154, 127.075 37.5154)")
    p.sql("delete from planning_places where kind = 'SITE'")
    assert [c["call"] for c in read_ledger(p)] == ["C-1042"]


def test_a_forecast_hanging_forever_does_not_stop_the_next_plan(p):  # noqa: F811
    import worker_plan
    started, ended = [], []

    async def hang(request):
        started.append(1)
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(1)

    async def main():
        stop = asyncio.Event()
        task = asyncio.create_task(worker_plan.run(connect_to(p), stop, "VENUE-1", [ORIGIN], forecast=hang, estimate=estimate(), walk=walk,
                                                   interval=.02, plan_interval=.02, plan_limit=.2))
        for _ in range(200):
            if len(started) > 2:
                break
            await asyncio.sleep(.02)
        stop.set()
        await asyncio.wait_for(task, 2)
    asyncio.run(main())
    assert len(started) > 2 and len(ended) == len(started)


@pytest.mark.parametrize("change", ["update bays set status = 'CLOSED'", "update planning_places set permission = 'UNKNOWN'",
                                    "update dispatch_pickup_policy set revision = 2"])
def test_a_plan_made_before_a_place_changed_is_not_saved(p, change):  # noqa: F811
    async def spoil():
        p.sql(change)
    with pytest.raises(PlanningError, match="STALE_MAP"):
        plan(p, ask=forecast(before=spoil))
    assert not offers(p) and not p.count("planning_runs")


def test_a_car_lost_while_waiting_for_its_lock_is_replaced(p):  # noqa: F811
    fast = {"V1": 100, "V2": 200, "V3": 300}

    async def eta(pickup, cars, depart_at, *, deadline=None):
        return [{"driver_id": c["driver_id"], "vehicle_id": c["vehicle_id"], "status": "OK", "duration_seconds": fast[c["vehicle_id"]], "distance_meters": 1}
                for c in cars]
    held_up(p, "update drivers set status = 'SUSPENDED' where driver_id = 'D-V1'", cycle_with(p, ask=forecast((1, 0)), eta=eta))
    assert [o[0] for o in offers(p)] == ["D-V2"]


@pytest.mark.parametrize("expires, is_pool", [("13:04:10", True), ("13:04:01", False)])
def test_an_agreed_pair_counts_as_one_car_only_until_its_proposal_expires(p, expires, is_pool):  # noqa: F811
    for call in ("C-1042", "C-1043"):
        waiting(p, call, mode="EXTERNAL_POOL")
    p.sql("set session_replication_role = replica")
    pair = p.add("proposals", pickup_at=p.at("13:15:00"), expires_at=p.at(expires), status="DRIVER_PENDING", route_plan="{}", entrance="동문")
    p.add("dispatch_context", proposal_id=pair, job_id="J", candidate_id="c", zone_id="A", held_at=p.at("13:03:00"), secure_by=p.at("13:10:00"),
          quote_id="q", quote_until=p.at("13:10:00"), snapshot="{}")
    p.sql("update calls set status = 'PROVISIONAL', active_proposal_id = %s where call_id in ('C-1042', 'C-1043')", pair)
    p.sql("set session_replication_role = origin")
    assert [(c["pool_id"], c["hold"]) for c in read_ledger(p)] == [(pair, "A") if is_pool else (None, None)] * 2


def test_the_walk_to_a_chosen_spot_is_measured_on_the_walking_map(p):  # noqa: F811
    async def measured(here, pickup):
        return {"status": "OK", "walk_seconds": 50 + round((pickup["lng"] - 127.071) * 10_000)}
    p.sql("delete from planning_places")
    add_curb(p)
    zones = asyncio.run(cycle.run(connect_to(p), "VENUE-1", [ORIGIN], forecast(), estimate(), walk=measured))[0]
    site = zones["rows"][0]["selected"][0]
    assert {q["walk_sec"] for q in site["parties"]} == {50 + round((site["passenger_point"][0] - 127.071) * 10_000)}
