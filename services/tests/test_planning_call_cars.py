"""다시 계획해도 앞서 부른 차가 자기 호출을 맡는지 실제 DB로 확인한다."""
import psycopg
import pytest
from planning_world import control, estimate, forecast, offers
from test_dispatch_store import dsn, w  # noqa: F401
from test_migrations import world  # noqa: F401
from test_planning_guard import next_venue, only, venue_2
from test_planning_ledger import apply_controls, p, plan, respond, waiting  # noqa: F401
from test_planning_race import cycle_with, held_up
from test_planning_recheck import move_to, pair, see_all, totals

from planning.contract import PlanningError
from planning.supply import calls, ledger


def replan(p, eta=None):
    return plan(p, ask=forecast((0, 0)), eta=eta)[1]


def cars(p):
    return dict(p.sql("select call_id, vehicle_id from planning_call_cars join zone_recommendations using (recommendation_id) where closed_at is null"))


def accept(p, scheduled=None, driver="D-V1"):
    waiting(p)
    p.sql("update call_conditions set zone_id = 'A' where call_id = 'C-1042'")
    if scheduled:
        p.sql("update calls set scheduled_at = %s where call_id = 'C-1042'", p.at(scheduled))
    replan(p)
    respond(p, driver, "ACCEPTED")


def advance(p, at):
    p.set(at)
    see_all(p, at)


def test_an_accepted_car_follows_its_call_without_changing_destination(p):  # noqa: F811
    accept(p)
    p.sql("update call_conditions set zone_id = 'B' where call_id = 'C-1042'")
    made = replan(p)
    assert [(r["candidate_id"], r["secured"]) for r in made.rows if r["target"]] == [("B", 1)]
    assert offers(p) == [("D-V1", "A", "ACCEPTED", None)]


def test_a_new_call_crossing_two_boundaries_does_not_take_a_reservations_car(p):  # noqa: F811
    accept(p, "13:15:00")
    advance(p, "13:05:05")
    waiting(p, "C-1043", ready="13:06:00")
    p.sql("update calls set requested_at = clock_timestamp() where call_id = 'C-1043'")
    advance(p, "13:15:05")
    assert len(replan(p).offers) == 1 and totals(p) == (0, 1)
    assert cars(p) == {"C-1042": "V1", "C-1043": "V2"}


def test_a_reservation_keeps_its_car_across_a_change_of_slot(p):  # noqa: F811
    accept(p, "13:15:00")
    p.sql("update calls set scheduled_at = %s where call_id = 'C-1042'", p.at("13:21:00"))
    advance(p, "13:05:05")
    replan(p)
    assert offers(p, "vehicle_id, status, slot_at") == [("V1", "ACCEPTED", p.at("13:15:00"))] and totals(p) == (1, 0)


def test_only_a_recommended_car_is_asked_beyond_the_distance_limit(p):  # noqa: F811
    accept(p)
    p.sql(move_to("127.55 37.5154", "shift_id in ('S-V1', 'S-V2')"))
    asked = set()

    async def eta(pickup, cars, at, **kwargs):
        asked.update(c["vehicle_id"] for c in cars)
        rows = await estimate()(pickup, cars, at, **kwargs)
        for row in rows:
            if row["vehicle_id"] == "V1":
                row["duration_seconds"] = 900
        return rows

    assert not replan(p, eta).offers
    assert asked == {"V1", "V3"} and totals(p) == (0, 0)


def test_a_two_seater_without_room_does_not_block_the_car_for_a_pair(p):  # noqa: F811
    p.sql("delete from planning_places where place_id = 'B'")
    p.sql("update vehicles set capacity = 2 where vehicle_id = 'V1'")
    waiting(p)
    waiting(p, "C-1043")
    replan(p)
    for driver in ("D-V1", "D-V2"):
        respond(p, driver, "ACCEPTED")
    advance(p, "13:06:00")
    pair(p, pickup="13:20:00", expires="13:15:00")
    p.call("C-9", "PT-9", p.at("13:04:00"), p.at("13:40:00"), [("P3-9", 0)], mode="SOLO")
    # 밀려 온 한 팀의 자리는 이미 승차장에 있는 2인승 차가 맡는다.
    p.driver("V0", zone="A", phase="WAITING", arrived="13:05:00", seats=2, seen="13:06:00")
    assert not replan(p).offers and totals(p) == (2, 0)
    assert cars(p) == {"C-1042": "V2", "C-1043": "V2"}


