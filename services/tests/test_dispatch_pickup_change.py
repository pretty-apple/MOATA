import asyncio
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_dispatch_customer_api import alternatives, another_zone, ask, client, post  # noqa: F401
from test_dispatch_driver_api import call, reply
from test_dispatch_pipeline import connect, to_asked, w  # noqa: F401
from test_dispatch_store import dsn  # noqa: F401

from dispatch import pickup_change
from matching import proposals
from matching import repository as matching
from matching import router as matching_api
from notifications.events import make_notices

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


@pytest.fixture
def ride(client, w, connect, monkeypatch):  # noqa: F811
    monkeypatch.setattr(proposals, "db", SimpleNamespace(connection=connect))
    client.app.include_router(matching_api.router)
    to_asked(w, connect)
    trip = reply(client, w)["trip_id"]
    another_zone(w, monkeypatch)
    return SimpleNamespace(trip=trip, w=w, version=w.j["request"]["route_cost_version"], connect=connect, client=client)


def close_zone(ride, starts="0 minutes"):
    zone = ride.w.one("select b.zone_id from trips t join reservations r on r.proposal_id = t.final_proposal_id join bays b using (bay_id)")
    operator = ride.w.add("operators", auth_subject=str(uuid.uuid4()), password_hash="x", display_name="운영자", role="ADMIN")
    ride.w.sql("insert into zone_controls (zone_id, operator_id, starts_at, ends_at, reason, status)"
               " values (%s, %s, clock_timestamp() + %s::interval, null, '행사 통제', 'ACTIVE')", zone, operator, starts)


def sweep(ride):
    asyncio.run(pickup_change.sweep(ride.connect, ride.version))


def changes(ride, columns="status, close_reason"):
    return ride.w.sql(f"select {columns} from proposals where kind = 'CHANGE' order by proposal_id")


def proposed(ride):
    close_zone(ride)
    sweep(ride)
    return ride.w.sql("select proposal_id, version from proposals where kind = 'CHANGE' and status = 'HELD'")[0]


def answer(ride, person, proposal, decision="ACCEPTED", status=200, error=None, version=1, key=None):
    return post(ride.client, ride.w, person, f"/dispatch-proposals/{proposal}/responses", {"version": version, "decision": decision}, status, error, key)


def drive(ride, proposal, decision="ACCEPTED", status=200, error=None, version=1):
    return call(ride.client, ride.w, "POST", f"/dispatch-proposals/{proposal}/responses", status, error,
                json={"version": version, "attempt_no": 1, "decision": decision}, key=uuid.uuid4())


def make_dearer(ride):
    ride.w.sql("update offer_parties set pooled_est = 1 where call_id = 'C-1042'")


def held_bays(ride):
    return ride.w.sql("select p.kind, r.status from reservations r join proposals p using (proposal_id) order by p.kind")


def test_nothing_is_proposed_without_a_control(ride):
    sweep(ride)
    assert changes(ride) == [] and held_bays(ride) == [("INITIAL", "RESERVED")]


def test_one_control_makes_one_change_that_keeps_the_ride(ride):
    before = ride.w.one("select final_proposal_id from trips")
    proposed(ride)
    sweep(ride)
    assert changes(ride, "status, prior_proposal_id, target_trip_id") == [("HELD", before, ride.trip)]
    assert held_bays(ride) == [("CHANGE", "HELD"), ("INITIAL", "RESERVED")]
    assert ride.w.one("select final_proposal_id from trips") == before
    sent = ride.w.sql("select entity_kind, count(*) from outbox where event_type = 'pickup.change_proposed' group by 1 order by 1")
    assert sent == [("CALL", 2), ("SHIFT", 1)]


