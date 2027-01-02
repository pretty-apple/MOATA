"""저장된 예약 작업에서 입력을 모아 확보 판정에 넣는다. 도보·도로·비용 버전은 공급 대역이다."""
import hashlib
import os
from datetime import datetime, timedelta, timezone

import pytest
from psycopg.types.json import Jsonb
from test_dispatch_solo_inputs import NOTHING_WRITTEN, POINT, Sources, area, control, reserve
from test_dispatch_store import dsn, run, w  # noqa: F401

from dispatch import planning
from dispatch.basis import canonical
from dispatch.reservation_inputs import choose, collect, enter

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
CALL, JOB = "C-R", "rsv-C-R-v1"


def reservation(w, via=None, scheduled="13:12:00"):
    """13:00에 신청한 13:12 예약과 #343이 저장하는 작업. 지금은 13:04:02다."""
    at = w.at(scheduled)
    w.add("parties", party_id="PA-R", party_status="ACTIVE", mode="SOLO", ready_at=at)
    w.person("P1R", "PA-R", 0)
    w.add("calls", call_id=CALL, party_id="PA-R", policy_id="FARE-12", origin=POINT, origin_name="잠실", via=via, mode="SOLO",
          requested_at=w.at("13:00:00"), wait_limit_at=at, scheduled_at=at, payment_type="CARD", request_key=CALL)
    w.add("call_conditions", call_id=CALL, ready_at=at, headcount=1, taxi_type="MEDIUM", wait_limit=12)
    places = dict(zip(("origin", "via", "dropoff"), w.sql(
        "select c.origin::text, c.via::text, m.dropoff::text from calls c join party_members m using (party_id) where c.call_id = %s", CALL)[0]))
    body = {"job_id": JOB, "deadline": at.isoformat(), "calls": [{"call_id": CALL, "version": 1, "party_route_version": 1}],
            "party_snapshots": [{"rep_id": w.one("select participant_id from party_members where party_id = 'PA-R'"),
                                 "headcount": 1, "taxi_type": "MEDIUM"}],
            "reservation": {"scheduled_at": at.isoformat(), "dispatch_generation": 0,
                            "places": hashlib.sha256(canonical(places).encode()).hexdigest()}}
    w.add("dispatch_jobs", job_id=JOB, request_body=Jsonb(body), basis="{}")
    w.sql("update calls set dispatch_job_id = %s, dispatch_generation = 1 where call_id = %s", JOB, CALL)


def ask(w, step=enter, sources=None, job=JOB):
    sources = sources or Sources(w)

    async def go(conn):
        sources.conn = conn
        return await step(conn, job, area(w), sources.walks, sources.legs, sources.cost_version)
    return run(w, go)


def test_stored_reservation_is_read_and_asks_for_a_quote_at_the_scheduled_time(w):
    reservation(w)
    before = [w.count(t) for t in NOTHING_WRITTEN]
    done = ask(w)
    assert (done["action"], done["reason"], done["bay_id"]) == ("ASK_QUOTE", None, "A-2")
    assert done["candidate"]["route_plan"]["pickup_at"] == w.z("13:12:00") and done["candidate"]["seat_count"] == 1
    assert [w.count(t) for t in NOTHING_WRITTEN] == before


@pytest.mark.parametrize("change, outcome", [
    ("update calls set version = 2 where call_id = 'C-R'", ("CHANGED", "CALL_CHANGED")),
    ("update calls set dispatch_generation = 2 where call_id = 'C-R'", ("CHANGED", "CALL_CHANGED")),
    ("update call_conditions set headcount = 2 where call_id = 'C-R'", ("CHANGED", "PARTY_CHANGED")),
    ("update party_members set dropoff = 'SRID=4326;POINT(127.01 37.5)' where party_id = 'PA-R'", ("CHANGED", "ROUTE_CHANGED")),
    ("update calls set dispatch_job_id = null where call_id = 'C-R'", ("EXCLUDED", "STALE_JOB")),
])
def test_anything_that_moved_since_registration_stops_the_reading(w, change, outcome):
    reservation(w)
    w.sql(change)
    found = ask(w, collect)
    assert (found["outcome"], found["reason"]) == outcome


def test_change_while_waiting_for_routes_is_noticed(w):
    reservation(w)
    moved = Sources(w, during=lambda: w.sql("update calls set version = 2 where call_id = 'C-R'"))
    done = ask(w, sources=moved)
    assert (done["action"], done["reason"]) == ("REJECT", "CALL_CHANGED")


def test_missing_supply_is_not_filled_in(w):
    reservation(w)
    sources = Sources(w, version=None)
    found = ask(w, collect, sources)
    assert (found["outcome"], found["reason"]) == ("HOLD", "COST_VERSION_UNKNOWN")
    assert ask(w, sources=sources)["action"] == "WAIT"


def test_no_free_bay_at_the_scheduled_time_waits(w):
    reservation(w)
    control(w, "13:11:00", "13:20:00", zone="A")
    control(w, "13:11:00", "13:20:00", zone="B")
    done = ask(w)
    assert (done["action"], done["should_release"], done["candidate"]) == ("WAIT", False, None)


def test_scheduled_time_releases_without_asking_for_supply(w):
    reservation(w)
    w.set("13:12:00")
    sources = Sources(w)
    done = ask(w, sources=sources)
    assert (done["action"], done["reason"], done["should_release"]) == ("REJECT", "PICKUP_PASSED", True)
    assert sources.asked_legs == []


