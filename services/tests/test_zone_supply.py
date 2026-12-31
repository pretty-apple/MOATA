"""승차장별 배분에 넣을 승차장과 차량을 DB에서 읽고 구간을 고르는지 (#499). J17 시험 세계의 지금은 13:04:02다."""
import os

import pytest
from test_dispatch_store import dsn, run, w  # noqa: F401

from dispatch import repository as repo
from dispatch.zone_allocation import Vehicle, Zone, allocate
from dispatch.zone_supply import load, next_bucket

BUCKET = "2026-12-24T13:10:00Z"
needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def read(w, extra=0, max_count=10):  # noqa: F811
    return run(w, lambda c: load(c, "VENUE-1", BUCKET, max_count, extra))[:2]


def unchecked(w, query, *args):  # noqa: F811
    """제안·운영자까지 만들지 않고 읽는 쪽이 보는 행만 넣는다."""
    w.sql("set session_replication_role = replica")
    w.sql(query, *args)
    w.sql("set session_replication_role = origin")


@pytest.mark.parametrize("computed_at, expected", [
    ("2026-12-24T12:10:00Z", "2026-12-24T12:20:00Z"), ("2026-12-24T12:19:59Z", "2026-12-24T12:20:00Z"),
    ("2026-12-24T12:02:00Z", "2026-12-24T12:10:00Z"), ("2026-12-24T23:50:00Z", "2026-12-25T00:00:00Z")],
    ids=["정각", "9분 59초", "구간 중간", "자정"])
def test_the_bucket_after_the_one_holding_the_forecast_time_is_chosen(computed_at, expected):
    assert next_bucket(computed_at) == expected


@needs_db
def test_waiting_and_arriving_taxis_count_at_their_zone_and_nearby_ones_can_be_sent(w):  # noqa: F811
    w.driver("V2", zone="A", phase="INBOUND")
    w.driver("V3")
    w.add("event_venues", event_venue_id="VENUE-2", name="다른 행사장")
    w.add("zones", zone_id="Z", event_venue_id="VENUE-2", name="Z구역", location="SRID=4326;POINT(127 37.5)", status="OPEN")
    w.driver("V4", zone="Z", phase="WAITING", arrived="13:00:00")
    zones, vehicles = read(w, extra=2)
    assert zones == [Zone("A", 10, False), Zone("B", 10, False)]
    assert sorted(vehicles) == [Vehicle("V1", "B"), Vehicle("V2", "A"), Vehicle("V3", None),
                                Vehicle("extra-1", None), Vehicle("extra-2", None)]


@needs_db
@pytest.mark.parametrize("change", [
    "update shifts set duty_status = 'ASSIGNED'", "update shifts set duty_status = 'ON_TRIP'",
    "update shifts set duty_status = 'OFFLINE', offline_at = clock_timestamp()", "update drivers set approval_status = 'PENDING'",
    "update drivers set status = 'SUSPENDED'", "update vehicles set status = 'INACTIVE'",
    "update registrations set valid_to = clock_timestamp()", "update registrations set taxi_type = 'LARGE'",
    "update dispatch_presence set recorded_at = recorded_at - interval '29 seconds'", "delete from dispatch_presence"],
    ids=["배차됨", "운행 중", "영업 끝", "미승인", "정지 기사", "비활성 차량", "등록 만료", "대형", "31초 전 위치", "위치 없음"])
def test_a_taxi_that_cannot_take_a_request_is_left_out(w, change):  # noqa: F811
    unchecked(w, change)
    assert read(w)[1] == []


@needs_db
def test_the_time_the_supply_was_read_comes_with_it(w):  # noqa: F811
    assert run(w, lambda c: load(c, "VENUE-1", BUCKET, 10, 0))[2] == w.at("13:04:02")


@needs_db
def test_a_location_thirty_seconds_old_is_still_used(w):  # noqa: F811
    w.seen("V1", "13:03:32")
    assert read(w)[1] == [Vehicle("V1", "B")]


@needs_db
@pytest.mark.parametrize("row", [
    "insert into driver_requests (proposal_id, attempt_no, shift_id, driver_id, vehicle_id, requested_at, expires_at)"
    " values ('prop', 1, 'S-V1', 'D-V1', 'V1', clock_timestamp(), clock_timestamp() + interval '15 seconds')",
    "insert into trips (trip_id, shift_id, final_proposal_id, status, plate_shown) values ('trip', 'S-V1', 'prop', 'ASSIGNED', '1234')"],
    ids=["기사 요청 중", "운행 있음"])
