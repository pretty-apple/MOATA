"""확보·수락·해제의 대기 마감. 단독 예약은 분 내림으로 저장한 값이 아니라 최신 승차 시각 T에서 닫는다 (#347)."""
import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest
from test_dispatch_store import dsn, run, w  # noqa: F401

from psycopg.types.json import Jsonb

from dispatch import repository as repo
from dispatch.reservation_hold import decide, Facts

ASKED = datetime(2026, 12, 29, 4, 0, 20, tzinfo=timezone.utc)  # 13:00:20 신청
FLOOR, T = ASKED + timedelta(minutes=10), ASKED + timedelta(minutes=10, seconds=20)  # 13:10:20 저장, 13:10:40 승차
PERSON = {"participant_id": "P1", "member_id": "M1", "status": "ACTIVE", "gender": "F", "dropoff_name": "n", "dropoff_address": "a",
          "dropoff": "x", "role": "REPRESENTATIVE", "invite_seq": 0}


def call(**changed):
    return {"call_id": "C1", "mode": "SOLO", "status": "PROVISIONAL", "active_proposal_id": "p1", "version": 1, "policy_id": "F",
            "route_version": 1, "rep_id": "P1", "people": [PERSON], "requested_at": ASKED, "scheduled_at": T, "wait_limit_at": FLOOR,
            "limits": {"wait_limit": 10}} | changed


def change(at, **changed):
    was = {"version": 1, "policy_id": "F", "party_route_version": 1, "rep_id": "P1", "participants": ["P1"],
           "members": repo.members_of(call()), "requested_at": ASKED.isoformat(), "wait_limit": 10, "dropoffs": "달라짐"}
    saved = {"as_of": None, "location": None, "calls": {"C1": was}}
    return asyncio.run(repo.find_change(None, {"proposal_id": "p1", "snapshot": saved, "calls": {"C1": call(**changed)}}, at))


# ROUTE_CHANGED는 마감 검사를 지나 다음 검사에 닿았다는 뜻이다
@pytest.mark.parametrize("at, expected", [(FLOOR, "ROUTE_CHANGED"), (T - timedelta(seconds=1), "ROUTE_CHANGED"), (T, "WAIT_EXPIRED")])
def test_reservation_can_be_accepted_until_just_before_the_scheduled_time(at, expected):
    assert change(at) == expected


@pytest.mark.parametrize("changed", [
    {"scheduled_at": None}, {"mode": "EXTERNAL_POOL"}, {"wait_limit_at": FLOOR - timedelta(minutes=1)}, {"scheduled_at": T + timedelta(minutes=1)}])
def test_other_calls_and_unexplained_limits_still_close_at_the_stored_limit(changed):
    assert change(changed.get("wait_limit_at", FLOOR), **changed) == "WAIT_EXPIRED"


def test_hold_of_a_reservation_is_not_shortened_to_the_floored_limit():
    p = {"proposal_id": "p1", "expires_at": T - timedelta(seconds=5), "secure_by": T, "quote_until": T, "pickup_at": T,
         "calls": {"C1": call()}, "attempts": []}
    asyncio.run(repo.shorten(None, p, FLOOR))
    assert p["expires_at"] == T - timedelta(seconds=5)


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
@pytest.mark.parametrize("clock, expected", [("13:10:39", "REQUESTED"), ("13:10:40", "UNMATCHED")])
def test_released_reservation_stays_requested_until_the_scheduled_time(w, clock, expected):
    w.add("parties", party_id="PA-R", party_status="ACTIVE", mode="SOLO", ready_at=w.at("13:10:40"))
    w.person("P1R", "PA-R", 0)
    w.add("calls", call_id="C-R", party_id="PA-R", policy_id="FARE-12", origin="SRID=4326;POINT(127.0731 37.5154)", origin_name="잠실",
          mode="SOLO", requested_at=w.at("13:00:20"), wait_limit_at=w.at("13:10:20"), scheduled_at=w.at("13:10:40"), payment_type="CARD",
          request_key="C-R")
    w.add("call_conditions", call_id="C-R", ready_at=w.at("13:10:40"), headcount=1, taxi_type="MEDIUM", wait_limit=10)
    w.set(clock)

    async def step(conn):
        async with conn.transaction():
            found = (await repo.load_calls(conn, ["C-R"]))["C-R"]
            return await repo.end_call(conn, found, await repo.clock(conn))

    assert run(w, step) == expected


