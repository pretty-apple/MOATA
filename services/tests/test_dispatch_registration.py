import copy
import os
from datetime import timedelta

import pytest
from test_dispatch_store import dsn, run, w  # noqa: F401

from core.http import utc_z
from dispatch import registration
from dispatch import repository as repo
from dispatch.basis import JobBasis

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
IDS = ["C-1042", "C-1043"]


def waiting(open=IDS, kept=()):
    async def groups(conn):
        return {"open": list(open), "kept": [list(pair) for pair in kept]}
    return groups


def register(w, request=None, groups=None, expected=None):
    request = request or w.j["request"]

    async def go(c):
        async with c.transaction():
            calls = await repo.load_calls(c, [x["call_id"] for x in request["calls"]])
        read = expected or {i: (x["version"], x["route_version"], x["dispatch_generation"]) for i, x in calls.items()}
        done = await registration.register_open(c, request, read, groups or waiting(), basis=JobBasis.of(request, calls))
        return done["outcome"], done["error"]
    return run(w, go)


def stored(w):
    return w.count("dispatch_jobs"), w.sql("select call_id, dispatch_job_id, dispatch_generation from calls order by 1")


def test_replay_comes_before_recheck(w):
    assert register(w) == ("APPLIED", None)
    before = stored(w)
    assert register(w, groups=waiting(open=[])) == ("REPLAY", None)
    assert stored(w) == before


@pytest.mark.parametrize("groups", [waiting(open=IDS[:1]), waiting(open=[]), waiting(kept=[IDS])])
def test_group_change_saves_nothing(w, groups):
    before = stored(w)
    assert register(w, groups=groups) == ("REJECTED", "GROUP_CHANGED")
    assert stored(w) == before


def test_expired_request(w):
    request = copy.deepcopy(w.j["request"])
    request["deadline"] = utc_z(w.at("13:04:02") - timedelta(seconds=1))
    assert register(w, request) == ("REJECTED", "JOB_EXPIRED")
    assert stored(w)[0] == 0


def test_deadline_passing_during_the_recheck_saves_nothing(w):
    request = {**copy.deepcopy(w.j["request"]), "deadline": w.z("13:04:05")}

    async def slow(conn):
        w.set("13:04:05")
        return {"open": IDS, "kept": []}
    before = stored(w)
    assert register(w, request, groups=slow) == ("REJECTED", "JOB_EXPIRED")
    assert stored(w) == before


@pytest.mark.parametrize("ids", [[], ["없음"], ["C-1042", "없음"], ["C-1042", "C-1042"]])
def test_prepare_needs_every_call(w, ids):
    with pytest.raises(ValueError):
        run(w, lambda c: registration.prepare(c, "J-x", ids, {}, {}, 5))


def test_live_owner_keeps_the_calls(w):
    assert register(w) == ("APPLIED", None)
    request = {**copy.deepcopy(w.j["request"]), "job_id": "J-other"}
    before = stored(w)
    assert register(w, request) == ("REJECTED", "CALL_OWNED")
    assert stored(w) == before


def test_stale_version_saves_nothing(w):
    before = stored(w)
    assert register(w, expected={i: (99, 1, 0) for i in IDS}) == ("REJECTED", "CALL_CHANGED")
    assert stored(w) == before
