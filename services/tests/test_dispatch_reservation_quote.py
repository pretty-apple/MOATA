"""예약 작업의 견적 뒤 재검사와 확보 저장. 도보·도로·견적·차 도착은 공급 대역이다."""
import os
from datetime import timedelta
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb
from test_dispatch_reservation_inputs import CALL, JOB, reservation
from test_dispatch_solo_inputs import Sources, area
from test_dispatch_store import dsn, race, run, w  # noqa: F401

from dispatch import repository as repo
from dispatch import reservation_quote, service
from dispatch.reservation_quote import hold

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
HELD = ("proposals", "offer_parties", "dispatch_context", "dispatch_member_holds", "reservations")


def prepare(w, taxi="MEDIUM"):
    reservation(w)
    rep = w.one("select participant_id from party_members where party_id = 'PA-R'")
    w.sql("update dispatch_jobs set basis = %s where job_id = %s", Jsonb(run(w, basis)), JOB)
    w.sql("update call_conditions set taxi_type = %s where call_id = %s", taxi, CALL)
    body = w.one("select request_body from dispatch_jobs where job_id = %s", JOB)
    body["party_snapshots"][0]["taxi_type"] = taxi
    w.sql("update dispatch_jobs set request_body = %s where job_id = %s", Jsonb(body), JOB)
    return rep


async def basis(conn):
    async with conn.transaction():
        return repo.basis_of(await repo.load_calls(conn, [CALL]))


def quoter(w, during=None, valid_until="13:07:00", quote_id="q-r1"):
    async def make(asked):
        if during:
            during()
        candidate = asked["candidate"]
        rep = asked["parties"][CALL]["participants"][0]
        fare = {"call_id": CALL, "policy_id": "FARE-12", "solo_estimate_krw": 9000, "pooled_estimate_krw": 9000, "saving_krw": 0,
                "offered_cap_krw": 9000, "shares": [{"participant_id": rep, "estimate_krw": 9000}]}
        return {"quote_id": quote_id, "candidate_id": candidate["candidate_id"], "route_plan_id": candidate["route_plan_id"],
                "route_plan_version": 1, "leg_fares_krw": [9000], "estimated_income_krw": 9000, "valid_until": w.z(valid_until),
                "parties": [fare]}
    return make


def step(w, make, supply, sources=None):
    sources = sources or Sources(w)

    async def go(conn):
        return await hold(conn, JOB, area(w), sources.walks, sources.legs, sources.cost_version, make, supply)
    return go


def do(w, make=None, supply=None, sources=None):
    return run(w, step(w, make or quoter(w), supply or w.supply({("V1", "A"): "13:08:00"}), sources))


def said(done):
    return done["outcome"], done["error"]


def held(w):
    return [w.count(t) for t in HELD], w.sql("select status, dispatch_job_id, dispatch_generation from calls where call_id = %s", CALL)[0]


NOTHING = ([0, 0, 0, 0, 0], ("REQUESTED", JOB, 1))


def test_quoted_reservation_is_held_at_the_scheduled_time(w):
    prepare(w)
    assert said(do(w)) == ("APPLIED", None)
    assert held(w) == ([1, 1, 1, 1, 1], ("PROVISIONAL", None, 2))
    saved = w.one("select snapshot->'calls'->%s from dispatch_context", CALL)
    assert (saved["dispatch_generation"], saved["taxi_type"], saved["scheduled_at"]) == (2, "MEDIUM", w.z("13:12:00"))
    assert w.one("select start_at from reservations") == w.at("13:12:00")


def test_running_again_keeps_one_hold_and_asks_nothing(w):
    prepare(w)
    do(w)
    sources = Sources(w)
    again = do(w, supply=w.supply({}), sources=sources)
    assert again["outcome"] == "REPLAY" and sources.asked_legs == []
    assert held(w)[0] == [1, 1, 1, 1, 1]


def test_two_runs_at_once_hold_once(w):
    prepare(w)
    supply = w.supply({("V1", "A"): "13:08:00"})
    found = race(w, step(w, quoter(w, quote_id="q-a"), supply), step(w, quoter(w, quote_id="q-b"), supply))
    assert sorted(x["outcome"] for x in found) == ["APPLIED", "REPLAY"] and held(w)[0] == [1, 1, 1, 1, 1]


@pytest.mark.parametrize("change, error", [
    ("update calls set version = 2 where call_id = 'C-R'", "CALL_CHANGED"),
    ("update calls set status = 'CANCELED' where call_id = 'C-R'", "NOT_REQUESTED"),
    ("update bays set status = 'CLOSED'", "BAY_TAKEN"),
    ("update zones set status = 'CLOSED'", "ZONE_BLOCKED"),
])
def test_change_while_waiting_for_the_quote_holds_nothing(w, change, error):
    prepare(w)
    assert do(w, quoter(w, during=lambda: w.sql(change)))["error"] == error
    assert held(w)[0] == [0, 0, 0, 0, 0]


