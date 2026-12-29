"""탐색 시점에 든 단독 예약을 예약 버전마다 작업 한 건으로 남긴다. 후보·견적·기사 요청은 하지 않는다."""
import asyncio
import contextlib
import os
from dataclasses import replace
from datetime import timedelta
from itertools import count

import psycopg
import pytest
from test_dispatch_store import dsn, race, run, w  # noqa: F401
from test_fare_estimates import road, rule  # noqa: F401
from test_reservations import NOON, VIA, at, book, cancel, edit, me  # noqa: F401

from core.db import db
from dispatch import reservation_eligibility as eligibility
from dispatch import reservation_registration as subject
from dispatch.reservation_registration import Window, advance, register, release_expired

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
CALL, JOB = "C-RSV", "rsv-C-RSV-v1"


def reserve(w, taxi="MEDIUM", headcount=2, via=None, mode="SOLO"):
    """13:00에 신청한 13:12 예약. 탐색은 13:02부터고 지금은 13:04:02다."""
    at = w.at("13:12:00")
    w.add("parties", party_id="PA-RSV", party_status="ACTIVE", mode=mode, ready_at=at)
    w.person("P1R", "PA-RSV", 0)
    w.add("calls", call_id=CALL, party_id="PA-RSV", policy_id="FARE-12", origin="SRID=4326;POINT(127.0731 37.5154)", origin_name="잠실종합운동장",
          via=via, mode=mode, requested_at=w.at("13:00:00"), wait_limit_at=at, scheduled_at=at, payment_type="CARD", request_key=CALL)
    w.add("call_conditions", call_id=CALL, ready_at=at, headcount=headcount, taxi_type=taxi, wait_limit=12)


def given(w, version=1, generation=0, at="13:12:00"):
    """#341이 넘기는 window와 basis. 시연 설정은 [T-10분, T)다."""
    at = w.at(at)
    return Window(CALL, version, at - timedelta(minutes=10), at), {"dispatch_generation": generation, "scheduled_at": at}


def do(w, what=None):
    return run(w, lambda conn: register(conn, *(what or given(w))))


def said(done):
    return done["outcome"], done["error"]


def owner(w):
    return w.one("select dispatch_job_id from calls where call_id = %s", CALL)


def body(w):
    return w.one("select request_body from dispatch_jobs where job_id = %s", JOB)


@pytest.mark.parametrize("taxi", ["MEDIUM", "DELUXE"])
def test_reservation_becomes_one_job_that_keeps_its_conditions(w, taxi):
    reserve(w, taxi)
    assert said(do(w)) == ("APPLIED", None)
    assert owner(w) == JOB
    saved = body(w)
    assert saved["deadline"] == w.z("13:12:00")
    [call], [party] = saved["calls"], saved["party_snapshots"]
    assert (call["call_id"], call["version"], call["pickup_candidates"]) == (CALL, 1, [])
    assert (party["mode"], party["taxi_type"], party["headcount"], party["ready_at"]) == ("SOLO", taxi, 2, w.z("13:12:00"))
    assert saved["reservation"]["scheduled_at"] == w.z("13:12:00")
    text = str(saved)
    assert "127." not in text and "M-P1R" not in text
    assert w.count("proposals") == w.count("reservations") == w.count("dispatch_quotes") == 0


def test_places_are_fixed_with_the_job(w):
    reserve(w)
    do(w)
    first = body(w)["reservation"]["places"]
    w.sql("update calls set dispatch_job_id = null where call_id = %s", CALL)
    w.sql("update calls set via = 'SRID=4326;POINT(127.06 37.51)', version = 2 where call_id = %s", CALL)
    assert said(do(w, given(w, version=2, generation=1))) == ("APPLIED", None)
    assert w.one("select request_body from dispatch_jobs where job_id = 'rsv-C-RSV-v2'")["reservation"]["places"] != first


def test_running_again_resumes_the_same_job(w):
    reserve(w)
    do(w)
    w.set("13:10:00")
    done = do(w)
    assert said(done) == ("REPLAY", None) and done["data"]["job_id"] == JOB
    assert w.count("dispatch_jobs") == 1


