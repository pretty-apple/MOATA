"""추천 원장과 한 회차 전체를 실제 DB로 확인한다. 통제와 실배차가 추천보다 먼저 반영되는지가 핵심이다."""
import asyncio

import pytest
from planning_world import ORIGIN, SLOTS, add_curb, add_sites, connect_to, control, estimate, forecast, offers, walk
from test_dispatch_store import dsn, run, w  # noqa: F401

from planning import cycle
from planning.contract import PlanningError
from planning.spatial import curb, site_map
from planning.supply import calls, controls, ledger


@pytest.fixture
def p(w):  # noqa: F811
    """승차 지점 A·B(각 정차 칸 하나). V1은 B에서 기다리고 V2·V3은 빈 차다."""
    w.sql("update calls set status = 'CANCELED'")
    add_sites(w)
    w.sql("update dispatch_presence set phase = 'NEARBY', zone_id = null, arrived_at = null")
    w.driver("V2")
    w.driver("V3")
    run(w, lambda c: ledger.apply_controls(c, "VENUE-1"))
    return w


def plan(p, ask=None, eta=None, **settings):
    return asyncio.run(cycle.run(connect_to(p), "VENUE-1", [ORIGIN], ask or forecast(), eta or estimate(), walk=walk, settings=settings))[:2]


def apply_controls(p):
    return run(p, lambda c: ledger.apply_controls(c, "VENUE-1"))


def finish(p):
    return run(p, lambda c: ledger.close_finished(c, "VENUE-1"))


def respond(p, driver, decision, offer_id=None):
    offer_id = offer_id or p.one("select recommendation_id from zone_recommendations where driver_id = %s order by created_at desc limit 1", driver)
    return run(p, lambda c: ledger.respond(c, offer_id, driver, decision))


def closed(p):
    return dict(p.sql("select driver_id, close_reason from zone_recommendations where closed_at is not null"))


def trip(p, vehicle="V1"):
    p.sql("set session_replication_role = replica")
    p.sql("insert into trips (trip_id, shift_id, final_proposal_id, status, plate_shown) values (%s, %s, %s, 'ASSIGNED', '1234')",
          f"trip-{vehicle}", f"S-{vehicle}", f"prop-{vehicle}")
    p.sql("set session_replication_role = origin")


# 한 회차

def test_a_plan_asks_only_as_many_cars_as_are_missing(p):
    zones, made = plan(p)
    assert zones["context"]["bucket_at"] == SLOTS[0]
    assert len(offers(p)) == 2 and {o[2] for o in offers(p)} == {"OFFERED"}
    assert p.sql("select sum(target_count), sum(secured_count), sum(pending_count) from planning_targets") == [(2, 0, 2)]
    assert p.one("select expires_at - created_at from zone_recommendations limit 1").total_seconds() == 30
    respond(p, offers(p)[0][0], "ACCEPTED")
    plan(p)
    assert len(offers(p)) == 2
    assert p.sql("select sum(secured_count), sum(pending_count) from planning_targets join planning_runs using (plan_id) where is_published") == [(1, 1)]


def test_nothing_real_is_dispatched_or_sent(p):
    before = p.count("outbox"), p.count("trips"), p.count("driver_requests"), p.statuses()
    plan(p)
    respond(p, offers(p)[0][0], "ACCEPTED")
    assert (p.count("outbox"), p.count("trips"), p.count("driver_requests"), p.statuses()) == before


def test_only_the_side_the_site_faces_is_asked_for(p):
    asked = []
    plan(p, eta=estimate(asked=asked))
    assert asked and {a["heading_degrees"] for a in asked} == {90}


def test_each_plan_replaces_the_previous_one(p):
    plan(p)
    plan(p)
    assert p.sql("select generation, is_published from planning_runs order by generation") == [(1, False), (2, True)]


def test_a_generated_spot_keeps_its_place_between_plans(p):
    p.sql("delete from planning_places")
    add_curb(p)
    apply_controls(p)
    first = plan(p)[0]["rows"][0]["selected"][0]
    assert first["candidate_id"].startswith("road@") and first["dispatch_zone_id"] == "R"
    plan(p)
    assert p.sql("select distinct candidate_id from planning_targets") == [(first["candidate_id"],)]
    assert {o[1] for o in offers(p)} == {first["candidate_id"]}


