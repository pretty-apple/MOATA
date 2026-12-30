"""실제 엔진으로 등록부터 배정·취소까지. 시험값은 J17, 도착 시각 응답, 비용 버전뿐이다."""
import asyncio
import importlib
import os
import time
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.types.json import Jsonb
from conftest import SECRET
from test_dispatch_store import dsn, race, run, w  # noqa: F401

from core.http import ApiError
from dispatch import cancel, group_rematch, pipeline, recovery, supply, views
from dispatch.schemas import CancelIn
from matching import proposals

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
RULE = importlib.import_module("migrations.versions.0015_seoul_fare").RULE
IDS = ["C-1042", "C-1043"]


@pytest.fixture
def connect(w, monkeypatch):  # noqa: F811
    @asynccontextmanager
    async def connection():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            yield conn
    for module in (proposals, cancel):
        monkeypatch.setattr(module, "db", SimpleNamespace(connection=connection))
    monkeypatch.setattr(supply, "source", None)
    monkeypatch.setenv("JWT_SECRET", SECRET)
    w.sql("update fare_policies set fare_rule = %s", Jsonb(RULE))
    pipeline.link_dispatch()

    async def estimate(pickup, candidates, depart_at):
        return [{**c, "pickup_point_id": pickup["pickup_point_id"], "status": "OK", "eta": w.z("13:08:00")} for c in candidates]
    pipeline.configure_eta(estimate, w.j["request"]["route_cost_version"])
    yield connection
    proposals.connect_dispatch(None)


def offer(w, connect):  # noqa: F811
    request = w.j["request"]
    places = {c["call_id"]: c["pickup_candidates"] for c in request["calls"]}
    costs = {"route_cost_version": request["route_cost_version"], "route_costs": request["route_costs"],
             "dropoff_ids": {p["participant_id"]: p["dropoff_id"] for s in request["party_snapshots"] for p in s["participants"]}}
    return asyncio.run(pipeline.offer(connect, request["job_id"], IDS, places, costs))


def agree(w):  # noqa: F811
    for clock, rep in (("13:04:20", "P2"), ("13:04:25", "P3")):
        w.set(clock)
        asyncio.run(proposals.respond(w.member(rep), w.pid(), "ACCEPTED", 1, uuid.uuid4(), "hash"))


def recover(connect):
    return asyncio.run(recovery.run_once(pipeline.recovery_ports(connect)))


def answer(w, connect, decision="ACCEPTED", driver="D-V1", attempt=1, key=None):  # noqa: F811
    body = {"version": 1, "attempt_no": attempt, "decision": decision}
    return asyncio.run(pipeline.driver_respond(connect, driver, w.pid(), body, key or uuid.uuid4(), "hash", time.monotonic()))


def to_asked(w, connect):  # noqa: F811
    done = offer(w, connect)
    assert [r["outcome"] for r in done["data"]["proposals"]] == ["APPLIED"], done
    agree(w)
    recover(connect)
    w.set("13:04:28")  # 요청과 같은 시각의 답은 STALE_ATTEMPT다


def cancel_call(w, **body):  # noqa: F811
    body = CancelIn(reason="CHANGE_OF_PLAN", confirmed_fee_krw=0, **body)
    return asyncio.run(cancel.cancel_call(w.member("P2"), "C-1042", body, uuid.uuid4(), "h"))


def call_status(w):  # noqa: F811
    return w.one("select status from calls where call_id = 'C-1042'")


def both(w, connect, is_cancel_first):  # noqa: F811
    """배차 잠금에 두 요청을 정한 순서로 줄 세운다. (수락 결과, 취소 결과)"""
    to_asked(w, connect)
    body = {"version": 1, "attempt_no": 1, "decision": "ACCEPTED"}
    pid = w.pid()

    def accept(c):
        return pipeline.driver_respond(connect, "D-V1", pid, body, uuid.uuid4(), "h", time.monotonic())

    def leave(c):
        return cancel.cancel_call(w.member("P2"), "C-1042", CancelIn(reason="CHANGE_OF_PLAN", confirmed_fee_krw=0), uuid.uuid4(), "h")
    if is_cancel_first:
        canceled, accepted = race(w, leave, accept)
        return accepted, canceled
    return race(w, accept, leave)


def call_status(w):  # noqa: F811
    return w.one("select status from calls where call_id = 'C-1042'")


def test_cancel_first_makes_no_trip(w, connect):  # noqa: F811
    accepted, canceled = both(w, connect, True)
    assert not isinstance(canceled, Exception), canceled
    error = accepted.error if isinstance(accepted, ApiError) else accepted["error"]
    assert error == "PROPOSAL_CLOSED", accepted
    assert w.count("trips") == 0 and call_status(w) == "CANCELED"
    assert w.count("reservations", "status <> 'RELEASED'") == w.count("dispatch_member_holds") == 0
    assert w.sql("select duty_status from shifts where shift_id = 'S-V1'") == [("ONLINE",)]


