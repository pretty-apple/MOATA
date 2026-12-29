import asyncio
import os
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from test_dispatch_pipeline import agree, connect, offer, w  # noqa: F401
from test_dispatch_store import dsn  # noqa: F401

import worker_dispatch
from core.http import ApiError
from dispatch import group_rematch, matching_port, pipeline, rematch_handoff, reregistration, supply
from dispatch.matching_port import DispatchPort
from fares import quotes
from matching import proposals

NOW = datetime(2026, 12, 24, 13, 4, tzinfo=timezone.utc)
needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def test_process_links_and_restores():
    async def main():
        async with pipeline.process():
            assert isinstance(proposals._port(), DispatchPort) and supply.source is None
    proposals.connect_dispatch(None)
    asyncio.run(main())
    with pytest.raises(ApiError):
        proposals._port()


@needs_db
def test_worker_opens_one_request_and_stops(w, connect):  # noqa: F811
    offer(w, connect)
    agree(w)

    async def estimate(pickup, candidates, depart_at):
        return [{**c, "pickup_point_id": pickup["pickup_point_id"], "status": "OK", "eta": w.z("13:08:00")} for c in candidates]

    async def main():
        stop = asyncio.Event()
        task = asyncio.create_task(worker_dispatch.run(connect, stop, estimate=estimate,
                                                       cost_version=w.j["request"]["route_cost_version"], interval=0.01))
        async with asyncio.timeout(10):
            while not w.count("driver_requests"):
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.1)
            stop.set()
            await task
    asyncio.run(main())
    assert w.count("driver_requests") == 1 and supply.source is None


@pytest.mark.parametrize("failing", [None, "prepare", "running"])
def test_api_lifespan_links_and_always_cleans_up(monkeypatch, failing):
    import api as server
    monkeypatch.setenv("DISPATCH_ENABLED", "1")
    done = []

    async def step(name):
        if name == failing:
            raise RuntimeError(name)
        done.append(name)
    monkeypatch.setattr(server, "db", SimpleNamespace(open=lambda: step("open"), close=lambda: step("close")))
    monkeypatch.setattr(server.navigation, "prepare", lambda: step("prepare"))
    monkeypatch.setattr(server.traffic, "stop", lambda: step("stop"))

    async def main():
        async with server.lifespan(server.app):
            assert isinstance(proposals._port(), DispatchPort)
            await step("running")
    proposals.connect_dispatch(None)
    if failing:
        with pytest.raises(RuntimeError):
            asyncio.run(main())
    else:
        asyncio.run(main())
    assert done[-2:] == ["stop", "close"]
    with pytest.raises(ApiError):
        proposals._port()


@pytest.mark.parametrize("url", [None, "", "ftp://nav", "http://", "http://user:pw@nav", "http://nav/internal", "http://nav?x=1",
                                 "http://nav#a", "http://nav:bad", "http://@nav"])
def test_bad_eta_origin_means_no_source(url):
    async def main():
        async with worker_dispatch.eta_source(url) as estimate:
            return estimate
    assert asyncio.run(main()) is None


def test_eta_client_asks_only_the_internal_path():
    seen = []

    def answer(request):
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://other/"})

    async def main():
        async with worker_dispatch.eta_source("http://nav:8000/", httpx.MockTransport(answer)) as estimate:
            car = {"driver_id": "d", "vehicle_id": "v", "lat": 37.5, "lng": 127.0, "recorded_at": "2026-12-24T13:04:00Z"}
            return await estimate({"pickup_point_id": "P", "lat": 37.5, "lng": 127.0}, [car], NOW)
    assert [r["status"] for r in asyncio.run(main())] == ["ERROR"]
    assert seen == ["http://nav:8000/internal/pickup-etas"]


def resume(connect, version):
    return asyncio.run(pipeline.resume(connect, version))[0]


@pytest.fixture
def version(w):  # noqa: F811
    return w.j["request"]["route_cost_version"]


@needs_db
@pytest.mark.parametrize("module, name", [(matching_port, "find_matches"), (quotes, "make_quote"), (matching_port, "propose")])
def test_resume_from_the_first_missing_step(w, connect, monkeypatch, version, module, name):  # noqa: F811
    async def broken(*args, **kwargs):
        raise ConnectionError

    with monkeypatch.context() as patch:
        patch.setattr(module, name, broken)
        if name == "propose":
            patch.setattr(pipeline, "PROPOSE", broken)
        with pytest.raises(ConnectionError):
            offer(w, connect)
    assert (w.count("dispatch_jobs"), w.count("proposals")) == (1, 0)
    resume(connect, version)
    resume(connect, version)
    assert (w.count("dispatch_jobs"), w.count("proposals"), w.count("dispatch_context")) == (1, 1, 1)


@needs_db
@pytest.mark.parametrize("change", ["version", "cost", "deadline", "reservation"])
def test_resume_skips_a_job_without_valid_grounds(w, connect, monkeypatch, version, change):  # noqa: F811
    async def broken(*args, **kwargs):
        raise ConnectionError

    with monkeypatch.context() as patch:
        patch.setattr(matching_port, "find_matches", broken)
        with pytest.raises(ConnectionError):
            offer(w, connect)
    if change == "version":
        w.sql("update calls set version = version + 1 where call_id = 'C-1042'")
    if change == "deadline":
        w.set("13:05:00")
    if change == "reservation":
        w.sql("update calls set scheduled_at = %s where call_id = 'C-1042'", w.at("13:30:00"))
    assert resume(connect, "other" if change == "cost" else version) == {}
    assert w.count("proposals") == 0