def test_job_that_is_not_a_reservation_is_refused(w):
    w.add("dispatch_jobs", job_id="J-plain", request_body=Jsonb({}), basis="{}")
    assert ask(w, job="J-plain")["reason"] == "NOT_RESERVATION_JOB"


def test_expired_costs_are_told_apart_from_failed_ones(w):
    reservation(w)

    class Broken(Sources):
        error = planning.CostsUnavailable("STALE")

        async def legs(self, queries, depart_at):
            raise self.error
    sources = Broken(w)
    assert ask(w, sources=sources)["reason"] == "COST_STALE"
    sources.error = planning.CostsUnavailable("SUPPLY_FAILED")
    assert ask(w, sources=sources)["reason"] == "COST_FAILED"


def test_a_stop_longer_than_the_supplied_range_is_not_a_control(w):
    """조회 범위를 정한 뒤 정차 시간이 늘었다. 다음 회차에 새 범위로 다시 본다."""
    reservation(w)
    w.sql("update dispatch_pickup_policy set stop_seconds = 3600")
    assert ask(w)["reason"] == "BASIS_CHANGED"


def test_routes_are_asked_for_the_scheduled_departure(w):
    reservation(w)
    asked = []

    class Departing(Sources):
        async def legs(self, queries, depart_at):
            asked.append(depart_at)
            return await super().legs(queries, depart_at)

    assert ask(w, sources=Departing(w))["action"] == "ASK_QUOTE"
    assert asked == [w.at("13:12:00")]


@pytest.mark.parametrize("ready", ["13:11:00", "13:13:00"])
def test_ready_time_that_left_the_scheduled_time_stops_the_reading(w, ready):
    reservation(w)
    w.sql("update call_conditions set ready_at = %s where call_id = %s", w.at(ready), CALL)
    found = ask(w, collect)
    assert (found["outcome"], found["reason"]) == ("CHANGED", "READY_CHANGED")


AT = datetime(2026, 12, 29, 4, 12, tzinfo=timezone.utc)


def built(at=AT):
    found = {"job_id": JOB, "call_id": CALL, "rep_id": "P1", "expected": [1, 1, 1], "headcount": 1, "route_cost_version": "MAP-2",
             "scheduled_at": at.isoformat(), "dropoff_ids": {"P1": "STOP-1"},
             "route_costs": [{"from": "PT", "to": "STOP-1", "duration_seconds": 600, "distance_m": 3000}],
             "pickups": [{"pickup_point_id": "PT", "zone_id": "Z", "walk_seconds": 0, "stop_seconds": 60, "cutoff_lead_seconds": 0,
                          "bays": [{"bay_id": "B1"}]}]}
    return choose(found, at - timedelta(minutes=5))


@pytest.mark.parametrize("at, shown", [(AT, "2026-12-29T04:12:00Z"), (AT + timedelta(milliseconds=500), "2026-12-29T04:12:00.500000Z")])
def test_returned_times_keep_the_scheduled_time(at, shown):
    candidate, _ = built(at)
    assert candidate["route_plan"]["pickup_at"] == shown and candidate["boarding_window"]["from"] == shown


# 정차는 60초다. 경계는 [T, T+60초)이고 T에 초 아래가 있어도 잘라 읽지 않는다
@pytest.mark.parametrize("scheduled", ["13:12:00", "13:12:00.500"])
@pytest.mark.parametrize("start, end, action", [
    (60, 300, "ASK_QUOTE"), (59.999999, 300, "WAIT"), (-60, 0, "ASK_QUOTE"), (-60, 0.000001, "WAIT"), (None, None, "ASK_QUOTE")])
def test_control_is_compared_with_the_exact_stop_at_the_scheduled_time(w, scheduled, start, end, action):
    reservation(w, scheduled=scheduled)
    at = datetime.fromisoformat(f"2026-12-24T{scheduled}+00:00") + w.shift
    if start is not None:
        for zone in ("A", "B"):
            control(w, "13:30:00", "13:40:00", zone=zone)
        w.sql("update zone_controls set starts_at = %s, ends_at = %s", at + timedelta(seconds=start), at + timedelta(seconds=end))
    done = ask(w)
    assert done["action"] == action
    if action == "ASK_QUOTE":
        assert datetime.fromisoformat(done["candidate"]["route_plan"]["pickup_at"]) == at


@pytest.mark.parametrize("offset, action", [(60, "ASK_QUOTE"), (59.999999, "WAIT")])
def test_occupancy_is_compared_with_the_exact_stop(w, offset, action):
    reservation(w, scheduled="13:12:00.500")
    start = w.at("13:12:00.500") + timedelta(seconds=offset)
    for bay in ("A-2", "B-3"):
        reserve(w, "13:30:00", "13:31:00", bay=bay)
    w.sql("update reservations set start_at = %s, end_at = %s", start, start + timedelta(minutes=1))
    assert ask(w)["action"] == action


@pytest.mark.parametrize("walk, action", [(478, "ASK_QUOTE"), (479, "WAIT")])
def test_walk_must_arrive_by_the_exact_scheduled_time(w, walk, action):
    reservation(w, scheduled="13:12:00.500")  # 지금은 13:04:02다
    assert ask(w, sources=Sources(w, walk=walk))["action"] == action