def test_two_workers_register_once(w):
    reserve(w)
    found = race(w, lambda c: register(c, *given(w)), lambda c: register(c, *given(w)))
    assert sorted(done["outcome"] for done in found) == ["APPLIED", "REPLAY"]
    assert w.count("dispatch_jobs") == 1


def test_released_job_of_the_same_version_is_not_made_again(w):
    reserve(w)
    do(w)
    w.sql("update calls set dispatch_job_id = null where call_id = %s", CALL)
    assert said(do(w)) == ("REJECTED", "ALREADY_REGISTERED")
    assert owner(w) is None


@pytest.mark.parametrize("clock, expected", [
    ("13:01:59", "SEARCH_NOT_OPEN"), ("13:02:00", None), ("13:11:59", None), ("13:12:00", "WAIT_EXPIRED")])
def test_search_window_is_half_open(w, clock, expected):
    reserve(w)
    w.set(clock)
    assert do(w)["error"] == expected


@pytest.mark.parametrize("opens, closes", [("13:03:00", "13:12:00"), ("13:00:00", "13:12:00"), ("13:02:00", "13:11:00"), ("13:02:00", "13:20:00")])
def test_window_other_than_the_last_ten_minutes_is_refused(w, opens, closes):
    reserve(w)
    window, basis = given(w)
    assert said(do(w, (replace(window, opens_at=w.at(opens), closes_at=w.at(closes)), basis))) == ("REJECTED", "STALE_WINDOW")


@pytest.mark.parametrize("basis", [{"dispatch_generation": 1}, {"scheduled_at": None}])
def test_judgment_of_another_generation_or_time_is_refused(w, basis):
    reserve(w)
    window, judged = given(w)
    assert said(do(w, (window, judged | basis))) == ("REJECTED", "CALL_CHANGED")


@pytest.mark.parametrize("change", [
    "update calls set wait_limit_at = wait_limit_at - interval '1 minute'",
    "update calls set wait_limit_at = wait_limit_at + interval '1 minute'",
    "update call_conditions set wait_limit = 11",
])
def test_stored_wait_limit_that_does_not_follow_from_the_times_is_refused(w, change):
    reserve(w)
    w.sql(change)
    assert said(do(w)) == ("REJECTED", "LIMIT_MISMATCH")


def floored(w):
    """13:00:20에 신청한 13:10:40 예약. 분 내림으로 저장한 대기 한도는 13:10:20이다."""
    reserve(w)
    w.sql("update calls set requested_at = %s, wait_limit_at = %s, scheduled_at = %s where call_id = %s",
          w.at("13:00:20"), w.at("13:10:20"), w.at("13:10:40"), CALL)
    w.sql("update call_conditions set ready_at = %s, wait_limit = 10 where call_id = %s", w.at("13:10:40"), CALL)
    return given(w, at="13:10:40")


@pytest.mark.parametrize("clock", ["13:10:20", "13:10:39"])
def test_floored_wait_limit_does_not_end_the_reservation_early(w, clock):
    what = floored(w)
    w.set(clock)
    assert said(do(w, what)) == ("APPLIED", None)
    assert body(w)["deadline"] == w.z("13:10:40")
    assert said(do(w, what)) == ("REPLAY", None)
    assert run(w, release_expired) == 0 and owner(w) == JOB


@pytest.mark.parametrize("meanwhile, reason", [
    ("update calls set dispatch_generation = dispatch_generation + 1", "CALL_CHANGED"),
    ("update calls set version = version + 1", "CALL_CHANGED"),
    ("update calls set status = 'CANCELED'", "CALL_CHANGED"),
    ("update fake.clock set at = at + interval '8 minutes'", "WAIT_EXPIRED"),
])
def test_change_just_before_saving_rolls_the_job_back(w, monkeypatch, meanwhile, reason):
    reserve(w)
    build = subject._request

    async def late(conn, *args):
        request = await build(conn, *args)
        await conn.execute(meanwhile)
        return request

    monkeypatch.setattr(subject, "_request", late)
    assert said(do(w)) == ("REJECTED", reason)
    assert w.count("dispatch_jobs") == 0 and owner(w) is None