@needs_db
@pytest.mark.parametrize("module, name", [(matching_port, "find_matches"), (quotes, "make_quote")])
def test_resume_leaves_a_call_the_job_no_longer_owns(w, connect, monkeypatch, version, module, name):  # noqa: F811
    async def broken(*args, **kwargs):
        raise ConnectionError

    with monkeypatch.context() as patch:
        patch.setattr(module, name, broken)
        with pytest.raises(ConnectionError):
            offer(w, connect)
    quoted = w.count("dispatch_quotes")
    w.sql("update calls set dispatch_job_id = null, dispatch_generation = dispatch_generation + 1 where call_id = 'C-1042'")
    assert resume(connect, version) == {}
    assert (w.count("dispatch_quotes"), w.count("proposals")) == (quoted, 0)


@needs_db
def test_two_resumes_at_once_keep_one_quote(w, connect, monkeypatch, version):  # noqa: F811
    async def broken(*args, **kwargs):
        raise ConnectionError

    with monkeypatch.context() as patch:
        patch.setattr(quotes, "make_quote", broken)
        with pytest.raises(ConnectionError):
            offer(w, connect)
    before = w.count("dispatch_quotes")
    make_quote, both = quotes.make_quote, asyncio.Barrier(2)

    async def together(conn, basis):
        quote = await make_quote(conn, basis)
        async with asyncio.timeout(10):
            await both.wait()
        return quote
    monkeypatch.setattr(quotes, "make_quote", together)

    async def main():
        await asyncio.gather(pipeline.resume(connect, version), pipeline.resume(connect, version))
    asyncio.run(main())
    assert w.count("dispatch_quotes") == before + 1
    assert w.count("proposals") == w.count("dispatch_context") == 1


def run_worker(connect, is_done, **given):
    async def main():
        stop = asyncio.Event()
        task = asyncio.create_task(worker_dispatch.run(connect, stop, interval=0.01, **given))
        async with asyncio.timeout(30):
            while not is_done():
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.1)
            stop.set()
            await task
    asyncio.run(main())


def test_released_calls_are_registered_only_with_a_pool_supply(monkeypatch):
    released, rematched, kept, resumed = [], [], [], []

    async def run_released(connect, supply, after):
        released.append((supply, after))
        raise ConnectionError  # 한쪽이 실패해도 재탐색 의뢰는 돈다

    async def hand_off(connect, register, after):
        rematched.append((register.func, register.args[1], after))
        return {}, "C-1"

    async def run_kept(connect, supply, after):
        kept.append((supply, after))
        return {}, "T-1"

    async def resume(connect, version, after):
        resumed.append(version)
        return {}, ""
    monkeypatch.setattr(reregistration, "run_released", run_released)
    monkeypatch.setattr(group_rematch, "run_kept", run_kept)
    monkeypatch.setattr(rematch_handoff, "hand_off", hand_off)
    monkeypatch.setattr(pipeline, "resume", resume)

    async def nothing(*args, **kwargs):
        return [], ""
    for name in ("hand_off", "follow_up", "expire"):
        monkeypatch.setattr(worker_dispatch.recovery, name, nothing)
    ticks = iter(range(5))
    run_worker(None, lambda: next(ticks, None) is None, cost_version="MAP-1")
    assert released == rematched == kept == resumed == []

    async def pool(call_ids):
        return None
    run_worker(None, lambda: len(released) > 1 and len(rematched) > 1 and len(kept) > 1 and resumed, cost_version="MAP-1", pool=pool)
    assert released[:2] == [(pool, "")] * 2 and set(resumed) == {"MAP-1"}
    assert kept[:2] == [(pool, ""), (pool, "T-1")]
    assert rematched[:2] == [(reregistration.register_rematch, pool, ""), (reregistration.register_rematch, pool, "C-1")]


@needs_db
def test_declined_calls_are_registered_once_across_worker_restarts(w, connect, version):  # noqa: F811
    offer(w, connect)
    asyncio.run(proposals.respond(w.member("P2"), w.pid(), "DECLINED", 1, uuid.uuid4(), "hash"))
    request = w.j["request"]
    places = {c["call_id"]: c["pickup_candidates"] for c in request["calls"]}
    costs = {"route_cost_version": version, "route_costs": request["route_costs"],
             "dropoff_ids": {p["participant_id"]: p["dropoff_id"] for s in request["party_snapshots"] for p in s["participants"]}}

    async def pool(call_ids):
        return call_ids, places, costs, 30

    def again():
        return w.sql("select job_id from dispatch_jobs where job_id like 'JOB-RE-%%'")
    for _ in range(2):
        run_worker(connect, again, cost_version=version, pool=pool)
    assert len(again()) == 1 and w.count("proposals") == 1  # 방금 거절한 두 호출을 다시 묶지 않는다
