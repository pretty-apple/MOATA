"""기사가 승차장 변경을 거절하거나 답하지 않으면 승객의 신청은 남고 다른 차를 찾는다 (#364, RE-06)."""
import asyncio
import os
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import psycopg
import pytest
from test_dispatch_customer_api import client  # noqa: F401
from test_dispatch_driver_api import call
from test_dispatch_pickup_change import answer, drive, make_dearer, proposed, ride, sweep  # noqa: F401
from test_dispatch_pipeline import connect, recover, w  # noqa: F401
from test_dispatch_store import dsn, run  # noqa: F401

from dispatch import cancel, group_rematch, match_state, pickup_change, pipeline, supply
from dispatch import repository as repo
from matching import proposals

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
CALLS = ("C-1042", "C-1043")


def calls(ride, columns="status"):  # noqa: F811
    return ride.w.sql(f"select {columns} from calls order by call_id")


def assert_waiting_again(ride, limits):  # noqa: F811
    """운행은 끝나고 두 호출은 처음의 마감 그대로 다시 기다린다. 남은 점유와 수수료가 없다."""
    w = ride.w  # noqa: F811
    assert calls(ride, "status, wait_limit_at, dispatch_job_id, active_proposal_id") == [("REQUESTED", limit, None, None) for limit, in limits]
    assert w.sql("select status, cancel_reason from trips") == [("CANCELED", "DRIVER_CANCELED")]
    assert w.count("trip_parties", "left_at is null") == 0 and w.count("reservations", "status <> 'RELEASED'") == 0
    assert w.sql("select duty_status, offline_at from shifts where shift_id = 'S-V1'") == [("ONLINE", None)]
    assert w.count("dispatch_events", "kind = 'CALL_RELEASED'") == 2 and w.count("order_shares", "cancel_fee > 0") == 0
    assert sorted((e[1], e[2]) for e in w.events("dispatch.canceled")) == [*(("CALL", i) for i in CALLS), ("SHIFT", "S-V1")]
    assert all(e[4]["call_status"] == "REQUESTED" for e in w.events("dispatch.canceled") if e[1] == "CALL")


def test_a_refusal_returns_the_passengers_to_the_search_once(ride):  # noqa: F811
    limits = calls(ride, "wait_limit_at")
    proposal, _ = proposed(ride)
    key, body = uuid.uuid4(), {"version": 1, "attempt_no": 1, "decision": "DECLINED"}

    def refuse(key):
        return call(ride.client, ride.w, "POST", f"/dispatch-proposals/{proposal}/responses", json=body, key=key)
    first = refuse(key)
    assert (first["result"], first["duty_status"]) == ("DECLINED", "ONLINE")
    assert_waiting_again(ride, limits)
    before = calls(ride, "dispatch_generation, state_version")
    assert refuse(key) == first and refuse(uuid.uuid4())["result"] == "DECLINED"
    sweep(ride)
    assert calls(ride, "dispatch_generation, state_version") == before
    assert_waiting_again(ride, limits)


def expire(ride, proposal):  # noqa: F811
    ride.w.sql("update proposals set expires_at = clock_timestamp() where proposal_id = %s", proposal)


def unanswered(ride):  # noqa: F811
    """대표는 동의했고 기사만 답하지 않은 변경안."""
    make_dearer(ride)
    proposal, _ = proposed(ride)
    ride.w.sql("update proposals set route_plan = jsonb_set(route_plan, '{change,reasons,C-1043}', '[]') where kind = 'CHANGE'")
    answer(ride, "P2", proposal)
    return proposal


def test_a_driver_who_does_not_answer_is_left_out_once(ride):  # noqa: F811
    limits = calls(ride, "wait_limit_at")
    expire(ride, unanswered(ride))

    async def both():
        await asyncio.gather(*(pickup_change.sweep(ride.connect, ride.version) for _ in range(2)))
    asyncio.run(both())
    assert ride.w.sql("select close_reason from proposals where kind = 'CHANGE'") == [("NO_DRIVER",)]
    assert_waiting_again(ride, limits)


