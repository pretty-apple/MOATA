"""즉시 단독 호출의 배차 작업 등록. 호출·작업은 실제 DB에 쓰고 도보·도로·비용 버전은 공급 대역이다."""
import asyncio
import copy
import json
import os
from datetime import timedelta

import psycopg
import pytest
from test_dispatch_solo_inputs import CALL, Sources, add_solo, area, proposal
from test_dispatch_store import dsn, run, w  # noqa: F401

from core.http import utc_z
from dispatch import registration, service, solo_inputs
from dispatch import repository as repo

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
REP = f"(select participant_id from party_members where party_id = 'PA-{CALL}')"


def prepare(w, job_id="J-S1", call=CALL, seconds=60, sources=None):
    sources = sources or Sources(w)

    async def step(conn):
        sources.conn = conn
        return await registration.prepare_solo(conn, job_id, call, area=area(w), walks=sources.walks, legs=sources.legs,
                                               cost_version=sources.cost_version, seconds=seconds)
    return run(w, step)


def register(w, ready, version="MAP-2", request=None):
    async def cost_version():
        if version is None:
            raise RuntimeError("비용 버전 공급 장애")
        return version

    async def step(conn):
        done = await registration.register_solo(conn, ready["request"] if request is None else request, ready["expected"], cost_version)
        return done["outcome"], done["error"]
    return run(w, step)


def stored(w):
    return (w.count("dispatch_jobs"),
            w.sql("select status, version, dispatch_generation, dispatch_job_id from calls where call_id = %s", CALL))


def test_ready_call_is_registered_once_as_a_solo_job(w):
    add_solo(w)
    ready = prepare(w)
    rep = w.one(REP)

    assert ready["outcome"] == "READY"
    assert register(w, ready) == ("APPLIED", None)
    assert stored(w) == (1, [("REQUESTED", 1, 1, "J-S1")])
    body = w.one("select request_body from dispatch_jobs where job_id = 'J-S1'")
    assert body == {
        "contract_version": "0.1", "job_id": "J-S1", "as_of": w.z("13:04:02"), "deadline": w.z("13:05:02"),
        "route_cost_version": "MAP-2", "route_costs": ready["found"]["route_costs"], "max_candidates_per_bucket": 3,
        "excluded_combinations": [],
        "calls": [{"call_id": CALL, "version": 1, "party_id": f"PA-{CALL}", "requested_at": w.z("13:04:00"), "wait_limit_at": w.z("13:19:00"),
                   "policy_id": "FARE-12", "party_route_version": 1,
                   "pickup_candidates": [{"pickup_point_id": "POINT-02", "zone_id": "A", "walk_seconds": 0},
                                         {"pickup_point_id": "POINT-01", "zone_id": "B", "walk_seconds": 0}]}],
        "party_snapshots": [{"party_id": f"PA-{CALL}", "rep_id": rep, "route_version": 1, "mode": "SOLO", "taxi_type": "MEDIUM",
                             "headcount": 1, "ready_at": w.z("13:04:00"), "wait_limit_seconds": 900,
                             "participants": [{"participant_id": rep, "invite_seq": 0, "dropoff_id": "STOP-1"}]}]}
    assert "127.0" not in json.dumps(body) and "M-P1" not in json.dumps(body)
    assert w.one("select basis from dispatch_jobs where job_id = 'J-S1'")[CALL].keys() == {"members", "dropoffs"}


def test_same_request_replays_and_another_body_is_refused(w):
    add_solo(w)
    ready = prepare(w)
    assert register(w, ready) == ("APPLIED", None)
    before = stored(w)

    assert register(w, ready, version=None) == ("REPLAY", None)
    changed = {**copy.deepcopy(dict(ready["request"])), "deadline": w.z("13:06:00")}
    assert register(w, ready, request=changed) == ("REJECTED", "JOB_ID_REUSED")
    assert stored(w) == before


@pytest.mark.parametrize("seconds, until, deadline", [(60, "13:10:00", "13:05:02"), (3600, "13:10:00", "13:10:00"),
                                                      (3600, "13:40:00", "13:19:00")])
def test_job_ends_at_the_earliest_limit(w, seconds, until, deadline):
    add_solo(w)
    assert prepare(w, seconds=seconds, sources=Sources(w, until=until))["request"]["deadline"] == w.z(deadline)


@pytest.mark.parametrize("seconds", [0, -1, 1.5, True])
def test_job_needs_a_positive_whole_lifetime(w, seconds):
    add_solo(w)
    with pytest.raises(ValueError):
        prepare(w, seconds=seconds)