def test_a_new_plan_does_not_count_an_unanswered_recommendation(p):
    plan(p, ask=forecast((1, 0)))
    first = offers(p)[0][0]
    p.set("13:04:32")  # 종료를 반영하는 워커가 멈춰 있어도 계획이 스스로 만료시킨다
    for vehicle in ("V1", "V2", "V3"):
        p.seen(vehicle, "13:04:30")
    plan(p, ask=forecast((1, 0)))
    assert closed(p) == {first: "EXPIRED"} and [o[0] != first for o in offers(p)] == [False, True]


def test_a_small_change_does_not_move_a_generated_spot(p):
    p.sql("delete from planning_places")
    add_curb(p)
    apply_controls(p)
    offset = int(plan(p, ask=forecast((1, 0)))[0]["rows"][0]["selected"][0]["candidate_id"].split("@")[1])
    p.sql("update planning_targets set candidate_id = %s", f"road@{offset + 15}")
    assert plan(p)[0]["rows"][0]["selected"][0]["candidate_id"] == f"road@{offset + 15}"


def test_the_spot_an_accepted_driver_heads_to_is_handed_to_the_placement(p, monkeypatch):
    seen, build = [], cycle.build_zones
    monkeypatch.setattr(cycle, "build_zones", lambda *args, **kept: seen.append(kept["accepted"]) or build(*args, **kept))
    plan(p, ask=forecast((1, 0)))
    driver, site = offers(p)[0][:2]
    plan(p, ask=forecast((1, 0)))  # 아직 답하지 않은 추천은 넣지 않는다
    respond(p, driver, "ACCEPTED")
    plan(p, ask=forecast((1, 0)))
    assert seen == [[], [], [site]]


# 통제

def test_a_control_closes_even_accepted_recommendations_while_everything_else_is_down(p):
    plan(p, ask=forecast((3, 0)))
    respond(p, offers(p)[0][0], "ACCEPTED")
    places = {o[1] for o in offers(p)}
    for zone in places:
        control(p, zone)
    p.sql("delete from dispatch_presence")  # 기사 위치가 모두 끊겨도
    assert apply_controls(p) == 3
    assert set(closed(p).values()) == {"STOP_CONTROL"}


@pytest.mark.parametrize("starts, ends, is_stopped", [
    ("13:19:59", None, True), ("13:20:00", None, False), ("13:00:00", "13:04:03", True), ("13:00:00", "13:04:02", False)],
    ids=["구간 안에 시작", "구간 뒤에 시작", "아직 안 끝남", "방금 끝남"])
def test_a_control_counts_from_now_until_the_slot_ends(p, starts, ends, is_stopped):
    plan(p, ask=forecast((1, 0)))
    control(p, offers(p)[0][1], starts, ends)
    assert apply_controls(p) == is_stopped


def test_a_control_on_a_curb_stops_the_spots_made_on_it(p):
    p.sql("delete from planning_places")
    add_curb(p)
    apply_controls(p)
    plan(p)
    p.sql("""update planning_curbs set blocked_meters = '[[0, 400]]'""")
    assert apply_controls(p) == len(offers(p)) > 0


def test_the_version_changes_only_when_the_controls_do(p):
    def version():
        apply_controls(p)
        return p.one("select control_version from planning_controls")
    first = version()
    assert version() == first
    control(p, "A")
    assert version() == version() == first + 1
    p.sql("update bays set status = 'CLOSED'")  # 정차 칸 사정은 통제가 아니다
    assert version() == first + 1
    p.sql("update zone_controls set status = 'ENDED'")
    assert version() == first + 2


def test_a_plan_made_before_a_control_is_not_saved(p):
    async def close_a():
        control(p, "A")
    with pytest.raises(PlanningError, match="STALE_CONTROL"):
        plan(p, ask=forecast(before=close_a))
    assert not offers(p) and not p.count("planning_runs")
    apply_controls(p)
    assert {s["candidate_id"] for s in plan(p)[0]["rows"][0]["selected"]} == {"B"}