def test_a_taxi_already_asked_or_on_a_trip_is_left_out(w, row):  # noqa: F811
    unchecked(w, row)
    assert read(w)[1] == []


@needs_db
def test_a_driver_who_started_again_counts_once(w):  # noqa: F811
    w.sql("update shifts set duty_status = 'OFFLINE', offline_at = clock_timestamp() where shift_id = 'S-V1'")
    w.add("shifts", shift_id="S-V1-again", driver_id="D-V1", vehicle_id="V1", registration_id="REG-V1", online_at=w.at("13:03:00"))
    w.add("dispatch_presence", shift_id="S-V1-again", recorded_at=w.at("13:04:00"), seq=1, received_at=w.at("13:04:00"),
          position="SRID=4326;POINT(127.0731 37.5154)", phase="NEARBY")
    assert read(w)[1] == [Vehicle("V1", None)]


@needs_db
@pytest.mark.parametrize("starts, ends, status, is_closed", [
    ("13:00:00", "13:10:00", "ACTIVE", False), ("13:00:00", "13:10:01", "ACTIVE", True), ("13:19:59", "13:30:00", "ACTIVE", True),
    ("13:20:00", "13:30:00", "ACTIVE", False), ("13:00:00", None, "ACTIVE", True), ("13:00:00", None, "ENDED", False),
    ("13:00:00", None, "CANCELED", False)],
    ids=["구간 전에 끝남", "구간에 걸쳐 끝남", "구간 안에 시작", "구간 뒤에 시작", "끝 없는 통제", "종료된 통제", "취소된 통제"])
def test_a_zone_controlled_during_the_bucket_is_closed(w, starts, ends, status, is_closed):  # noqa: F811
    unchecked(w, "insert into zone_controls (control_id, zone_id, operator_id, starts_at, ends_at, reason, status)"
                 " values ('ctl', 'A', 'op', %s, %s, '행사', %s)", w.at(starts), ends and w.at(ends), status)
    assert [z.is_closed for z in read(w)[0]] == [is_closed, False]


@needs_db
def test_a_zone_that_is_not_open_is_closed(w):  # noqa: F811
    w.sql("update zones set status = 'CLOSED' where zone_id = 'B'")
    assert [z.is_closed for z in read(w)[0]] == [False, True]


@needs_db
def test_what_is_read_goes_straight_into_the_allocation(w):  # noqa: F811
    bucket = next_bucket(w.z("13:04:02"))
    forecast = {"computed_at": w.z("13:04:02"), "zones": [{"pickup_zone_id": i, "buckets": [{"from": bucket, "taxi_people": n}]}
                                                          for i, n in (("A", 6), ("B", 3))]}
    result = allocate(forecast, bucket, *read(w, extra=3), 1.5)
    assert [(z["zone_id"], z["existing_count"], z["new_count"]) for z in result["zones"]] == [("A", 0, 3), ("B", 1, 0)]
    assert (result["total_count"], result["unallocated_count"]) == (4, 0)


@needs_db
def test_changes_committed_while_reading_are_not_mixed_in(w, monkeypatch):  # noqa: F811
    load_drivers = repo.load_drivers

    async def change_first(conn):  # 승차장을 읽은 직후 다른 연결이 차례로 커밋한다
        w.sql("update zones set status = 'CLOSED' where zone_id = 'A'")
        w.sql("update dispatch_presence set phase = 'NEARBY', zone_id = null, arrived_at = null where shift_id = 'S-V1'")
        return await load_drivers(conn)
    monkeypatch.setattr(repo, "load_drivers", change_first)
    zones, vehicles = read(w)
    assert (zones, vehicles) == ([Zone("A", 10, False), Zone("B", 10, False)], [Vehicle("V1", "B")])


@needs_db
def test_a_location_fresh_at_the_snapshot_is_kept_even_if_reading_is_slow(w, monkeypatch):  # noqa: F811
    load_drivers, at = repo.load_drivers, [w.at("13:04:02")]

    async def clock(conn):  # 실제 clock_timestamp()는 스냅샷과 상관없이 흐른다. 시험 시계는 표라서 스냅샷에 묶인다
        return at[0]

    async def pass_the_limit(conn):  # 승차장을 읽은 뒤 30초가 지나고 새 위치가 들어온다
        at[0] = w.at("13:04:40")
        w.seen("V1", "13:04:39")
        return await load_drivers(conn)
    monkeypatch.setattr(repo, "clock", clock)
    monkeypatch.setattr(repo, "load_drivers", pass_the_limit)
    assert read(w)[1] == [Vehicle("V1", "B")]