def test_reading_shows_the_change_and_changes_nothing(ride):
    proposal, _ = proposed(ride)
    before = held_bays(ride), ride.w.count("outbox"), ride.w.one("select expires_at from proposals where kind = 'CHANGE'")
    shown = alternatives(ride.client, ride.w)
    [found] = shown["alternatives"]
    assert shown["change_reason"] == "ZONE_CLOSED" and shown["current"]["is_closed"]
    assert (found["proposal_id"], found["version"], found["walk_seconds"]) == (proposal, 1, 240)
    assert found["before"]["estimate_krw"] == ride.w.one("select o.pooled_est from offer_parties o join trips t on t.final_proposal_id = o.proposal_id"
                                                         " where o.call_id = 'C-1042'") and found["before"]["pickup_at"] and not found["is_all_answered"]
    assert found["pickup"]["pickup_zone_id"] != ride.w.one(
        "select b.zone_id from trips t join reservations r on r.proposal_id = t.final_proposal_id join bays b using (bay_id)")
    assert found["party_fare_estimate_krw"] <= found["party_fare_cap_krw"] and found["wait_seconds"] >= 0
    assert "C-1043" not in str(shown) and not shown["is_changed"] and not found["is_representative"]
    assert alternatives(ride.client, ride.w, "P2")["alternatives"][0]["is_representative"]
    ask(ride.client, ride.w, "P1", "GET", f"/dispatch-proposals/{proposal}", 404, "PROPOSAL_NOT_FOUND")
    assigned = ask(ride.client, ride.w, "P1", "GET", "/calls/C-1042/dispatch")
    assert (assigned["dispatch_status"], assigned["proposal"]["status"]) == ("ASSIGNED", "CONFIRMED")
    assert (held_bays(ride), ride.w.count("outbox"), ride.w.one("select expires_at from proposals where kind = 'CHANGE'")) == before


def test_the_new_pickup_leaves_time_to_answer_and_walk(ride):
    proposed(ride)
    pickup, until, asked = ride.w.sql("select p.pickup_at, p.expires_at, q.requested_at from proposals p join driver_requests q using (proposal_id)"
                                      " where p.kind = 'CHANGE'")[0]
    assert until <= asked + pickup_change.REPLY and pickup - until >= timedelta(seconds=240)


def test_a_pickup_too_soon_to_walk_to_is_not_saved(ride, monkeypatch):
    find = pickup_change._find_places

    async def late(*args):
        places = await find(*args)
        monkeypatch.setattr(pickup_change, "REPLY", pickup_change.REPLY + timedelta(minutes=10))
        return [{**p, "valid_until": p["valid_until"] + timedelta(hours=1)} for p in places]
    monkeypatch.setattr(pickup_change, "_find_places", late)
    close_zone(ride)
    sweep(ride)
    assert changes(ride) == [] and held_bays(ride) == [("INITIAL", "RESERVED")]


def test_only_the_party_that_loses_out_is_asked(ride):
    make_dearer(ride)
    proposal, _ = proposed(ride)
    worse, same = (alternatives(ride.client, ride.w, p, c)["alternatives"][0] for p, c in (("P1", "C-1042"), ("P3", "C-1043")))
    assert (worse["is_consent_required"], worse["consent_reasons"], bool(worse["respond_by"])) == (True, ["FARE_INCREASED"], True)
    assert (same["is_consent_required"], same["consent_reasons"], same["respond_by"]) == (False, [], None)
    answer(ride, "P3", proposal, status=409, error="CONSENT_NOT_REQUIRED")


@pytest.mark.parametrize("order", [("rep", "driver"), ("driver", "rep")])
def test_the_order_of_answers_does_not_matter(ride, order):
    make_dearer(ride)
    proposal, _ = proposed(ride)
    ride.w.sql("update proposals set route_plan = jsonb_set(route_plan, '{change,reasons,C-1043}', '[]') where kind = 'CHANGE'")
    say = {"rep": lambda: answer(ride, "P2", proposal), "driver": lambda: drive(ride, proposal)}
    first, last = say[order[0]](), say[order[1]]()
    assert first["result"] == {"rep": "WAITING_DRIVER", "driver": "WAITING_CONSENT"}[order[0]] and last["result"] == "CONFIRMED"
    assert changes(ride) == [("CONFIRMED", None)] and held_bays(ride) == [("CHANGE", "RESERVED"), ("INITIAL", "RELEASED")]
    assert say[order[0]]()["result"] == "CONFIRMED"