def test_a_stopped_driver_can_be_sent_elsewhere_at_once(p):
    p.sql("delete from dispatch_presence where shift_id <> 'S-V1'")
    plan(p, ask=forecast((1, 0)))
    place = offers(p)[0][1]
    control(p, place)
    apply_controls(p)
    plan(p, ask=forecast((1, 0)))
    assert [o[1:] for o in offers(p)] == [(place, "CLOSED", "STOP_CONTROL"), ({"A": "B", "B": "A"}[place], "OFFERED", None)]


def test_without_a_control_reading_nothing_is_planned(p):
    p.sql("delete from planning_controls")
    with pytest.raises(PlanningError, match="CONTROL_UNKNOWN"):
        plan(p)


# 응답과 종료

def test_the_same_answer_twice_gives_the_first_result(p):
    plan(p)
    driver = offers(p)[0][0]
    assert [respond(p, driver, "ACCEPTED") for _ in range(2)] == ["ACCEPTED"] * 2
    with pytest.raises(PlanningError, match="CLOSED"):
        respond(p, driver, "DECLINED")


def test_someone_elses_recommendation_looks_like_a_missing_one(p):
    plan(p)
    (offer, owner), = p.sql("select recommendation_id, driver_id from zone_recommendations limit 1")
    other = next(d for d in ("D-V1", "D-V2", "D-V3") if d != owner)
    for offer_id, driver in ((offer, other), ("zrc_none", owner)):
        with pytest.raises(PlanningError, match="NOT_FOUND"):
            respond(p, driver, "ACCEPTED", offer_id)


@pytest.mark.parametrize("clock, is_late", [("13:04:31", False), ("13:04:32", True)])
def test_a_late_answer_is_refused_and_recorded(p, clock, is_late):
    plan(p, ask=forecast((1, 0)))
    p.set(clock)
    if is_late:
        with pytest.raises(PlanningError, match="EXPIRED"):
            respond(p, offers(p)[0][0], "ACCEPTED")
    else:
        respond(p, offers(p)[0][0], "ACCEPTED")
    assert offers(p)[0][2] == ("EXPIRED" if is_late else "ACCEPTED")


def test_accepting_a_place_controlled_a_moment_ago_is_refused(p):
    plan(p, ask=forecast((1, 0)))
    control(p, offers(p)[0][1])  # 워커가 아직 반영하기 전이다
    with pytest.raises(PlanningError, match="CLOSED"):
        respond(p, offers(p)[0][0], "ACCEPTED")
    assert offers(p)[0][3] == "STOP_CONTROL"


@pytest.mark.parametrize("answer, seconds, is_asked", [("DECLINED", 299, False), ("DECLINED", 300, True), (None, 329, False), (None, 330, True)])
def test_a_driver_who_said_no_or_nothing_rests_five_minutes(p, answer, seconds, is_asked):
    p.sql("delete from dispatch_presence where shift_id <> 'S-V1'")
    plan(p, ask=forecast((1, 0)))
    if answer:
        respond(p, "D-V1", answer)
    else:
        p.set("13:04:32")
        assert finish(p) == 1
    clock = f"13:{4 + (2 + seconds) // 60:02}:{(2 + seconds) % 60:02}"
    p.set(clock)
    p.seen("V1", clock)
    plan(p, ask=forecast((1, 0)))
    assert (len(offers(p)) == 2) is is_asked


def test_an_actual_dispatch_ends_the_recommendation_without_waiting_for_a_plan(p):
    plan(p)
    driver = offers(p)[0][0]
    respond(p, driver, "ACCEPTED")
    trip(p, driver[2:])
    assert finish(p) == 1 and closed(p) == {driver: "ACTUAL_DISPATCH"}


def test_the_end_of_a_shift_ends_the_recommendation(p):
    plan(p, ask=forecast((1, 0)))
    p.sql("update shifts set duty_status = 'OFFLINE', offline_at = clock_timestamp()")
    assert finish(p) == 1 and set(closed(p).values()) == {"SHIFT_CLOSED"}


# 공급과 동시성

