"""기사 근무의 시작·복원·종료. 실제 Postgres가 있어야 돈다 (DATABASE_URL)."""
import asyncio
import os
import uuid

import psycopg
import pytest
from dispatch_world import World, install_clock
from test_dispatch_store import EMPTY

from core.idempotency import once
from dispatch import repository as repo
from dispatch import shifts

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
PLACE = {"lat": 0, "lng": 0, "accuracy_meters": 8}


@pytest.fixture(scope="module")
def dsn():
    from conftest import temp_db
    with temp_db() as url:
        with psycopg.connect(url, autocommit=True) as conn:
            install_clock(conn)
        yield url


@pytest.fixture
def w(dsn):
    """V1 기사(D-V1)가 근무 S-V1을 열어 둔 상태."""
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(EMPTY)
        world = World(conn).build()
        world.dsn = dsn
        world.set("13:04:02")
        yield world


def run(w, *steps):
    """단계마다 새 연결과 트랜잭션. 여러 개면 동시에 실행하고 예외도 결과로 돌려준다."""
    async def one(step):
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            async with conn.transaction():
                return await step(conn)

    async def main():
        return await asyncio.gather(*[one(s) for s in steps], return_exceptions=True)
    results = asyncio.run(main())
    if len(steps) > 1:
        return results
    if isinstance(results[0], BaseException):
        raise results[0]
    return results[0]


def start(driver="D-V1", initial=None):
    return lambda conn: shifts.start(conn, driver, initial)


def end(shift="S-V1", driver="D-V1"):
    return lambda conn: shifts.end(conn, driver, shift)


def read(driver="D-V1"):
    return lambda conn: shifts.read_me(conn, driver)


def refused(w, step, reason):
    before = snapshot(w)
    with pytest.raises(shifts.ShiftRefused) as e:
        run(w, step)
    assert e.value.reason == reason
    assert snapshot(w) == before


def snapshot(w):
    return (w.sql("select * from shifts order by shift_id"), w.sql("select * from dispatch_presence order by shift_id"),
            w.sql("select * from driver_requests order by proposal_id, attempt_no"))


def open_shifts(w, where="true"):
    return w.count("shifts", f"offline_at is null and {where}")


def proposal(w, status):
    return w.add("proposals", shift_id="S-V1", pickup_at=w.at("13:10:00"), expires_at=w.at("13:05:00"), status=status,
                 route_plan="{}", entrance="동문")


def test_read_me_restores_the_open_shift(w):
    for status in ("ONLINE", "ASSIGNED", "ON_TRIP"):
        w.sql("update shifts set duty_status = %s", status)
        me = run(w, read())
        assert me == {"driver_id": "D-V1", "name": "김도현", "account_status": "ACTIVE", "approval_status": "APPROVED",
                      "is_pool_dispatch_enabled": True,
                      "vehicle": {"vehicle_id": "V1", "plate_number": "서울 배차 V1", "model": "쏘나타", "color": "파란색",
                                  "taxi_type": "MEDIUM", "capacity": 3},
                      "shift": {"shift_id": "S-V1", "vehicle_id": "V1", "duty_status": status, "online_at": w.z("12:00:00")}}
    assert w.count("shifts") == 1


def test_read_me_without_a_shift_or_a_vehicle(w):
    run(w, end())
    me = run(w, read())
    assert me["shift"] is None and me["vehicle"]["vehicle_id"] == "V1"
    w.sql("update registrations set valid_to = %s", w.at("13:00:00"))
    assert run(w, read())["vehicle"] is None
    refused(w, read("D-없음"), "DRIVER_NOT_FOUND")


@pytest.mark.parametrize("is_open", [True, False])
def test_read_me_hides_a_vehicle_registered_to_another_driver(w, is_open):
    w.driver("V2")
    if not is_open:
        run(w, end())
    w.sql("update applications set driver_id = 'D-V2' where driver_id = 'D-V1'")
    me = run(w, read())
    assert me["vehicle"] is None
    assert (me["shift"] and me["shift"]["vehicle_id"]) == ("V1" if is_open else None)


@pytest.mark.parametrize("change", ["update vehicles set status = 'INACTIVE'", "update vehicles set plate_number = '다른 번호'",
                                    "update vehicles set taxi_type = 'LARGE'"])
def test_read_me_shows_only_a_vehicle_that_can_start(w, change):
    w.sql(change)
    me = run(w, read())
    assert me["vehicle"] is None and me["shift"]["vehicle_id"] == "V1"