@pytest.mark.parametrize("change, outcome, reason", [
    (f"update calls set scheduled_at = requested_at where call_id = '{CALL}'", "EXCLUDED", "RESERVATION"),
    (f"update calls set status = 'CANCELED' where call_id = '{CALL}'", "EXCLUDED", "NOT_REQUESTED"),
    ("update bays set status = 'CLOSED'", "EMPTY", "NO_OPEN_SPACE"),
])
def test_input_that_is_not_ready_makes_no_request(w, change, outcome, reason):
    add_solo(w)
    w.sql(change)
    found = prepare(w)
    assert (found["outcome"], found["reason"]) == (outcome, reason)
    assert "request" not in found and w.count("dispatch_jobs") == 0


def test_missing_call(w):
    found = prepare(w, call="없음")
    assert (found["outcome"], found["reason"]) == ("EXCLUDED", "NOT_FOUND")


@pytest.mark.parametrize("change, error", [
    (f"update calls set status = 'CANCELED' where call_id = '{CALL}'", "CALL_CHANGED"),
    (f"update calls set version = 2 where call_id = '{CALL}'", "CALL_CHANGED"),
    (f"update parties set route_version = 2 where party_id = 'PA-{CALL}'", "CALL_CHANGED"),
    (f"update calls set dispatch_generation = 2 where call_id = '{CALL}'", "CALL_CHANGED"),
    (f"update calls set scheduled_at = requested_at where call_id = '{CALL}'", "RESERVATION_CALL"),
    (f"update party_members set dropoff = 'SRID=4326;POINT(127.1 37.5)' where party_id = 'PA-{CALL}'", "ROUTE_CHANGED"),
])
def test_change_after_collecting_saves_nothing(w, change, error):
    add_solo(w)
    ready = prepare(w)
    w.sql(change)
    before = stored(w)
    assert register(w, ready) == ("REJECTED", error)
    assert stored(w) == before


@pytest.mark.parametrize("change", [f"update calls set version = 2 where call_id = '{CALL}'",
                                    f"update calls set dispatch_generation = 1 where call_id = '{CALL}'"])
def test_version_change_between_basis_and_collection_makes_no_request(w, monkeypatch, change):
    add_solo(w)
    collect = solo_inputs.collect

    async def changed_first(*args, **kw):
        w.sql(change)
        return await collect(*args, **kw)
    monkeypatch.setattr(solo_inputs, "collect", changed_first)

    found = prepare(w)
    assert (found["outcome"], found["reason"]) == ("CHANGED", "BASIS_CHANGED")
    assert "request" not in found


def test_live_proposal_keeps_the_call(w):
    add_solo(w)
    ready = prepare(w)
    proposal(w, "REP_PENDING", CALL)
    before = stored(w)
    assert register(w, ready) == ("REJECTED", "CALL_OWNED")
    assert stored(w) == before


def test_second_job_for_a_registered_call_is_refused(w):
    add_solo(w)
    first, second = prepare(w, "J-S1"), prepare(w, "J-S2")
    assert register(w, first) == ("APPLIED", None)
    before = stored(w)
    assert register(w, second) == ("REJECTED", "CALL_OWNED")
    assert stored(w) == before


@pytest.mark.parametrize("version, error", [("MAP-3", "COST_VERSION_MISMATCH"), (None, "COST_VERSION_MISMATCH")])
def test_cost_version_must_still_hold(w, version, error):
    add_solo(w)
    ready = prepare(w)
    before = stored(w)
    assert register(w, ready, version=version) == ("REJECTED", error)
    assert stored(w) == before


@pytest.mark.parametrize("now, expected", [("13:05:01", ("APPLIED", None)), ("13:05:02", ("REJECTED", "JOB_EXPIRED"))])
def test_deadline_is_exclusive(w, now, expected):
    add_solo(w)
    ready = prepare(w)
    w.set(now)
    assert register(w, ready) == expected
    assert w.count("dispatch_jobs") == (expected[0] == "APPLIED")


def test_deadline_passing_while_saving_rolls_back(w, monkeypatch):
    add_solo(w)
    ready = prepare(w)
    register_job = service.register_job

    async def slow(*args, **kw):
        done = await register_job(*args, **kw)
        w.set("13:05:02")
        return done
    monkeypatch.setattr(service, "register_job", slow)
    before = stored(w)

    assert register(w, ready) == ("REJECTED", "JOB_EXPIRED")
    assert stored(w) == before


def test_pool_request_is_not_taken_here(w):
    add_solo(w)
    ready = prepare(w)
    request = copy.deepcopy(dict(ready["request"]))
    request["party_snapshots"][0]["mode"] = "EXTERNAL_POOL"
    assert register(w, ready, request=request) == ("REJECTED", "NOT_ALONE")
    assert w.count("dispatch_jobs") == 0