def test_a_car_too_late_for_the_new_place_can_take_another_call_at_the_old_one(p):  # noqa: F811
    accept(p)
    waiting(p, "C-1043")
    p.sql("update call_conditions set zone_id = case call_id when 'C-1042' then 'B' else 'A' end")

    async def eta(pickup, cars, at, **kwargs):
        rows = await estimate()(pickup, cars, at, **kwargs)
        for row in rows:
            if row["vehicle_id"] == "V1" and pickup["pickup_point_id"] == "B":
                row["duration_seconds"] = 958
        return rows

    assert [o["candidate_id"] for o in replan(p, eta).offers] == ["B"]
    assert cars(p) == {"C-1042": "V2", "C-1043": "V1"} and totals(p) == (1, 1)


@pytest.mark.parametrize("far", [False, True])
def test_an_unanswered_offer_is_replaced_when_the_place_changes(p, far):  # noqa: F811
    waiting(p)
    replan(p)
    if far:
        p.sql(move_to("127.55 37.5154", "shift_id = 'S-V1'"))
    p.sql("update call_conditions set zone_id = 'B' where call_id = 'C-1042'")
    replan(p)
    assert offers(p, "candidate_id, status, close_reason") == [("A", "CLOSED", "RECHECK"), ("B", "OFFERED", None)]
    assert cars(p) == {"C-1042": "V2" if far else "V1"}


def test_an_accepted_car_can_take_the_next_call_after_cancellation(p):  # noqa: F811
    accept(p)
    p.sql("update calls set status = 'CANCELED' where call_id = 'C-1042'")
    waiting(p, "C-1043")
    assert not replan(p).offers and cars(p) == {"C-1043": "V1"}