def test_answers_at_the_same_moment_end_in_one_state(ride):
    make_dearer(ride)
    proposal, _ = proposed(ride)
    ride.w.sql("update proposals set route_plan = jsonb_set(route_plan, '{change,reasons,C-1043}', '[]') where kind = 'CHANGE'")
    with ThreadPoolExecutor() as pool:
        jobs = [pool.submit(answer, ride, "P2", proposal), pool.submit(drive, ride, proposal), pool.submit(sweep, ride), pool.submit(sweep, ride)]
        results = {job.result()["result"] for job in jobs[:2]}
        [job.result() for job in jobs[2:]]
    assert "CONFIRMED" in results and results <= {"CONFIRMED", "WAITING_CONSENT", "WAITING_DRIVER"}
    assert changes(ride) == [("CONFIRMED", None)]


def test_two_workers_make_one_change(ride):
    close_zone(ride)
    with ThreadPoolExecutor() as pool:
        [job.result() for job in [pool.submit(sweep, ride) for _ in range(3)]]
    assert len(changes(ride)) == 1 and held_bays(ride) == [("CHANGE", "HELD"), ("INITIAL", "RESERVED")]


def test_a_decision_is_kept_once(ride):
    make_dearer(ride)
    proposal, _ = proposed(ride)
    key = uuid.uuid4()
    first = answer(ride, "P2", proposal, key=key)
    assert answer(ride, "P2", proposal, key=key) == first
    answer(ride, "P2", proposal, "DECLINED", 409, "PROPOSAL_ALREADY_RESPONDED")
    assert ride.w.count("dispatch_events", "proposal_id = %s and kind = 'REP_ACCEPTED'", proposal) == 1


def test_a_late_repeat_does_not_look_ready(ride):
    make_dearer(ride)
    proposal, _ = proposed(ride)
    answer(ride, "P2", proposal)
    drive(ride, proposal, "DECLINED")
    assert answer(ride, "P2", proposal)["result"] == "CLOSED"


def test_a_repeat_after_the_time_is_up_keeps_the_confirmation(ride):
    make_dearer(ride)
    proposal, _ = proposed(ride)
    ride.w.sql("update proposals set route_plan = jsonb_set(route_plan, '{change,reasons,C-1043}', '[]') where kind = 'CHANGE'")
    answer(ride, "P2", proposal)
    assert drive(ride, proposal)["result"] == "CONFIRMED"
    ride.w.sql("update proposals set expires_at = clock_timestamp() where proposal_id = %s", proposal)
    assert (answer(ride, "P2", proposal)["result"], drive(ride, proposal)["result"]) == ("CONFIRMED", "CONFIRMED")


def test_a_place_that_closes_while_asking_is_withdrawn(ride):
    proposal, _ = proposed(ride)
    ride.w.sql("update bays set status = 'CLOSED' where bay_id = (select bay_id from reservations where proposal_id = %s)", proposal)
    drive(ride, proposal, status=409, error="PROPOSAL_ALREADY_CLOSED")
    sweep(ride)
    assert changes(ride) == [("CLOSED", "RECHECK_FAILED")]


def test_an_expired_hold_is_not_a_free_bay(ride):
    proposal, _ = proposed(ride)
    bay = ride.w.one("select bay_id from reservations where proposal_id = %s", proposal)
    ride.w.sql("delete from driver_requests where proposal_id = %s", proposal)
    ride.w.sql("update proposals set kind = 'INITIAL', prior_proposal_id = null, target_trip_id = null where proposal_id = %s", proposal)
    ride.w.sql("update reservations set expires_at = clock_timestamp() where proposal_id = %s", proposal)
    ride.w.sql("update bays set status = 'CLOSED' where bay_id <> %s and zone_id = (select zone_id from bays where bay_id = %s)", bay, bay)
    spare = ride.w.add("bays", zone_id=ride.w.one("select zone_id from bays where bay_id = %s", bay), bay_no="99", status="OPEN")
    sweep(ride)
    assert ride.w.sql("select r.bay_id from reservations r join proposals p using (proposal_id) where p.kind = 'CHANGE'") == [(spare,)]


def test_a_longer_control_does_not_ask_again(ride):
    proposal, _ = proposed(ride)
    drive(ride, proposal, "DECLINED")
    ride.w.sql("update zone_controls set ends_at = clock_timestamp() + interval '5 hours'")
    sweep(ride)
    assert len(changes(ride)) == 1