def test_accept_first_then_only_a_cancel_of_that_trip(w, connect):  # noqa: F811
    accepted, canceled = both(w, connect, False)
    assert isinstance(canceled, ApiError) and (canceled.status_code, canceled.error) == (409, "CALL_ALREADY_CONFIRMED"), canceled
    assert call_status(w) == "CONFIRMED" and w.count("trips") == 1 and w.count("reservations", "status = 'RESERVED'") == 1
    body = CancelIn(reason="CHANGE_OF_PLAN", confirmed_fee_krw=0, trip_id=accepted["data"]["trip_id"])
    asyncio.run(cancel.cancel_call(w.member("P2"), "C-1042", body, uuid.uuid4(), "h"))
    assert call_status(w) == "CANCELED" and w.count("trips") == 1
    with pytest.raises(views.ViewError):
        asyncio.run(pipeline.assignment(connect, "M-P1", "C-1042"))


@pytest.mark.parametrize("change", ["calls", "places", "costs"])
def test_same_job_id_with_other_input_is_refused(w, connect, change):  # noqa: F811
    offer(w, connect)
    before = w.count("proposals"), w.count("dispatch_quotes"), w.count("dispatch_jobs")
    request = w.j["request"]
    ids = IDS[:1] if change == "calls" else IDS
    places = {c["call_id"]: c["pickup_candidates"] for c in request["calls"]}
    if change == "places":
        places = {**places, "C-1042": []}
    costs = {"route_cost_version": "other" if change == "costs" else request["route_cost_version"], "route_costs": request["route_costs"],
             "dropoff_ids": {p["participant_id"]: p["dropoff_id"] for s in request["party_snapshots"] for p in s["participants"]}}
    done = asyncio.run(pipeline.offer(connect, request["job_id"], ids, places, costs))
    assert done["error"] == "JOB_ID_REUSED"
    assert (w.count("proposals"), w.count("dispatch_quotes"), w.count("dispatch_jobs")) == before


def test_no_eta_function_no_offer(w, connect):  # noqa: F811
    pipeline.configure_eta(None, w.j["request"]["route_cost_version"])
    assert offer(w, connect)["error"] == "ROUTE_COST_UNKNOWN" and w.count("dispatch_jobs") == 0


def test_from_waiting_calls_to_the_assignment(w, connect):  # noqa: F811
    to_asked(w, connect)
    shown = asyncio.run(pipeline.driver_current(connect, "D-V1"))["pending_request"]
    assert shown["can_respond"] and shown["passenger_count"] == 3
    key = uuid.uuid4()
    first, again = answer(w, connect, key=key), answer(w, connect, key=key)
    assert first == again and first["data"]["proposal_status"] == "CONFIRMED", first
    assert w.count("trips") == 1 and w.count("driver_requests") == 1
    assert asyncio.run(pipeline.driver_current(connect, "D-V1"))["trip"]["trip_id"] == first["data"]["trip_id"]
    assert asyncio.run(pipeline.assignment(connect, "M-P1", "C-1042"))["trip_id"] == first["data"]["trip_id"]


def test_offer_and_recovery_do_not_repeat(w, connect):  # noqa: F811
    offer(w, connect)
    again = offer(w, connect)
    assert [r["outcome"] for r in again["data"]["proposals"]] == ["REPLAY"]
    assert w.count("proposals") == 1
    agree(w)
    recover(connect)
    recover(connect)
    assert w.count("driver_requests") == 1


def test_decline_moves_to_the_next_driver(w, connect):  # noqa: F811
    w.driver("V2", zone="B", phase="WAITING", arrived="13:01:00")
    to_asked(w, connect)
    first = w.one("select driver_id from driver_requests")
    answer(w, connect, "DECLINED", driver=first)
    recover(connect)
    second = w.one("select driver_id from driver_requests where attempt_no = 2")
    assert second != first
    assert asyncio.run(pipeline.driver_current(connect, first))["pending_request"] is None


def test_timeout_moves_on_or_releases(w, connect):  # noqa: F811
    to_asked(w, connect)
    w.set("13:06:00")
    recover(connect)
    assert w.count("dispatch_member_holds") == 0 and w.count("trips") == 0


@pytest.mark.parametrize("last", ["decline", "timeout"])
def test_third_miss_releases_the_hold(w, connect, last):  # noqa: F811
    for car, arrived in (("V2", "13:01:00"), ("V4", "13:02:00")):
        w.driver(car, zone="B", phase="WAITING", arrived=arrived)
    to_asked(w, connect)
    for car in ("V1", "V2", "V4"):  # 위치가 30초를 넘기면 다음 차로 뽑히지 않는다
        w.seen(car, "13:04:25")
    for attempt, clock in ((1, "13:04:31"), (2, "13:04:34"), (3, "13:04:37")):
        driver = w.one("select driver_id from driver_requests where attempt_no = %s", attempt)
        if attempt < 3 or last == "decline":
            answer(w, connect, "DECLINED", driver=driver, attempt=attempt)
        else:
            w.set("13:04:47")
        recover(connect)
        if attempt < 3:
            w.set(clock)
    recover(connect)
    assert w.count("driver_requests") == 3 and w.count("dispatch_member_holds") == 0
    assert w.count("reservations", "status <> 'RELEASED'") == 0
    assert w.one("select close_reason from proposals") == "NO_DRIVER"