@pytest.mark.parametrize("change", [
    "update calls set dispatch_generation = dispatch_generation + 1",
    "update calls set version = version + 1",
    "update calls set scheduled_at = scheduled_at + interval '1 minute'",
])
def test_job_whose_call_moved_is_neither_resumed_nor_released(w, change):
    reserve(w)
    do(w)
    w.sql(change)
    assert said(do(w)) == ("REJECTED", "CALL_CHANGED")
    w.set("13:13:00")
    assert run(w, release_expired) == 0 and owner(w) == JOB


@pytest.mark.parametrize("change, reason", [
    ("update calls set version = 2", "CALL_CHANGED"),
    ("update calls set status = 'CANCELED'", "CALL_CHANGED"),
    ("update calls set scheduled_at = null", "NOT_RESERVATION"),
    ("update parties set party_status = 'CANCELED' where party_id = 'PA-RSV'", "DATA_MISSING"),
    ("update party_members set dropoff = null where participant_id = 'P1R'", "DATA_MISSING"),
    ("update members set status = 'SUSPENDED' where member_id = 'M-P1R'", "DATA_MISSING"),
    ("update call_conditions set wait_limit = null where call_id = 'C-RSV'", "DATA_MISSING"),
])
def test_anything_that_moved_first_makes_no_job(w, change, reason):
    reserve(w)
    w.sql(change)
    assert said(do(w)) == ("REJECTED", reason)
    assert w.count("dispatch_jobs") == 0


@pytest.mark.parametrize("kind", [{"taxi": "LARGE"}, {"mode": "EXTERNAL_POOL"}])
def test_other_kinds_of_call_are_left_alone(w, kind):
    reserve(w, **kind)
    assert said(do(w))[0] == "REJECTED" and w.count("dispatch_jobs") == 0


def test_call_owned_by_another_job_is_not_taken(w):
    reserve(w)
    w.add("dispatch_jobs", job_id="J-other", request_body="{}", basis="{}")
    w.sql("update calls set dispatch_job_id = 'J-other' where call_id = %s", CALL)
    assert said(do(w)) == ("REJECTED", "CALL_OWNED")


def test_expired_job_lets_go_so_the_reservation_can_end(w):
    reserve(w)
    do(w)
    w.set("13:11:59")
    assert run(w, release_expired) == 0 and owner(w) == JOB
    w.set("13:12:00")
    assert said(do(w)) == ("REJECTED", "JOB_EXPIRED")
    assert run(w, release_expired) == 1 and owner(w) is None
    assert run(w, release_expired) == 0
    assert w.one("select status from calls where call_id = %s", CALL) == "REQUESTED"  # 종료는 #337이 한다


@pytest.mark.parametrize("status", ["DRIVER_PENDING", "CONFIRMED"])
def test_job_with_a_proposal_is_not_released(w, status):
    reserve(w)
    do(w)
    w.add("proposals", proposal_id="prop-r", pickup_at=w.at("13:12:00"), expires_at=w.at("13:13:00"), status=status, route_plan="{}", entrance="동문")
    w.add("offer_parties", proposal_id="prop-r", call_id=CALL, solo_est=1, pooled_est=1, detour=0, wait=0)
    w.set("13:13:00")
    assert run(w, release_expired) == 0 and owner(w) == JOB


def closed_offer(w):
    w.add("proposals", proposal_id="prop-r", pickup_at=w.at("13:12:00"), expires_at=w.at("13:13:00"), status="CLOSED", route_plan="{}", entrance="동문")
    w.add("offer_parties", proposal_id="prop-r", call_id=CALL, solo_est=1, pooled_est=1, detour=0, wait=0)


@pytest.mark.parametrize("record", ["accepted", "trip"])
def test_acceptance_or_ride_under_a_closed_proposal_keeps_the_job(w, record):
    reserve(w)
    do(w)
    closed_offer(w)
    if record == "accepted":
        w.add("driver_requests", proposal_id="prop-r", attempt_no=1, shift_id="S-V1", driver_id="D-V1", vehicle_id="V1",
              requested_at=w.at("13:05:00"), expires_at=w.at("13:05:15"), closed_at=w.at("13:05:10"), close_reason="ACCEPTED",
              decision="ACCEPTED", replied_at=w.at("13:05:10"))
    else:
        trip = w.add("trips", shift_id="S-V1", final_proposal_id="prop-r", plate_shown="서울 V1")
        w.add("trip_parties", trip_id=trip, accepted_proposal_id="prop-r", call_id=CALL, pin_ref="pin")
    w.set("13:13:00")
    assert run(w, release_expired) == 0 and owner(w) == JOB