def test_read_me_hides_a_vehicle_that_is_not_the_one_of_the_open_shift(w):
    w.sql("update registrations set valid_to = %s", w.at("13:00:00"))
    app = w.add("applications", driver_id="D-V1", vehicle_id="V1", type="VEHICLE_CHANGE", status="APPROVED", request_data="{}")
    w.add("registrations", vehicle_id="V1", application_id=app, plate="서울 배차 V1", taxi_type="MEDIUM", capacity=3,
          valid_from=w.at("13:00:00"))
    me = run(w, read())
    assert me["vehicle"] is None and me["shift"]["vehicle_id"] == "V1"


def test_start_returns_the_same_open_shift(w):
    first = run(w, start())
    assert first == run(w, start(initial=PLACE))
    assert first == {"shift_id": "S-V1", "vehicle_id": "V1", "duty_status": "ONLINE", "online_at": w.z("12:00:00")}
    assert w.count("shifts") == 1


def test_start_opens_a_new_shift_without_presence(w):
    run(w, end())
    presence = w.sql("select * from dispatch_presence")
    out = run(w, start(initial=PLACE))
    assert out["shift_id"] != "S-V1" and (out["vehicle_id"], out["duty_status"], out["online_at"]) == ("V1", "ONLINE", w.z("13:04:02"))
    assert open_shifts(w) == 1 and w.sql("select * from dispatch_presence") == presence


def test_pool_setting_does_not_decide_duty(w):
    run(w, end())
    w.sql("update drivers set is_pool_dispatch_enabled = false")
    assert run(w, start())["duty_status"] == "ONLINE"


@pytest.mark.parametrize("initial", [
    {}, {"lat": 0, "lng": 0}, {**PLACE, "lat": 91}, {**PLACE, "lng": float("nan")}, {**PLACE, "lat": True},
    {**PLACE, "lng": "127"}, {**PLACE, "accuracy_meters": -1}, {**PLACE, "accuracy_meters": float("inf")}, [],
    {**PLACE, "lat": 10**400}, {**PLACE, "lng": -10**400}, {**PLACE, "accuracy_meters": 10**400}])
def test_bad_initial_position(w, initial):
    run(w, end())
    refused(w, start(initial=initial), "INVALID_LOCATION")
    assert run(w, start(initial=PLACE))["duty_status"] == "ONLINE"


@pytest.mark.parametrize("change, reason", [
    ("update drivers set status = 'SUSPENDED'", "DRIVER_NOT_ACTIVE"),
    ("update drivers set approval_status = 'PENDING'", "DRIVER_NOT_APPROVED"),
    ("update vehicles set status = 'INACTIVE'", "VEHICLE_NOT_REGISTERED"),
    ("update vehicles set plate_number = '다른 번호'", "VEHICLE_NOT_REGISTERED"),
    ("update vehicles set taxi_type = 'LARGE'", "VEHICLE_NOT_REGISTERED")])
@pytest.mark.parametrize("is_open", [True, False])
def test_not_eligible(w, change, reason, is_open):
    if not is_open:
        run(w, end())
    w.sql(change)
    refused(w, start(), reason)


@pytest.mark.parametrize("column, clock, is_eligible", [
    ("valid_from", "13:04:02", True), ("valid_from", "13:04:03", False),
    ("valid_to", "13:04:02", False), ("valid_to", "13:04:03", True)])
def test_registration_period(w, column, clock, is_eligible):
    run(w, end())
    w.sql(f"update registrations set {column} = %s", w.at(clock))
    if is_eligible:
        assert run(w, start())["vehicle_id"] == "V1"
    else:
        refused(w, start(), "VEHICLE_NOT_REGISTERED")


def test_open_shift_with_another_registration_is_not_copied(w):
    w.sql("update registrations set valid_to = %s", w.at("13:00:00"))
    app = w.add("applications", driver_id="D-V1", vehicle_id="V1", type="VEHICLE_CHANGE", status="APPROVED", request_data="{}")
    w.add("registrations", vehicle_id="V1", application_id=app, plate="서울 배차 V1", taxi_type="MEDIUM", capacity=3, valid_from=w.at("13:00:00"))
    refused(w, start(), "SHIFT_VEHICLE_MISMATCH")


def test_vehicle_held_by_another_driver(w):
    w.driver("V2")
    run(w, end())
    w.sql("update shifts set vehicle_id = 'V1', registration_id = 'REG-V1' where shift_id = 'S-V2'")
    refused(w, start(), "VEHICLE_IN_USE")