def test_when_every_arrival_time_is_unknown_open_recommendations_are_left_alone(p):
    plan(p)
    with pytest.raises(PlanningError, match="ETA_UNKNOWN"):
        plan(p, eta=estimate(status="ERROR"))
    assert {o[2] for o in offers(p)} == {"OFFERED"} and p.count("planning_runs") == 1


def test_a_car_dispatched_while_planning_is_replaced_by_another(p):
    fast = {"V1": 100, "V2": 200, "V3": 300}

    async def eta(pickup, cars, depart_at, *, deadline=None):
        if not p.count("trips"):
            trip(p, "V1")  # 스냅샷을 읽은 뒤 가장 가까운 차가 배차됐다
        return [{"driver_id": c["driver_id"], "vehicle_id": c["vehicle_id"], "status": "OK", "duration_seconds": fast[c["vehicle_id"]], "distance_meters": 1} for c in cars]
    plan(p, ask=forecast((1, 0)), eta=eta)
    assert [o[0] for o in offers(p)] == ["D-V2"]


def test_a_car_recommended_at_another_venue_is_not_asked_here(p):
    p.add("event_venues", event_venue_id="VENUE-2", name="다른 행사장")
    plan(p, ask=forecast((1, 0)))
    first = offers(p)[0][0]
    p.sql("set session_replication_role = replica")
    p.sql("update zone_recommendations set event_venue_id = 'VENUE-2'")
    p.sql("set session_replication_role = origin")
    plan(p)
    assert len(offers(p)) == 3 and [o[0] for o in offers(p)].count(first) == 1


def test_two_workers_planning_at_once_never_book_a_car_twice(p):
    async def both():
        all_read = asyncio.Barrier(4)  # 늦게 시작한 회차가 먼저 저장된 계획을 읽으면 다음 세대로 정상 저장된다
        jobs = [cycle.run(connect_to(p), "VENUE-1", [ORIGIN], forecast(before=all_read.wait), estimate(), walk=walk) for _ in range(4)]
        return await asyncio.gather(*jobs, return_exceptions=True)
    results = asyncio.run(both())
    assert sum(isinstance(r, tuple) for r in results) == 1
    assert {str(r) for r in results if not isinstance(r, tuple)} == {"STALE_PLAN"} and len(offers(p)) == 2


def test_a_car_waiting_at_the_site_needs_no_recommendation(p):
    p.sql("update dispatch_presence set phase = 'WAITING', zone_id = 'A', arrived_at = recorded_at where shift_id = 'S-V1'")
    p.sql("delete from planning_places where place_id = 'B'")
    plan(p, ask=forecast((2, 0)))
    assert len(offers(p)) == 1 and p.sql("select sum(secured_count) from planning_targets") == [(1,)]


def test_a_site_whose_policy_changed_is_not_used_until_approved_again(p):
    p.sql("update dispatch_pickup_policy set revision = 2 where zone_id = 'A'")
    assert {s["candidate_id"] for s in plan(p)[0]["rows"][0]["selected"]} == {"B"}


# 실제 호출의 인계와 재동의

def waiting(p, call="C-1042", ready="13:15:00", mode="SOLO"):
    p.sql("update calls set status = 'REQUESTED', mode = %s where call_id = %s", mode, call)
    p.sql("update calls set wait_limit_at = '2026-12-24T13:40:00Z' where call_id = %s", call)
    p.sql("update call_conditions set ready_at = %s where call_id = %s", p.at(ready), call)


def read_ledger(p):
    async def go(conn):
        return await calls.read_ledger(conn, "VENUE-1", p.at("13:15:00"), {ORIGIN: (127.0731, 37.5154)}, await site_map.read_places(conn, "VENUE-1"))
    return run(p, go)


@pytest.mark.parametrize("ready, slot", [("13:04:00", 0), ("13:19:59", 0), ("13:20:00", 1), ("13:24:59", 1), ("13:25:00", None)])
def test_a_waiting_call_is_handed_over_in_its_slot(p, ready, slot):
    waiting(p, ready=ready)
    found = read_ledger(p)
    assert [(c["call"], c["origin"], c["slot"], c["status"], c["hold_state"]) for c in found] == (
        [] if slot is None else [("C-1042", 0, slot, "WAITING", "HELD")])