def test_a_job_without_candidates_is_left_alone(ride):
    ride.w.sql("update dispatch_jobs set result_body = null, selection_body = null, received_at = null")
    close_zone(ride)
    asyncio.run(ride_refresh(ride))
    assert changes(ride) == []


async def ride_refresh(ride):
    async with ride.connect() as conn, conn.transaction():
        await pickup_change._refresh(conn, ride.trip, ride.version)


def test_a_refused_change_does_not_split_the_pair(ride):
    make_dearer(ride)
    proposal, _ = proposed(ride)
    answer(ride, "P2", proposal, "DECLINED")

    async def pairs():
        async with ride.connect() as conn:
            return await matching.excluded_pairs(conn, ["C-1042", "C-1043"])
    assert asyncio.run(pairs()) == []


def test_who_may_answer(ride):
    make_dearer(ride)
    proposal, _ = proposed(ride)
    answer(ride, "P1", proposal, status=403, error="NOT_REPRESENTATIVE")
    answer(ride, "P2", proposal, status=409, error="VERSION_CONFLICT", version=2)
    drive(ride, proposal, status=409, error="PROPOSAL_VERSION_CONFLICT", version=2)
    ride.w.sql("update driver_requests set driver_id = null, vehicle_id = null, decision = 'DECLINED' where proposal_id = %s", proposal)
    drive(ride, proposal, status=403, error="NOT_REQUESTED_DRIVER")
    assert ride.w.count("offer_parties", "proposal_id = %s and decision is not null", proposal) == 0


@pytest.mark.parametrize("who, reason", [("rep", "REP_REJECTED"), ("driver", "NO_DRIVER")])
def test_a_refusal_releases_only_the_new_bay(ride, who, reason):
    make_dearer(ride)
    proposal, _ = proposed(ride)
    if who == "rep":
        assert answer(ride, "P2", proposal, "DECLINED")["result"] == "DECLINED"
        drive(ride, proposal, status=409, error="PROPOSAL_ALREADY_CLOSED")
    else:
        assert drive(ride, proposal, "DECLINED")["result"] == "DECLINED"
        answer(ride, "P2", proposal, status=409, error="PROPOSAL_CLOSED")
    assert changes(ride) == [("CLOSED", reason)]
    if who == "driver":  # 이 기사의 배정은 끝나고 승객은 다시 기다린다
        assert held_bays(ride) == [("CHANGE", "RELEASED"), ("INITIAL", "RELEASED")]
        assert ride.w.one("select status from trips") == "CANCELED"
        sweep(ride)
        assert len(changes(ride)) == 1
        return
    assert held_bays(ride) == [("CHANGE", "RELEASED"), ("INITIAL", "RESERVED")]
    assert ride.w.one("select status from trips") == "ASSIGNED"
    sweep(ride)
    assert len(changes(ride)) == 1 and alternatives(ride.client, ride.w)["alternatives"] == []


@pytest.mark.parametrize("answered, reason", [((), "REP_TIMEOUT"), (("rep",), "NO_DRIVER")])
def test_time_runs_out(ride, answered, reason):
    make_dearer(ride)
    proposal, _ = proposed(ride)
    ride.w.sql("update proposals set route_plan = jsonb_set(route_plan, '{change,reasons,C-1043}', '[]') where kind = 'CHANGE'")
    if "rep" in answered:
        answer(ride, "P2", proposal)
    if "driver" in answered:
        drive(ride, proposal)
    ride.w.sql("update proposals set expires_at = clock_timestamp() where proposal_id = %s", proposal)
    if not answered:
        answer(ride, "P2", proposal, status=409, error="PROPOSAL_EXPIRED")
        drive(ride, proposal, status=410, error="PROPOSAL_EXPIRED")
    assert alternatives(ride.client, ride.w)["alternatives"] == []
    sweep(ride)
    kept = "RELEASED" if reason == "NO_DRIVER" else "RESERVED"
    assert changes(ride) == [("CLOSED", reason)] and held_bays(ride) == [("CHANGE", "RELEASED"), ("INITIAL", kept)]