@pytest.mark.parametrize("change, error", [
    ("update dispatch_pickup_policy set stop_seconds = stop_seconds + 30, revision = revision + 1", "BASIS_CHANGED"),
    ("update zones set location = 'SRID=4326;POINT(127.08 37.52)'", "BASIS_CHANGED"),
    ("update dispatch_pickup_policy set pickup_point_id = 'POINT-9' || zone_id", "BASIS_CHANGED"),
    ("update zones set status = 'CLOSED'", "ZONE_BLOCKED"), ("update bays set status = 'CLOSED'", "BAY_TAKEN"),
    ("update bays set status = 'CLOSED' && insert into zone_controls (zone_id, operator_id, starts_at, ends_at, reason, status)"
     " select zone_id, '{operator}', timestamptz '2000-01-01', null, '행사 통제', 'ACTIVE' from zones", "ZONE_BLOCKED"),
], ids=["승차 정책", "지점 위치", "지점 교체", "구역 닫힘", "칸 닫힘", "통제와 칸 닫힘"])
def test_a_place_that_changes_after_the_last_route_holds_nothing(w, monkeypatch, change, error):
    """길을 마지막으로 물은 뒤 저장하기 직전에 바뀐 지점을 옛 길과 보행 시간으로 확보하지 않는다."""
    prepare(w)
    secure = reservation_quote.secure

    operator = w.add("operators", auth_subject=str(uuid4()), password_hash="x", display_name="운영자", role="ADMIN")

    async def changed(*args):
        for one in change.format(operator=operator).split(" && "):
            w.sql(one)
        return await secure(*args)
    monkeypatch.setattr(reservation_quote, "secure", changed)
    assert said(do(w)) == ("REJECTED", error)
    assert held(w) == NOTHING


def test_expired_quote_holds_nothing(w):
    prepare(w)
    assert said(do(w, quoter(w, valid_until="13:04:00"))) == ("REJECTED", "REQUOTE")
    assert held(w) == NOTHING


def test_no_car_holds_nothing(w):
    prepare(w)
    assert said(do(w, supply=w.supply({("V1", "A"): "NO_ROUTE"})))[0] in ("REJECTED", "DEFERRED")
    assert held(w) == NOTHING


def test_failure_in_the_middle_of_saving_leaves_nothing(w):
    prepare(w)
    w.sql("create function refuse_hold() returns trigger language plpgsql as $$ begin raise exception 'refused'; end $$")
    w.sql("create trigger refuse_hold before insert on reservations for each row execute function refuse_hold()")
    try:
        with pytest.raises(Exception, match="refused"):
            do(w)
        assert held(w) == NOTHING
    finally:
        w.sql("drop trigger refuse_hold on reservations")
        w.sql("drop function refuse_hold()")


def test_deluxe_is_not_held_with_only_a_medium_car(w):
    prepare(w, "DELUXE")
    assert said(do(w)) == ("REJECTED", "RESELECT_RESOURCE")
    assert held(w) == NOTHING


@pytest.mark.parametrize("fraction", [timedelta(0), timedelta(milliseconds=500)])
def test_held_reservation_is_offered_to_a_driver_and_confirmed_before_the_scheduled_time(w, fraction):
    prepare(w)
    at = w.at("13:12:00") + fraction
    w.sql("update calls set scheduled_at = %s where call_id = %s", at, CALL)
    w.sql("update call_conditions set ready_at = %s where call_id = %s", at, CALL)
    body = w.one("select request_body from dispatch_jobs where job_id = %s", JOB)
    body["deadline"] = body["reservation"]["scheduled_at"] = at.isoformat()
    w.sql("update dispatch_jobs set request_body = %s where job_id = %s", Jsonb(body), JOB)
    pid = do(w)["data"]["proposal_id"]
    supply = w.supply({("V1", "A"): "13:08:00"})
    opened = run(w, lambda c: service.open_attempt(c, pid, 1, 0, supply))
    assert said(opened) == ("APPLIED", None) and w.count("driver_requests") == 1
    reply = {"version": 1, "attempt_no": 1, "decision": "ACCEPTED", "decline_reason": None}
    answered = run(w, lambda c: service.reply_driver(c, "D-V1", pid, reply, uuid4(), "h", supply))
    assert answered["data"]["proposal_status"] == "CONFIRMED"