@pytest.mark.parametrize("limits", [{"wait_limit": 10}, {"wait_limit": 11}, None])
def test_stored_limit_later_than_the_scheduled_time_closes_at_the_scheduled_time(limits):
    late = call(wait_limit_at=ASKED + timedelta(minutes=11), limits=limits)  # 13:11:20 저장, 13:10:40 승차
    assert repo.deadline_of(late) == T
    assert repo.deadline_of(late | {"mode": "EXTERNAL_POOL"}) == late["wait_limit_at"]


def test_late_stored_limit_does_not_allow_acceptance_at_the_scheduled_time():
    assert change(T, wait_limit_at=ASKED + timedelta(minutes=11)) == "WAIT_EXPIRED"


JOB = "rsv-C-R-v1"


def reservation(w):
    """13:10:40 예약과 그 작업. #343이 저장하는 모양 가운데 읽는 값만 둔다."""
    at = w.at("13:10:40")
    w.add("parties", party_id="PA-R", party_status="ACTIVE", mode="SOLO", ready_at=at)
    w.person("P1R", "PA-R", 0)
    body = {"job_id": JOB, "deadline": at.isoformat(), "calls": [{"call_id": "C-R", "version": 1}],
            "party_snapshots": [{"headcount": 1, "taxi_type": "MEDIUM"}],
            "reservation": {"scheduled_at": at.isoformat(), "dispatch_generation": 0}}
    w.add("dispatch_jobs", job_id=JOB, request_body=Jsonb(body), basis="{}")
    w.add("calls", call_id="C-R", party_id="PA-R", policy_id="FARE-12", origin="SRID=4326;POINT(127.0731 37.5154)", origin_name="잠실",
          mode="SOLO", requested_at=w.at("13:00:20"), wait_limit_at=w.at("13:10:20"), scheduled_at=at, payment_type="CARD",
          request_key="C-R", dispatch_job_id=JOB, dispatch_generation=1)
    w.add("call_conditions", call_id="C-R", ready_at=at, headcount=1, taxi_type="MEDIUM", wait_limit=10)


def loaded(w, job_id=JOB):
    async def step(conn):
        async with conn.transaction():
            await repo.lock(conn)
            return await repo.load_reservation(conn, job_id)
    return run(w, step)


def offer(w, status):
    w.add("proposals", proposal_id="prop-r", pickup_at=w.at("13:10:40"), expires_at=w.at("13:10:30"), status=status, route_plan="{}", entrance="동문")
    w.add("offer_parties", proposal_id="prop-r", call_id="C-R", solo_est=1, pooled_est=1, detour=0, wait=0)
    w.sql("update calls set status = 'PROVISIONAL', active_proposal_id = 'prop-r', dispatch_job_id = null, dispatch_generation = 2"
          " where call_id = 'C-R'")


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
def test_stored_job_and_call_feed_the_judgment(w):
    reservation(w)
    fixed, found = loaded(w)
    assert (fixed.scheduled_at, fixed.search_until, fixed.search_from) == (w.at("13:10:40"), w.at("13:10:40"), w.at("13:00:40"))
    assert (found.job_id, found.generation, found.proposal) == (JOB, 1, None)
    facts = Facts(seats=4, has_route=True, cost_valid_until=w.at("13:09:00"), is_zone_open=True, is_bay_free=True)
    candidate = {"calls": [{"call_id": "C-R", "version": 1, "party_route_version": found.route_version}], "seat_count": 1,
                 "route_plan": {"pickup_at": w.z("13:10:40")}}
    assert decide(fixed, found, facts, candidate, None, now=w.at("13:04:02")).action == "ASK_QUOTE"


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
def test_proposal_without_dispatch_context_is_not_taken_as_this_jobs_hold(w):
    reservation(w)
    offer(w, "DRIVER_PENDING")
    _, found = loaded(w)
    assert (found.proposal.job_id, found.proposal.status, found.proposal.has_acceptance) == ("", "DRIVER_PENDING", False)


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
def test_job_that_is_not_a_reservation_is_not_read(w):
    w.add("dispatch_jobs", job_id="J-plain", request_body=Jsonb({}), basis="{}")
    assert loaded(w, "J-plain") is None and loaded(w, "none") is None