@pytest.mark.parametrize("change", [
    "update zone_controls set status = 'CANCELED'",
    "update trip_passengers set status = 'BOARDED', boarded_at = clock_timestamp() where participant_id = 'P3'",
], ids=["통제 해제", "이미 탑승"])
def test_the_ride_is_kept_when_it_can_still_go_on(ride, change):  # noqa: F811
    proposal = unanswered(ride)
    ride.w.sql(change)
    expire(ride, proposal)
    sweep(ride)
    assert ride.w.sql("select status from trips") == [("ASSIGNED",)] and calls(ride) == [("CONFIRMED",)] * 2
    assert ride.w.sql("select p.kind, r.status from reservations r join proposals p using (proposal_id) order by 1") == [("CHANGE", "RELEASED"), ("INITIAL", "RESERVED")]


@pytest.mark.parametrize("is_partly_absent", [False, True], ids=["남은 일행 모두 대기", "남은 일행도 일부 미탑승"])
def test_a_party_that_did_not_show_up_gets_its_benefits_back(ride, monkeypatch, is_partly_absent):  # noqa: F811
    """한 일행이 미탑승으로 끝난 뒤 기사가 답하지 않으면, 남은 일행만 다시 찾고 미탑승 일행의 쿠폰과 포인트는 돌려준다."""
    returned, give_back = [], repo.return_benefits

    async def note(conn, party_id):
        returned.append(party_id)
        await give_back(conn, party_id)
    monkeypatch.setattr(repo, "return_benefits", note)
    proposal = unanswered(ride)
    ride.w.sql("update trip_passengers set status = 'NO_SHOW' where participant_id = 'P3'")
    ride.w.sql("update calls set status = 'NO_SHOW' where call_id = 'C-1043'")
    if is_partly_absent:
        ride.w.sql("update trip_passengers set status = 'NO_SHOW' where participant_id = 'P1'")
    expire(ride, proposal)
    sweep(ride)
    assert calls(ride) == [("REQUESTED",), ("NO_SHOW",)] and ride.w.sql("select status from trips") == [("CANCELED",)]
    assert returned == [ride.w.one("select party_id from calls where call_id = 'C-1043'")]


def test_after_the_first_wait_limit_the_calls_end_free(ride):  # noqa: F811
    proposal, _ = proposed(ride)
    ride.w.sql("update calls set wait_limit_at = clock_timestamp()")
    drive(ride, proposal, "DECLINED")
    assert calls(ride) == [("UNMATCHED",)] * 2 and len(ride.w.events("call.unmatched")) == 2
    assert ride.w.count("order_shares", "cancel_fee > 0") == 0 and ride.w.count("reservations", "status <> 'RELEASED'") == 0


def test_calls_not_matched_again_end_free_at_the_first_wait_limit(ride):  # noqa: F811
    proposal, _ = proposed(ride)
    drive(ride, proposal, "DECLINED")
    ride.w.sql("update calls set wait_limit_at = clock_timestamp()")
    assert run(ride.w, cancel.close_expired_waiting) == 2 and run(ride.w, cancel.close_expired_waiting) == 0
    assert calls(ride) == [("UNMATCHED",)] * 2