def promise(p, site="A", version=1, call="C-1042"):
    waiting(p, call)
    keep(p, call, site, version)


def keep(p, call, site, version=1):
    """승객이 지금 있는 그대로의 지점에 동의했다."""
    async def key(conn):
        return site_map.place_key(site_map.find(await site_map.read_places(conn, "VENUE-1"), site))
    p.add("planning_call_holds", call_id=call, event_venue_id="VENUE-1", slot_at=p.at("13:15:00"), candidate_id=site, place_key=run(p, key), version=version,
          status="HELD", control_version=1, updated_at=p.at("13:00:00"))


def hold(p):
    return p.sql("select candidate_id, alternative_id, version, status from planning_call_holds")[0]


def answer(p, version, decision, call="C-1042"):
    return run(p, lambda c: calls.answer(c, call, version, decision))


def test_a_promise_at_a_closed_site_is_asked_and_moved_only_after_consent(p):
    promise(p)
    control(p, "A")
    apply_controls(p)
    plan(p)
    assert hold(p) == ("A", "B", 1, "RECONSENT_REQUIRED")
    plan(p)
    assert hold(p) == ("A", "B", 1, "RECONSENT_REQUIRED")  # 다시 계산해도 같은 질문이다
    answer(p, 1, "ACCEPT")
    assert hold(p) == ("B", None, 2, "HELD") and read_ledger(p)[0]["hold"] == "B"
    with pytest.raises(PlanningError, match="STALE"):
        answer(p, 1, "ACCEPT")


def test_the_alternative_is_checked_again_when_the_passenger_answers(p):
    promise(p)
    control(p, "A")
    apply_controls(p)
    plan(p)
    control(p, "B")
    with pytest.raises(PlanningError, match="CLOSED"):
        answer(p, 1, "ACCEPT")
    assert hold(p) == ("A", "B", 1, "RECONSENT_REQUIRED")
    answer(p, 1, "DECLINE")
    assert hold(p)[3] == "PAUSED" and read_ledger(p)[0]["hold_state"] == "PAUSED"


def test_a_new_alternative_gets_a_new_version(p):
    promise(p)
    control(p, "A")
    apply_controls(p)
    plan(p)
    control(p, "B")
    apply_controls(p)
    plan(p)
    assert hold(p) == ("A", None, 2, "RECONSENT_REQUIRED")
    with pytest.raises(PlanningError, match="STALE"):
        answer(p, 1, "ACCEPT")


def test_a_promise_is_restored_when_its_site_reopens(p):
    promise(p)
    control(p, "A")
    apply_controls(p)
    plan(p)
    p.sql("update zone_controls set status = 'ENDED'")
    apply_controls(p)
    plan(p)
    assert hold(p) == ("A", None, 2, "HELD")


def test_a_confirmed_call_is_not_asked_here(p):
    promise(p)
    control(p, "A")
    apply_controls(p)
    plan(p)
    p.sql("update calls set status = 'CONFIRMED' where call_id = 'C-1042'")
    with pytest.raises(PlanningError, match="CALL_ENDED"):
        answer(p, 1, "ACCEPT")


@pytest.mark.parametrize("window, now, is_stopped", [
    ([None, None], "13:04:02", True), (["13:20:00", None], "13:04:02", False), (["13:19:59", "13:30:00"], "13:04:02", True), ([None, "13:04:02"], "13:04:02", False),
    (["13:22:00", "13:23:00"], "13:22:00", True), (["13:22:00", "13:23:00"], "13:21:59", False), (["13:22:00", "13:23:00"], "13:23:00", False)])
def test_a_control_is_looked_at_until_the_slot_ends_and_afterwards_only_now(p, window, now, is_stopped):
    assert controls.is_stopped([[v and p.z(v) for v in window]], p.at("13:20:00"), p.at(now)) is is_stopped


def test_a_spot_is_allowed_only_where_a_new_one_could_be_chosen():
    segment = {"length_m": 100, "bay_m": 8, "bays": 2, "margin_m": 6, "blocked_m": [[40, 50]]}
    assert [m for m in range(0, 101) if curb.is_allowed(segment, m)] == [15, 20, 25, 30, 60, 65, 70, 75, 80, 85]