@pytest.mark.parametrize("record", ["accepted", "trip", "open"])
def test_contradicting_record_blocks_both_new_and_resumed_work(w, record):
    reserve(w)
    do(w)
    closed_offer(w)
    if record == "open":
        w.sql("update proposals set status = 'DRIVER_PENDING' where proposal_id = 'prop-r'")
    elif record == "accepted":
        w.add("driver_requests", proposal_id="prop-r", attempt_no=1, shift_id="S-V1", driver_id="D-V1", vehicle_id="V1",
              requested_at=w.at("13:05:00"), expires_at=w.at("13:05:15"), closed_at=w.at("13:05:10"), close_reason="ACCEPTED",
              decision="ACCEPTED", replied_at=w.at("13:05:10"))
    else:
        trip = w.add("trips", shift_id="S-V1", final_proposal_id="prop-r", plate_shown="서울 V1")
        w.add("trip_parties", trip_id=trip, accepted_proposal_id="prop-r", call_id=CALL, pin_ref="pin")
    assert said(do(w)) == ("REJECTED", "STATE_MISMATCH")
    w.sql("update calls set dispatch_job_id = null, version = 2 where call_id = %s", CALL)
    assert said(do(w, given(w, version=2, generation=1))) == ("REJECTED", "STATE_MISMATCH")
    assert w.count("dispatch_jobs") == 1


def test_fraction_of_a_second_is_not_cut_off_the_scheduled_time(w):
    reserve(w)
    at = w.at("13:12:00") + timedelta(milliseconds=500)
    w.sql("update calls set wait_limit_at = %s, scheduled_at = %s where call_id = %s", w.at("13:12:00"), at, CALL)
    what = Window(CALL, 1, at - timedelta(minutes=10), at), {"dispatch_generation": 0, "scheduled_at": at}
    do(w, what)
    w.sql("update fake.clock set at = %s", at - timedelta(milliseconds=300))
    assert said(do(w, what)) == ("REPLAY", None)
    assert run(w, release_expired) == 0 and owner(w) == JOB
    w.sql("update fake.clock set at = %s", at)
    assert said(do(w, what)) == ("REJECTED", "JOB_EXPIRED")
    assert run(w, release_expired) == 1


def test_result_of_the_real_judgment_is_registered_as_is(w):
    reserve(w)
    at = w.at("13:12:00")
    stored = {"call_id": CALL, "version": 1, "dispatch_generation": 0, "status": "REQUESTED", "mode": "SOLO", "taxi_type": "MEDIUM",
              "scheduled_at": at, "dispatch_job_id": None, "active_proposal_id": None, "has_hold": False, "has_assignment": False}
    policy = {"call_id": CALL, "version": 1, "dispatch_generation": 0, "opens_at": at - timedelta(minutes=10), "closes_at": at}
    judged = eligibility.judge(stored, policy, w.at("13:04:02"))
    assert judged.state == "OPEN"
    assert said(do(w, (judged.window, judged.basis))) == ("APPLIED", None)


def tick(w):
    """워커 한 주기. 새 연결로 도므로 재시작과 같다."""
    @contextlib.asynccontextmanager
    async def connect():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            yield conn
    return run(w, lambda _: advance(connect))[0]


def test_worker_registers_once_and_resumes_after_restart(w):
    reserve(w)
    assert said(tick(w)[CALL]) == ("APPLIED", None)
    assert said(tick(w)[CALL]) == ("REPLAY", None)
    assert w.count("dispatch_jobs") == 1 and owner(w) == JOB


@pytest.mark.parametrize("clock", ["13:01:59", "13:12:00"])
def test_worker_leaves_reservations_outside_the_search_window(w, clock):
    reserve(w)
    w.set(clock)
    assert CALL not in tick(w) and w.count("dispatch_jobs") == 0


def test_worker_releases_the_expired_job(w):
    reserve(w)
    tick(w)
    w.set("13:12:00")
    assert tick(w) == {} and owner(w) is None


def test_worker_reports_why_a_reservation_was_not_taken(w):
    reserve(w, taxi="LARGE")
    assert tick(w)[CALL] == {"outcome": "SKIPPED", "error": "UNSUPPORTED_VEHICLE"}