@pytest.mark.parametrize("module", ["api", "worker_dispatch"])
def test_each_process_starts_on_its_own(module):
    """먼저 부른 모듈이 없는 새 프로세스에서도 서로 부르는 모듈이 막히지 않는다."""
    done = subprocess.run([sys.executable, "-c", f"import {module}"], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("ends", ["없음", "통제", "대기 마감"])
def test_a_refusal_that_waits_for_a_location_report_is_judged_afterwards(ride, ends):  # noqa: F811
    """위치 보고는 기사 → 근무 순으로 잠근다. 기사를 쥔 사이 거절이 근무를 먼저 쥐면 서로 기다린다. 기다린 뒤의 시각으로 판정한다."""
    proposal, _ = proposed(ride)
    later = ride.w.one("select clock_timestamp() + interval '5 seconds'")
    if ends == "대기 마감":
        ride.w.sql("update calls set wait_limit_at = %s", later)
    body = {"version": 1, "attempt_no": 1, "decision": "DECLINED", "decline_reason": "UNAVAILABLE"}

    async def refuse(conn):
        return await pickup_change.respond_as_driver(conn, "D-V1", proposal, body, uuid.uuid4(), "h")
    with ThreadPoolExecutor(1) as pool, psycopg.connect(ride.w.dsn) as report:
        report.execute("set lock_timeout = '5s'")
        report.execute("select 1 from drivers where driver_id = 'D-V1' for update")
        refused = pool.submit(run, ride.w, refuse)
        for _ in range(200):
            if ride.w.one("select count(*) from pg_stat_activity where datname = current_database() and wait_event_type = 'Lock'"):
                break
            time.sleep(0.05)
        else:
            raise AssertionError("거절이 기사 행을 기다리지 않는다")
        report.execute("select 1 from shifts where shift_id = 'S-V1' for update")
        if ends == "통제":
            ride.w.sql("update zone_controls set status = 'CANCELED'")
        ride.w.sql("update fake.clock set at = %s", later + timedelta(seconds=1))
        report.commit()
        assert refused.result(30)["duty_status"] == ("ASSIGNED" if ends == "통제" else "ONLINE")
    assert calls(ride) == [({"없음": "REQUESTED", "통제": "CONFIRMED", "대기 마감": "UNMATCHED"}[ends],)] * 2


def test_the_refusing_driver_is_not_asked_again(ride):  # noqa: F811
    """통제된 곳이 풀려 거절한 기사가 가장 가까워도 다른 기사에게만 묻는다."""
    w = ride.w  # noqa: F811
    proposal, _ = proposed(ride)
    drive(ride, proposal, "DECLINED")
    w.sql("update zone_controls set status = 'CANCELED'")
    w.sql("update dispatch_presence set zone_id = 'B', phase = 'WAITING', arrived_at = %s where shift_id = 'S-V1'", w.at("13:00:00"))
    w.seen("V1", "13:04:28")
    request = w.j["request"]
    places = {c["call_id"]: c["pickup_candidates"] for c in request["calls"]}
    costs = {"route_cost_version": request["route_cost_version"], "route_costs": request["route_costs"],
             "dropoff_ids": {p["participant_id"]: p["dropoff_id"] for s in request["party_snapshots"] for p in s["participants"]}}

    async def pool(ids):
        return ids, places, costs, 30

    def search():
        asyncio.run(group_rematch.run_kept(ride.connect, pool))
        return asyncio.run(pipeline.resume(ride.connect, ride.version))[0]
    search()
    assert w.count("proposals", "kind = 'INITIAL'") == 1  # 거절한 기사뿐이면 확보하지 않는다

    w.driver("V2", zone="B", phase="WAITING", arrived="13:04:00", seen="13:04:28")
    w.set("13:05:00")  # 태울 차가 없던 작업의 마감 30초가 지나면 새로 찾는다
    for vehicle in ("V1", "V2"):
        w.seen(vehicle, "13:05:00")
    found = search()
    new = w.sql("select proposal_id from proposals where kind = 'INITIAL' and status = 'REP_PENDING'")
    assert len(new) == 1, found

    async def state(conn):  # 그 기사만 닿는 승차장을 먼저 고르지 않게 매칭에도 누가 거절했는지 알린다
        job_id = w.one("select job_id from dispatch_jobs order by received_at desc limit 1")
        return await match_state.load_state(conn, job_id, await supply.load(conn, ["A", "B"]))
    assert {v["vehicle_id"]: v["refused_calls"] for v in run(w, state)["vehicles"]} == {"V1": list(CALLS), "V2": []}
    for rep in ("P2", "P3"):
        asyncio.run(proposals.respond(w.member(rep), new[0][0], "ACCEPTED", 1, uuid.uuid4(), "h"))
    recover(ride.connect)
    assert w.sql("select driver_id from driver_requests where proposal_id = %s", new[0][0]) == [("D-V2",)]
    w.set("13:05:02")
    body = {"version": 1, "attempt_no": 1, "decision": "ACCEPTED"}
    done = asyncio.run(pipeline.driver_respond(ride.connect, "D-V2", new[0][0], body, uuid.uuid4(), "h", time.monotonic()))
    assert done["data"] and done["data"]["proposal_status"] == "CONFIRMED", done
    assert calls(ride) == [("CONFIRMED",)] * 2 and w.count("trips", "status = 'ASSIGNED'") == 1