def test_a_call_inherits_a_forecast_car_and_keeps_it_after_moving(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    respond(p, "D-V1", "ACCEPTED")
    assert not cars(p)
    waiting(p)
    assert not replan(p).offers and cars(p) == {"C-1042": "V1"}
    p.sql("update call_conditions set zone_id = 'B' where call_id = 'C-1042'")
    assert not replan(p).offers and totals(p) == (1, 0)
    advance(p, "13:20:01")
    replan(p)
    assert offers(p, "candidate_id, status, slot_at") == [("A", "ACCEPTED", p.at("13:35:00"))]
    assert cars(p) == {"C-1042": "V1"}


@pytest.mark.parametrize("moved", [False, True])
def test_the_first_car_takes_a_pair_then_keeps_the_call_at_its_place(p, moved):  # noqa: F811
    p.seen("V1", "13:00:00")
    accept(p, driver="D-V2")
    waiting(p, "C-1043")
    p.sql("update call_conditions set zone_id = 'A'")
    advance(p, "13:04:04")
    replan(p)
    respond(p, "D-V1", "ACCEPTED")
    separate = cars(p)
    assert separate == {"C-1042": "V2", "C-1043": "V1"}
    assert not replan(p).offers and cars(p) == separate
    pair(p)
    assert not replan(p).offers and cars(p) == {"C-1042": "V2", "C-1043": "V2"}
    assert len(offers(p)) == 2 and not p.count("zone_recommendations", "closed_at is not null")
    p.sql("update calls set active_proposal_id = null, status = 'REQUESTED'")
    if moved:
        p.sql("update call_conditions set zone_id = 'B' where call_id = 'C-1042'")
    replan(p)
    assert cars(p) == ({"C-1042": "V3", "C-1043": "V2"} if moved else separate)


@pytest.mark.parametrize("accepted", [False, True])
def test_a_four_seater_can_swap_teams_in_the_same_slot(p, accepted):  # noqa: F811
    only(p, "V1", "V2")
    p.sql("update vehicles set capacity = case vehicle_id when 'V1' then 4 else 2 end")
    p.sql("update registrations set capacity = case vehicle_id when 'V1' then 4 else 2 end")
    p.sql("update call_conditions set zone_id = 'A', headcount = case call_id when 'C-1042' then 1 else 4 end")
    waiting(p)
    replan(p)
    assert cars(p) == {"C-1042": "V1"}
    if accepted:
        respond(p, "D-V1", "ACCEPTED")
    waiting(p, "C-1043")
    for added in (1, 0):
        made = replan(p)
        assert len(made.offers) == added and not any(r["no_candidate"] for r in made.rows)
        assert cars(p) == {"C-1042": "V2", "C-1043": "V1"}
        assert totals(p) == ((1, 1) if accepted else (0, 2))


def test_a_car_keeps_its_team_if_another_can_take_the_large_team(p):  # noqa: F811
    only(p, "V1", "V2")
    p.sql("update call_conditions set zone_id = 'A', headcount = case call_id when 'C-1042' then 1 else 3 end")
    accept(p)
    waiting(p, "C-1043")
    replan(p)
    assert cars(p) == {"C-1042": "V1", "C-1043": "V2"}


def test_a_call_changing_venues_releases_the_old_offer(p):  # noqa: F811
    next_venue(p)
    waiting(p)
    p.sql("update call_conditions set zone_id = 'A'")
    replan(p)
    old = p.one("select recommendation_id from zone_recommendations")
    p.sql("update call_conditions set zone_id = 'Z2'")
    replan(p)
    venue_2(p, ask=forecast((0, 0)))
    with pytest.raises(PlanningError, match="CLOSED"):
        respond(p, "D-V1", "ACCEPTED", old)
    driver, new = p.sql("select driver_id, recommendation_id from zone_recommendations where candidate_id = 'Z2'")[0]
    assert respond(p, driver, "ACCEPTED", new) == "ACCEPTED"
    assert offers(p, "candidate_id, status, close_reason") == [("A", "CLOSED", "EXCESS"), ("Z2", "ACCEPTED", None)]


def test_a_forecast_car_does_not_inherit_a_later_reservation(p):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    respond(p, "D-V1", "ACCEPTED")
    waiting(p, ready="13:20:00")
    p.sql("update calls set scheduled_at = %s where call_id = 'C-1042'", p.at("13:20:00"))
    p.sql("update call_conditions set zone_id = 'A'")
    for _ in range(2):
        made = replan(p)
        assert not made.offers and totals(p) == (0, 0)
        assert not cars(p)


def test_a_lost_car_without_a_replacement_follows_its_call_on_return(p):  # noqa: F811
    accept(p)
    p.seen("V1", "13:00:00")
    made = replan(p, estimate(1300))
    assert totals(p) == (0, 0) and sum(r["no_candidate"] for r in made.rows) == 1
    assert cars(p) == {"C-1042": "V1"}
    advance(p, "13:04:10")
    p.sql("update call_conditions set zone_id = 'B'")
    assert not replan(p).offers and totals(p) == (1, 0)
    assert offers(p) == [("D-V1", "A", "ACCEPTED", None)]


def test_a_withdrawn_offer_does_not_block_the_accepted_car_for_a_pair(p):  # noqa: F811
    waiting(p)
    p.sql("update call_conditions set zone_id = 'B'")
    replan(p)
    advance(p, "13:04:04")
    waiting(p, "C-1043")
    replan(p)
    respond(p, "D-V2", "ACCEPTED")
    assert cars(p) == {"C-1042": "V1", "C-1043": "V2"}
    p.sql("update call_conditions set zone_id = 'A'")
    pair(p)
    assert not replan(p).offers and totals(p) == (1, 0)
    assert offers(p) == [("D-V1", "B", "CLOSED", "RECHECK"), ("D-V2", "B", "ACCEPTED", None)]
    assert cars(p) == {"C-1042": "V2", "C-1043": "V2"}


@pytest.mark.parametrize("pickup, second_place", [("13:15:00", "B"), ("13:20:00", "A")])
def test_an_accepted_car_beats_an_earlier_pending_offer_for_a_pair(p, pickup, second_place):  # noqa: F811
    waiting(p, ready=pickup)
    p.sql("update call_conditions set zone_id = 'A' where call_id = 'C-1042'")
    replan(p)
    advance(p, "13:04:04")
    waiting(p, "C-1043")
    p.sql("update call_conditions set zone_id = %s where call_id = 'C-1043'", second_place)
    replan(p)
    respond(p, "D-V2", "ACCEPTED")
    assert offers(p, "vehicle_id, candidate_id, slot_at, status") == [
        ("V1", "A", p.at(pickup), "OFFERED"), ("V2", second_place, p.at("13:15:00"), "ACCEPTED")]
    assert cars(p) == {"C-1042": "V1", "C-1043": "V2"}
    p.sql("update call_conditions set zone_id = 'A'")
    pair(p, pickup=pickup)
    for _ in range(2):
        assert not replan(p).offers and totals(p) == (1, 0)
        assert cars(p) == {"C-1042": "V2", "C-1043": "V2"}


def test_the_only_car_takes_the_real_call_before_a_smaller_forecast_party(p):  # noqa: F811
    only(p, "V1")
    p.sql("delete from planning_places where place_id = 'B'")
    p.sql("update vehicles set capacity = 3 where vehicle_id = 'V1'")
    p.sql("update registrations set capacity = 3 where vehicle_id = 'V1'")
    waiting(p)
    p.sql("update call_conditions set zone_id = 'A', headcount = 3 where call_id = 'C-1042'")
    for _ in range(2):
        _, made = plan(p, ask=forecast((1, 0)))
        assert [(r["target"], r["no_candidate"]) for r in made.rows if r["target"]] == [(2, 1)]
        assert offers(p, "vehicle_id, seat_count") == [("V1", 3)]
        assert cars(p) == {"C-1042": "V1"}


@pytest.mark.parametrize("blocked", ["control", "permission"])
def test_an_ended_offer_needs_its_original_place_in_the_new_slot(p, blocked):  # noqa: F811
    accept(p)
    if blocked == "control":
        control(p, "A", starts="13:30:00")
    else:
        p.sql("update planning_places set valid_to = %s where place_id = 'A'", p.at("13:20:00"))
    assert apply_controls(p) == 0
    p.sql("update call_conditions set zone_id = 'B' where call_id = 'C-1042'")
    advance(p, "13:20:01")
    made = replan(p)
    assert not made.moved and totals(p) == (0, 1)
    assert offers(p, "candidate_id, slot_at, status, close_reason") == [
        ("A", p.at("13:15:00"), "CLOSED", "WINDOW_END"), ("B", p.at("13:35:00"), "OFFERED", None)]
    assert apply_controls(p) == 0


def test_two_accepted_cars_swap_the_forecast_seat_for_a_large_call(p):  # noqa: F811
    only(p, "V1", "V2")
    p.sql("delete from planning_places where place_id = 'B'")
    p.sql("update vehicles set capacity = case vehicle_id when 'V1' then 4 else 2 end")
    p.sql("update registrations set capacity = case vehicle_id when 'V1' then 4 else 2 end")
    p.sql("update call_conditions set zone_id = 'A', headcount = case call_id when 'C-1042' then 1 else 4 end")
    accept(p)
    plan(p, ask=forecast((1, 0)))
    respond(p, "D-V2", "ACCEPTED")
    assert cars(p) == {"C-1042": "V1"}
    waiting(p, "C-1043")
    for _ in range(2):
        _, made = plan(p, ask=forecast((1, 0)))
        assert cars(p) == {"C-1042": "V2", "C-1043": "V1"}
        assert totals(p) == (2, 0) and sum(r["no_candidate"] for r in made.rows) == 1
        assert offers(p, "vehicle_id, status") == [("V1", "ACCEPTED"), ("V2", "ACCEPTED")]


@pytest.mark.parametrize("accepted", [False, True])
def test_a_new_four_seater_leaves_the_first_call_with_its_car(p, accepted):  # noqa: F811
    p.sql("delete from planning_places where place_id = 'B'")
    p.sql("update vehicles set capacity = case vehicle_id when 'V2' then 2 else 4 end")
    p.sql("update registrations set capacity = case vehicle_id when 'V2' then 2 else 4 end")
    p.sql("update call_conditions set zone_id = 'A', headcount = case call_id when 'C-1042' then 1 else 4 end")
    accept(p)
    plan(p, ask=forecast((1, 0)))
    if accepted:
        respond(p, "D-V2", "ACCEPTED")
    assert cars(p) == {"C-1042": "V1"}
    assert offers(p, "vehicle_id, status") == [("V1", "ACCEPTED"), ("V2", "ACCEPTED" if accepted else "OFFERED")]
    waiting(p, "C-1043")
    for added in (1, 0):
        _, made = plan(p, ask=forecast((1, 0)))
        assert cars(p) == {"C-1042": "V1", "C-1043": "V3"}
        assert len(made.offers) == added and not made.closed
        assert offers(p, "vehicle_id, seat_count") == [("V1", 1), ("V2", 1), ("V3", 4)]


def test_a_saved_pair_keeps_both_links_before_a_single_call(p):  # noqa: F811
    p.sql("delete from planning_places where place_id = 'B'")
    p.sql("update vehicles set capacity = 4 where vehicle_id in ('V1', 'V2')")
    p.sql("update registrations set capacity = 4 where vehicle_id in ('V1', 'V2')")
    p.driver("V4", seats=2)
    p.sql("update call_conditions set zone_id = 'A', headcount = case call_id when 'C-1042' then 1 else 2 end")

    async def late_v3(pickup, vehicles, at, **kwargs):
        rows = await estimate()(pickup, vehicles, at, **kwargs)
        for r in rows:
            if r["vehicle_id"] == "V3":
                r["duration_seconds"] = 3000
        return rows

    def solo(n, size):
        p.call(f"C-{n}", f"PT-{n}", p.at("13:04:00"), p.at("13:40:00"), [(f"P3-{n}", 0)], mode="SOLO")
        p.sql("update call_conditions set zone_id = 'A', headcount = %s where call_id = %s", size, f"C-{n}")

    pair(p)
    replan(p, late_v3)
    respond(p, "D-V1", "ACCEPTED")
    solo(1044, 2)
    replan(p, late_v3)
    respond(p, "D-V2", "ACCEPTED")
    plan(p, ask=forecast((1, 0)), eta=late_v3)
    respond(p, "D-V4", "ACCEPTED")
    assert cars(p) == {"C-1042": "V1", "C-1043": "V1", "C-1044": "V2"}
    assert totals(p) == (2, 1)

    solo(1045, 1)
    solo(1046, 4)
    first = None
    for new_cars in (["V3"], []):
        made = replan(p)
        links = cars(p)
        assert links["C-1042"] == links["C-1043"] == "V1"
        assert links.keys() == {"C-1042", "C-1043", "C-1044", "C-1045", "C-1046"}
        assert len(set(links.values())) == 4
        assert [o["vehicle_id"] for o in made.offers] == new_cars
        assert not made.closed and totals(p) == (3, 1)
        if first is None:
            first = links
        else:
            assert links == first


def test_a_saved_link_comes_before_a_temporary_overdue_claim(p):  # noqa: F811
    p.sql("delete from planning_places where place_id = 'B'")
    p.sql("update vehicles set capacity = case vehicle_id when 'V3' then 2 else 4 end")
    p.sql("update registrations set capacity = case vehicle_id when 'V3' then 2 else 4 end")
    p.sql("update call_conditions set zone_id = 'A', headcount = case call_id when 'C-1042' then 2 else 1 end")
    plan(p, ask=forecast((1, 0)))
    respond(p, "D-V1", "ACCEPTED")
    waiting(p, "C-1043", ready="13:20:00")
    plan(p, ask=forecast((1, 1)))
    for driver in ("D-V2", "D-V3"):
        respond(p, driver, "ACCEPTED")
    assert cars(p) == {"C-1043": "V2"}
    assert offers(p, "vehicle_id, slot_at") == [("V1", p.at("13:15:00")), ("V2", p.at("13:20:00")), ("V3", p.at("13:20:00"))]
    advance(p, "13:05:05")
    waiting(p)
    p.sql("update calls set requested_at = %s where call_id = 'C-1042'", p.at("13:04:30"))
    p.call("C-1044", "PT-9", p.at("13:05:03"), p.at("13:40:00"), [("P3-1044", 0)], mode="SOLO")
    p.sql("update call_conditions set zone_id = 'A', headcount = 3 where call_id = 'C-1044'")
    for _ in range(2):
        made = replan(p)
        assert cars(p) == {"C-1042": "V3", "C-1043": "V2", "C-1044": "V1"}
        assert not made.offers and not made.closed and totals(p) == (3, 0)


def test_a_car_following_its_call_keeps_a_link_across_three_plans(p):  # noqa: F811
    p.driver("V4")
    waiting(p)
    p.sql("update call_conditions set zone_id = case call_id when 'C-1042' then 'B' else 'A' end, headcount = 2")
    replan(p)
    respond(p, "D-V1", "ACCEPTED")
    waiting(p, "C-1043")
    replan(p)
    plan(p, ask=forecast((1, 0)))
    respond(p, "D-V3", "ACCEPTED")
    before = offers(p)
    assert before == [("D-V1", "B", "ACCEPTED", None), ("D-V2", "A", "OFFERED", None), ("D-V3", "A", "ACCEPTED", None)]
    assert cars(p) == {"C-1042": "V1", "C-1043": "V2"}
    p.sql("update call_conditions set zone_id = 'A' where call_id = 'C-1042'")
    for _ in range(3):
        _, made = plan(p, ask=forecast((1, 0)))
        assert "V1" in cars(p).values()
        assert not made.offers and totals(p) == (2, 1) and offers(p) == before


def move_before_control(p):
    accept(p)
    p.sql("update call_conditions set zone_id = 'B' where call_id = 'C-1042'")
    advance(p, "13:20:01")
    p.add("operators", operator_id="op", auth_subject="op", password_hash="x", display_name="운영", role="ADMIN")
    return ("insert into zone_controls (zone_id, operator_id, starts_at, reason, status)"
            " values ('A', 'op', '2026-12-24T13:30:00Z', '행사', 'ACTIVE')")


def test_an_unselected_destination_is_locked_until_the_new_slot_is_saved(p, monkeypatch):  # noqa: F811
    insert = move_before_control(p)
    save = ledger._save_run

    async def try_control(conn, doc, *args):
        assert {s["candidate_id"] for row in doc["rows"] for s in row["selected"]} == {"B"}
        with psycopg.connect(p.dsn) as other:
            other.execute("set local lock_timeout = '100ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                other.execute(insert)
        await save(conn, doc, *args)

    monkeypatch.setattr(ledger, "_save_run", try_control)
    assert replan(p).moved and totals(p) == (1, 0)


def test_a_control_committed_before_the_destination_lock_prevents_publication(p):  # noqa: F811
    insert = move_before_control(p)
    result = held_up(p, insert, cycle_with(p, ask=forecast((0, 0))))
    assert str(result) == "STALE_CONTROL" and p.count("planning_runs") == 1
    assert apply_controls(p) == 0
    assert not replan(p).moved and totals(p) == (0, 1)


def test_a_failure_after_saving_calls_rolls_back_the_recommendations_too(p, monkeypatch):  # noqa: F811
    accept(p)
    before = offers(p), cars(p)
    p.sql("update calls set status = 'CANCELED' where call_id = 'C-1042'")
    waiting(p, "C-1043")
    p.sql("update call_conditions set zone_id = 'B' where call_id = 'C-1043'")

    async def fail(conn, *args):
        assert await (await conn.execute("select call_id from planning_call_cars")).fetchall() == [("C-1043",)]
        raise RuntimeError("저장 실패")

    monkeypatch.setattr(calls, "save_review", fail)
    with pytest.raises(RuntimeError, match="저장 실패"):
        replan(p)
    assert (offers(p), cars(p)) == before


def test_existing_recommendations_survive_the_call_car_migration(world):  # noqa: F811
    from test_zone_allocation_tables import allocation, recommendation
    world.down("0025")
    offer = recommendation(world, allocation(world))
    world.up("head")
    assert not world.count("planning_call_cars")
    world.add("planning_call_cars", call_id="C-1042", recommendation_id=offer)
    world.down("0025")
    assert world.one("select to_regclass('planning_call_cars')") is None
    world.up("head")
    assert not world.count("planning_call_cars") and world.one("select recommendation_id from zone_recommendations") == offer