def ride(w, proposal_id, **changed):
    trip = w.add("trips", shift_id="S-V1", final_proposal_id=proposal_id, plate_shown="서울 V1", **changed)
    w.add("trip_parties", trip_id=trip, accepted_proposal_id=proposal_id, call_id="C-R", pin_ref="pin")


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
@pytest.mark.parametrize("status", ["DRIVER_PENDING", "CONFIRMED"])
def test_ride_of_an_earlier_proposal_is_not_evidence_for_the_current_one(w, status):
    reservation(w)
    w.add("proposals", proposal_id="prop-a", pickup_at=w.at("13:10:40"), expires_at=w.at("13:05:00"), status="CLOSED", route_plan="{}",
          entrance="동문")
    w.add("offer_parties", proposal_id="prop-a", call_id="C-R", solo_est=1, pooled_est=1, detour=0, wait=0)
    ride(w, "prop-a", status="CANCELED", cancel_reason="DRIVER_CANCELED")
    offer(w, status)
    assert loaded(w)[1].proposal.has_acceptance is False


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
def test_ride_of_the_current_proposal_is_evidence(w):
    reservation(w)
    offer(w, "CONFIRMED")
    ride(w, "prop-r")
    assert loaded(w)[1].proposal.has_acceptance is True


@pytest.mark.parametrize("types, expected", [(("DELUXE",), "DELUXE"), (("MEDIUM", "MEDIUM"), "MEDIUM"), (("MEDIUM", "DELUXE"), None),
                                              ((None,), None)])
def test_need_carries_the_taxi_type_of_its_calls(types, expected):
    calls = {f"C{n}": {"limits": t and {"taxi_type": t}} for n, t in enumerate(types)}
    p = {"proposal_id": "p1", "zone_id": "B", "pickup_at": T, "rep_by": None, "reservation": {"seat_count": 1}, "calls": calls}
    assert repo.need_of(p)["taxi_type"] == expected


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
@pytest.mark.parametrize("taxi", ["MEDIUM", "DELUXE"])
def test_waiting_needs_carry_the_stored_taxi_type(w, taxi):
    reservation(w)
    w.sql("update call_conditions set taxi_type = %s where call_id = 'C-R'", taxi)
    offer(w, "DRIVER_PENDING")
    w.add("dispatch_context", proposal_id="prop-r", job_id=JOB, candidate_id="S-1", zone_id="B", held_at=w.at("13:04:00"),
          secure_by=w.at("13:10:30"), quote_id="q1", quote_until=w.at("13:10:30"), snapshot="{}")
    w.add("reservations", bay_id="B-3", proposal_id="prop-r", start_at=w.at("13:10:40"), end_at=w.at("13:11:40"), seat_count=1,
          status="HELD", expires_at=w.at("13:10:30"))

    async def step(conn):
        return await repo.load_needs(conn, await repo.clock(conn))

    [need] = run(w, step)
    assert (need["proposal_id"], need["taxi_type"]) == ("prop-r", taxi)


FRACTION = T + timedelta(milliseconds=500)  # 13:10:40.500


@pytest.mark.parametrize("at, expected", [(FRACTION - timedelta(milliseconds=300), "ROUTE_CHANGED"), (FRACTION, "WAIT_EXPIRED")])
def test_change_check_closes_at_the_exact_scheduled_time(at, expected):
    assert change(at, scheduled_at=FRACTION) == expected


def test_shorten_keeps_the_fraction_of_the_scheduled_time():
    p = {"proposal_id": "p1", "expires_at": FRACTION, "secure_by": FRACTION, "quote_until": FRACTION, "pickup_at": FRACTION,
         "calls": {"C1": call(scheduled_at=FRACTION)}, "attempts": []}
    asyncio.run(repo.shorten(None, p, FLOOR))
    assert p["expires_at"] == FRACTION and repo.deadline_of(p["calls"]["C1"]) == FRACTION