def test_worker_does_not_retry_a_released_job_of_the_same_version(w):
    reserve(w)
    tick(w)
    w.sql("update calls set dispatch_job_id = null where call_id = %s", CALL)
    assert CALL not in tick(w) and w.count("dispatch_jobs") == 1


def test_interrupted_registration_leaves_nothing_and_the_next_run_registers(w, monkeypatch):
    reserve(w)
    build = subject._request

    async def crash(*args):
        raise RuntimeError("중단")

    monkeypatch.setattr(subject, "_request", crash)
    assert tick(w) == {} and w.count("dispatch_jobs") == 0 and owner(w) is None
    monkeypatch.setattr(subject, "_request", build)
    assert said(tick(w)[CALL]) == ("APPLIED", None)


# 아래는 접수 API가 저장한 값 그대로를 쓴다. api 픽스처라 Redis도 필요하다
phones = count(600000)


@pytest.fixture
def intake(monkeypatch, road):  # noqa: F811
    async def clock(conn):
        return NOON

    monkeypatch.setattr("test_boarding.numbers", phones)
    monkeypatch.setattr("reservations.service.clock", clock)


def shift(api, call_id, by):
    """접수가 정한 시각들을 같은 만큼 옮긴다. 서로의 관계는 저장한 그대로다."""
    api.sql("update calls set requested_at = requested_at - %s, wait_limit_at = wait_limit_at - %s, scheduled_at = scheduled_at - %s"
            " where call_id = %s", by, by, by, call_id)
    api.sql("update call_conditions set ready_at = ready_at - %s where call_id = %s", by, call_id)
    api.sql("update parties set ready_at = ready_at - %s where party_id = (select party_id from calls where call_id = %s)", by, call_id)


def into_window(api, call_id):
    """승차 시각이 5분 뒤가 되게 옮긴다. 되돌릴 때 쓸 차이를 준다."""
    [(by,)] = api.sql("select scheduled_at - (clock_timestamp() + interval '5 minutes') from calls where call_id = %s", call_id)
    shift(api, call_id, by)
    return by


def worker():
    """워커 한 주기."""
    @contextlib.asynccontextmanager
    async def connect():
        async with await psycopg.AsyncConnection.connect(db.conninfo) as conn:
            yield conn
    return asyncio.run(advance(connect, limit=100))[0]


def jobs(api, call_id):
    return [r[0] for r in api.sql("select job_id from dispatch_jobs where job_id like %s order by job_id", f"rsv-{call_id}-v%")]


@pytest.mark.parametrize("taxi", ["MEDIUM", "DELUXE"])
def test_reservation_taken_by_the_api_is_registered_once(api, me, intake, taxi):
    booked = book(api, me, taxi_type=taxi, via=VIA if taxi == "MEDIUM" else None)
    call_id = booked["call_id"]
    into_window(api, call_id)
    assert said(worker()[call_id]) == ("APPLIED", None)
    assert said(worker()[call_id]) == ("REPLAY", None)
    assert jobs(api, call_id) == [f"rsv-{call_id}-v1"]
    [(body,)] = api.sql("select request_body from dispatch_jobs where job_id = %s", f"rsv-{call_id}-v1")
    party, = body["party_snapshots"]
    assert (party["taxi_type"], party["headcount"]) == (taxi, 2)


def test_changed_reservation_gets_a_job_of_its_new_version(api, me, intake):
    booked = book(api, me)
    call_id = booked["call_id"]
    by = into_window(api, call_id)
    worker()
    shift(api, call_id, -by)
    edit(api, me, booked, scheduled_at=at(3), headcount=3)
    into_window(api, call_id)
    assert said(worker()[call_id]) == ("APPLIED", None)
    [(version, job_id)] = api.sql("select version, dispatch_job_id from calls where call_id = %s", call_id)
    assert job_id == f"rsv-{call_id}-v{version}" and len(jobs(api, call_id)) == 2


def test_canceled_reservation_is_not_taken(api, me, intake):
    booked = book(api, me)
    call_id = booked["call_id"]
    into_window(api, call_id)
    cancel(api, me, booked, 0)
    assert call_id not in worker() and jobs(api, call_id) == []