def test_a_lifted_control_withdraws_the_change(ride):
    proposal, _ = proposed(ride)
    ride.w.sql("update zone_controls set status = 'CANCELED'")
    drive(ride, proposal, status=409, error="PROPOSAL_ALREADY_CLOSED")
    sweep(ride)
    assert changes(ride) == [("CLOSED", "RECHECK_FAILED")]


def test_another_control_makes_its_own_change(ride):
    proposed(ride)
    ride.w.sql("update zone_controls set status = 'CANCELED'")
    close_zone(ride)
    sweep(ride)
    sweep(ride)
    assert changes(ride) != [] and sorted(changes(ride)) == [("CLOSED", "RECHECK_FAILED"), ("HELD", None)]


def test_a_canceled_party_ends_the_change(ride):
    proposal, _ = proposed(ride)
    fee = ask(ride.client, ride.w, "P2", "GET", "/calls/C-1042/cancellation-estimate")["fee_krw"]
    post(ride.client, ride.w, "P2", "/calls/C-1042/cancellations", {"reason": "CHANGE_OF_PLAN", "trip_id": ride.trip, "confirmed_fee_krw": fee})
    drive(ride, proposal, status=409, error="PROPOSAL_ALREADY_CLOSED")
    sweep(ride)
    assert changes(ride) == [("CLOSED", "CALL_CANCELED")]


def test_a_ride_someone_boarded_is_left_alone(ride):
    ride.w.sql("update trip_passengers set status = 'BOARDED' where participant_id = 'P1'")
    close_zone(ride)
    sweep(ride)
    assert changes(ride) == []


def test_without_a_free_place_nothing_is_held(ride):
    ride.w.sql("update zones set status = 'CLOSED' where zone_id <> (select b.zone_id from trips t join reservations r"
               " on r.proposal_id = t.final_proposal_id join bays b using (bay_id))")
    close_zone(ride)
    sweep(ride)
    assert changes(ride) == [] and alternatives(ride.client, ride.w)["alternatives"] == []


def test_the_driver_sees_the_change(ride):
    make_dearer(ride)
    proposal, _ = proposed(ride)
    now = call(ride.client, ride.w, "GET", "/dispatch/current")
    found = now["pickup_change"]
    assert (found["proposal_id"], found["attempt_no"], found["decision"], found["consent"]["waiting_count"] >= 1) == (proposal, 1, None, True)
    assert found["current"]["bay_id"] != found["pickup"]["bay_id"] and now["pending_request"] is None


@pytest.mark.parametrize("ending, told", [(None, (3, 1)), ("DECLINED", (0, 0)), ("EXPIRED", (0, 0))])
def test_only_an_open_change_is_notified(ride, ending, told):
    proposal, _ = proposed(ride)
    if ending == "DECLINED":
        drive(ride, proposal, "DECLINED")
    if ending == "EXPIRED":
        ride.w.sql("update proposals set expires_at = clock_timestamp() where proposal_id = %s", proposal)

    async def notify():
        async with ride.connect() as conn:
            await make_notices(conn, [r[0] for r in ride.w.sql("select outbox_id from outbox where event_type = 'pickup.change_proposed'")])
    asyncio.run(notify())
    assert ride.w.sql("select count(*) filter (where member_id is not null), count(*) filter (where driver_id is not null) from notices") == [told]


def test_a_changed_pickup_is_told_apart(ride):
    proposal, _ = proposed(ride)
    ride.w.sql("update proposals set status = 'CONFIRMED' where proposal_id = %s", proposal)
    ride.w.sql("update trips set final_proposal_id = %s", proposal)
    shown = alternatives(ride.client, ride.w)
    assert shown["is_changed"] and shown["alternatives"] == []


def test_the_stored_quote_is_kept_for_the_switch(ride):
    proposed(ride)
    kept = ride.w.one("select route_plan->'change' from proposals where kind = 'CHANGE'")
    assert ride.w.one("select quote_body->>'candidate_id' from dispatch_quotes where quote_id = %s", kept["quote_id"]) == kept["candidate_id"]
    assert kept["closed_by"]