def test_accepting_asks_only_about_this_offer_and_driver(w, connect):  # noqa: F811
    to_asked(w, connect)
    w.driver("V2", zone="B", phase="NEARBY", seen="13:04:25")
    asked = []

    async def estimate(pickup, candidates, depart_at):
        asked.append((pickup["pickup_point_id"], [c["vehicle_id"] for c in candidates]))
        return [{**c, "pickup_point_id": pickup["pickup_point_id"], "status": "OK", "eta": w.z("13:08:00")} for c in candidates]
    pipeline.configure_eta(estimate, w.j["request"]["route_cost_version"])
    # 지점에서 기다리는 차는 묻지 않으므로 이동 중으로 바꿔 둔다
    w.sql("update dispatch_presence set phase = 'NEARBY', zone_id = null, arrived_at = null, recorded_at = %s, received_at = %s"
          " where shift_id = 'S-V1'", w.at("13:04:28"), w.at("13:04:28"))
    assert answer(w, connect)["data"]["proposal_status"] == "CONFIRMED"
    assert asked == [("POINT-01", ["V1"])]


def test_a_pair_the_driver_canceled_gets_another_car(w, connect):  # noqa: F811
    """등록 회차 → 두 대표의 새 동의 → 기존 인계와 기사 요청 → 두 번째 운행. 회차를 되풀이해도 한 번씩만 남는다."""
    w.driver("V2", zone="B", phase="WAITING", arrived="13:01:00")
    to_asked(w, connect)
    first = w.one("select driver_id from driver_requests")
    trip = answer(w, connect, driver=first)["data"]["trip_id"]
    order = "select array_agg(s->>'stop_id' order by (s->>'sequence')::int) from dispatch_context x join dispatch_jobs j using (job_id)" \
            " cross join lateral jsonb_array_elements(j.result_body->'candidates') c" \
            " cross join lateral jsonb_array_elements(c->'route_plan'->'stops') s" \
            " where c->>'candidate_id' = x.candidate_id and x.proposal_id = %s"
    old = w.pid()
    version = w.one("select state_version from shifts where driver_id = %s", first)
    asyncio.run(cancel.cancel_by_driver(first, trip, SimpleNamespace(state_version=version, reason="ETC", detail=None), uuid.uuid4(), "h"))
    other = "V2" if first == "D-V1" else "V1"
    w.seen(other, "13:04:25")

    request = w.j["request"]
    places = {c["call_id"]: c["pickup_candidates"] for c in request["calls"]}
    costs = {"route_cost_version": request["route_cost_version"], "route_costs": request["route_costs"],
             "dropoff_ids": {p["participant_id"]: p["dropoff_id"] for s in request["party_snapshots"] for p in s["participants"]}}

    async def pool(ids):
        return ids, places, costs, 30
    for _ in range(2):
        asyncio.run(group_rematch.run_kept(connect, pool))
        resumed, _ = asyncio.run(pipeline.resume(connect, request["route_cost_version"]))
        assert w.count("proposals") == 2 and w.count("dispatch_jobs") == 2, resumed
    new = w.one("select proposal_id from proposals where proposal_id <> %s", old)
    assert w.one(order, new) == w.one(order, old)
    assert w.one("select bool_and(n.cap <= o.cap) from offer_parties n join offer_parties o using (call_id)"
                 " where n.proposal_id = %s and o.proposal_id = %s", new, old)

    for rep in ("P2", "P3"):
        asyncio.run(proposals.respond(w.member(rep), new, "ACCEPTED", 1, uuid.uuid4(), "h"))
    recover(connect)
    recover(connect)
    assert w.sql("select driver_id from driver_requests where proposal_id = %s", new) == [(f"D-{other}",)]
    w.set("13:04:30")  # 요청과 같은 시각의 답은 STALE_ATTEMPT다
    body = {"version": 1, "attempt_no": 1, "decision": "ACCEPTED"}
    done = asyncio.run(pipeline.driver_respond(connect, f"D-{other}", new, body, uuid.uuid4(), "h", time.monotonic()))
    assert done["data"] and done["data"]["proposal_status"] == "CONFIRMED", done
    assert w.count("trips") == 2 and w.count("trips", "status = 'ASSIGNED'") == 1
    assert asyncio.run(group_rematch.run_kept(connect, pool))[0] == {}