def test_concurrent_registration_keeps_one_job(w):
    add_solo(w)
    first, second = prepare(w, "J-S1"), prepare(w, "J-S2")

    async def cost_version():
        return "MAP-2"

    def step(ready):
        async def go(conn):
            done = await registration.register_solo(conn, ready["request"], ready["expected"], cost_version)
            return done["outcome"]
        return go

    assert sorted(run(w, step(first), step(second))) == ["APPLIED", "REJECTED"]
    assert w.count("dispatch_jobs") == 1
    assert w.one("select dispatch_generation from calls where call_id = %s", CALL) == 1


PARTY = f"party_id = 'PA-{CALL}'"
MOVED = "'SRID=4326;POINT(127.1 37.5)'"


@pytest.mark.parametrize("change, undo", [
    (f"update call_conditions set headcount = 4 where call_id = '{CALL}'", None),
    (f"update call_conditions set ready_at = ready_at - interval '1 second' where call_id = '{CALL}'",
     f"update call_conditions set ready_at = ready_at + interval '1 second' where call_id = '{CALL}'"),
    (f"update party_members set dropoff = {MOVED} where {PARTY}", "restore dropoff"),
    (f"update calls set origin = 'SRID=4326;POINT(127.0732 37.5154)' where call_id = '{CALL}'", "restore origin"),
])
def test_input_collected_from_other_values_makes_no_request(w, monkeypatch, change, undo):
    add_solo(w)
    collect = solo_inputs.collect
    if undo == "restore dropoff":
        undo = f"update party_members set dropoff = '{w.one(f'select dropoff::text from party_members where {PARTY}')}' where {PARTY}"
    elif undo == "restore origin":
        undo = f"update calls set origin = '{w.one(f'select origin::text from calls where call_id = %s', CALL)}' where call_id = '{CALL}'"

    async def changed_while_collecting(*args, **kw):
        w.sql(change)
        found = await collect(*args, **kw)
        if undo:
            w.sql(undo)
        return found
    monkeypatch.setattr(solo_inputs, "collect", changed_while_collecting)

    found = prepare(w)
    assert (found["outcome"], found["reason"]) == ("CHANGED", "BASIS_CHANGED")
    assert "request" not in found


@pytest.mark.parametrize("change", [
    f"update call_conditions set headcount = 4 where call_id = '{CALL}'",
    f"update call_conditions set zone_id = 'A' where call_id = '{CALL}'",
    f"update call_conditions set ready_at = ready_at - interval '1 second' where call_id = '{CALL}'",
    f"update calls set origin = 'SRID=4326;POINT(127.0732 37.5154)' where call_id = '{CALL}'",
    f"update calls set wait_limit_at = wait_limit_at - interval '1 minute' where call_id = '{CALL}'",
])
def test_condition_changed_after_preparing_saves_nothing(w, change):
    add_solo(w)
    ready = prepare(w)
    w.sql(change)
    before = stored(w)
    assert register(w, ready) == ("REJECTED", "CONDITION_CHANGED")
    assert stored(w) == before


def test_copied_request_cannot_be_registered_first(w):
    add_solo(w)
    ready = prepare(w)
    assert register(w, ready, request=copy.deepcopy(dict(ready["request"]))) == ("REJECTED", "JOB_BASIS_REQUIRED")
    assert w.count("dispatch_jobs") == 0


def test_cost_version_is_read_again_after_waiting_for_the_lock(w):
    add_solo(w)
    ready = prepare(w)
    before = stored(w)
    with psycopg.connect(w.dsn) as holder:
        holder.execute("select pg_advisory_xact_lock(2, 1)")
        versions = iter(["MAP-2"])

        async def cost_version():
            version = next(versions, "MAP-3")
            if version == "MAP-2":
                asyncio.get_running_loop().call_later(0.5, holder.commit)
            return version

        async def step(conn):
            done = await registration.register_solo(conn, ready["request"], ready["expected"], cost_version)
            return done["outcome"], done["error"]
        assert run(w, step) == ("REJECTED", "COST_VERSION_MISMATCH")
    assert stored(w) == before


def test_lock_that_stays_busy_saves_nothing(w, monkeypatch):
    add_solo(w)
    ready = prepare(w)

    async def busy(conn):
        return False
    monkeypatch.setattr(repo, "try_lock", busy)
    before = stored(w)
    assert register(w, ready) == ("REJECTED", "DISPATCH_BUSY")
    assert stored(w) == before