def test_two_starts_at_once_open_one_shift(w):
    run(w, end())
    first, second = run(w, start(), start())
    assert first == second and open_shifts(w) == 1


def test_end(w):
    assert run(w, end()) == {"shift_id": "S-V1", "vehicle_id": "V1", "duty_status": "OFFLINE",
                             "online_at": w.z("12:00:00"), "offline_at": w.z("13:04:02")}
    assert open_shifts(w) == 0
    assert w.sql("select seq, recorded_at, zone_id, phase, arrived_at from dispatch_presence") == [
        (1, w.at("13:04:00"), None, "NEARBY", None)]


def test_assignment_that_commits_first_blocks_the_end(w):
    """배정(#91)은 아직 없어 같은 잠금을 잡고 상태를 바꾸는 것으로 대신한다."""
    async def main():
        async with await psycopg.AsyncConnection.connect(w.dsn) as holder, await psycopg.AsyncConnection.connect(w.dsn) as other:
            async with holder.transaction():
                await repo.lock(holder)
                await holder.execute("update shifts set duty_status = 'ASSIGNED' where shift_id = 'S-V1'")

                async def ending():
                    async with other.transaction():
                        return await shifts.end(other, "D-V1", "S-V1")
                task = asyncio.create_task(ending())
                await asyncio.sleep(0.3)
                assert not task.done()
            with pytest.raises(shifts.ShiftRefused) as e:
                await task
            assert e.value.reason == "ACTIVE_TRIP_EXISTS"
    asyncio.run(main())
    assert open_shifts(w) == 1


def test_an_ended_shift_is_not_a_dispatch_candidate(w):
    run(w, end())
    assert run(w, repo.load_drivers) == []


@pytest.mark.parametrize("shift, driver", [(None, "D-V1"), ("", "D-V1"), ("S-다른", "D-V1"), ("S-V1", "D-V2")])
def test_end_needs_my_current_shift(w, shift, driver):
    w.driver("V2")
    refused(w, end(shift, driver), "SHIFT_NOT_ACTIVE")


def test_late_end_of_an_old_shift_keeps_the_new_one(w):
    run(w, end())
    new = run(w, start())["shift_id"]
    refused(w, end("S-V1"), "SHIFT_NOT_ACTIVE")
    assert open_shifts(w, f"shift_id = '{new}'") == 1


@pytest.mark.parametrize("status", ["ASSIGNED", "ON_TRIP"])
def test_no_end_while_assigned(w, status):
    w.sql("update shifts set duty_status = %s", status)
    refused(w, end(), "ACTIVE_TRIP_EXISTS")


@pytest.mark.parametrize("status", ["ASSIGNED", "IN_PROGRESS"])
def test_no_end_with_an_active_trip(w, status):
    w.add("trips", shift_id="S-V1", final_proposal_id=proposal(w, "CONFIRMED"), status=status, plate_shown="서울 배차 V1",
          boarding_deadline_at=w.at("13:20:00"))
    refused(w, end(), "ACTIVE_TRIP_EXISTS")


def test_unanswered_request_holds_both(w):
    w.add("driver_requests", proposal_id=proposal(w, "DRIVER_PENDING"), attempt_no=1, shift_id="S-V1", driver_id="D-V1",
          vehicle_id="V1", requested_at=w.at("13:03:00"), expires_at=w.at("13:03:15"))
    refused(w, end(), "REQUEST_PENDING")


def test_idempotency_key(w):
    key = uuid.uuid4()

    def keyed(shift, fingerprint):
        return lambda conn: once(conn, "D-V1", key, fingerprint, lambda: shifts.end(conn, "D-V1", shift))
    first = run(w, keyed("S-V1", "end S-V1"))
    new = run(w, start())["shift_id"]
    assert run(w, keyed("S-V1", "end S-V1")) == first
    with pytest.raises(Exception) as e:
        run(w, keyed(new, f"end {new}"))
    assert e.value.error == "IDEMPOTENCY_KEY_REUSED" and open_shifts(w) == 1


def test_failure_after_the_change_saves_nothing(w):
    async def step(conn):
        await shifts.end(conn, "D-V1", "S-V1")
        raise RuntimeError("중단")
    before = snapshot(w)
    with pytest.raises(RuntimeError):
        run(w, step)
    assert snapshot(w) == before
