"""예약 제안의 기사 요청이 한 명씩 이어지고, 끝나면 남는 것이 없는지 DB로 확인한다 (#348). 도보·도로·차 도착은 공급 대역이다."""
import asyncio
import os
from uuid import uuid4

import pytest
from test_dispatch_reservation_registration import CALL
from test_dispatch_reservation_worker import JOB, connector, cycle, prepare
from test_dispatch_store import dsn, run, w  # noqa: F401

from dispatch import cancel, engine_adapter, expiry, pipeline, recovery, service, views

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
ALL = ("V1", "V2", "V3", "V4")


def drivers(w, monkeypatch, *vehicles, taxi="MEDIUM"):  # noqa: F811
    """승차 시각 전에 닿는 기사들. 앞에 적은 차가 먼저 도착한다."""
    for vehicle in vehicles:
        if vehicle != "V1":
            w.driver(vehicle)
    sources = prepare(w, monkeypatch, taxi)

    async def load(conn, *args, **kw):
        return w.supply({(v, "A"): f"13:08:{n:02}" for n, v in enumerate(vehicles)})
    monkeypatch.setattr(pipeline.supply, "load", load)
    return sources


def follow_up(w, times=1):  # noqa: F811
    """워커의 만료 정리와 다음 기사 요청. 두 워커가 함께 돌아도 결과가 같아야 한다."""
    async def go():
        ports = pipeline.recovery_ports(connector(w))
        await recovery.expire(ports)
        await asyncio.gather(*(recovery.follow_up(ports) for _ in range(times)))
    asyncio.run(go())


def asked(w):  # noqa: F811
    return w.sql("select attempt_no, vehicle_id, closed_at is null from driver_requests order by attempt_no")


def decline(w):  # noqa: F811
    pid, number, driver = w.sql("select proposal_id, attempt_no, driver_id from driver_requests where closed_at is null")[0]
    body = {"version": 1, "attempt_no": number, "decision": "REJECTED", "decline_reason": "OTHER"}
    return run(w, lambda c: service.reply_driver(c, driver, pid, body, uuid4(), "h", w.supply()))


def let_time_pass(w, clock):  # noqa: F811
    w.set(clock)
    for vehicle, in w.sql("select vehicle_id from shifts where offline_at is null"):
        w.seen(vehicle, clock)


def assert_nothing_left(w):  # noqa: F811
    assert w.count("driver_requests", "closed_at is null") == 0 and w.count("dispatch_member_holds") == 0
    assert w.count("reservations", "status <> 'RELEASED'") == 0 and w.count("proposals", "status <> 'CLOSED'") == 0
    assert w.count("trips") == 0 and w.count("order_shares", "cancel_fee > 0") == 0


@pytest.mark.parametrize("how", ["거절", "무응답"])
def test_the_next_driver_is_asked_once_after_the_first_is_done(w, monkeypatch, how):  # noqa: F811
    sources = drivers(w, monkeypatch, "V1", "V2")
    assert cycle(w, sources)[JOB]["outcome"] == "APPLIED"
    follow_up(w, 2)
    assert asked(w) == [(1, "V1", True)]  # 답을 기다리는 동안 다른 기사에게 묻지 않는다
    if how == "거절":
        assert decline(w)["outcome"] == "APPLIED"
    else:
        let_time_pass(w, "13:04:17")  # 응답 시간은 15초다
    follow_up(w, 2)
    follow_up(w, 2)  # 다시 시작한 워커
    assert asked(w) == [(1, "V1", False), (2, "V2", True)]
    assert len(w.events("dispatch.requested")) == 2 and w.count("reservations", "status = 'HELD'") == 1


def test_three_drivers_at_most_and_nothing_is_left(w, monkeypatch):  # noqa: F811
    sources = drivers(w, monkeypatch, *ALL)
    cycle(w, sources)
    for _ in range(3):
        assert decline(w)["outcome"] == "APPLIED"
        follow_up(w)
    assert asked(w) == [(1, "V1", False), (2, "V2", False), (3, "V3", False)]
    assert w.one("select close_reason from proposals") == "NO_DRIVER"
    assert_nothing_left(w)
    assert w.one("select status from calls where call_id = %s", CALL) == "REQUESTED"


def test_a_hold_that_ran_out_leaves_nothing_and_ends_free_once(w, monkeypatch):  # noqa: F811
    sources = drivers(w, monkeypatch, "V1")
    cycle(w, sources)
    let_time_pass(w, "13:05:33")
    assert run(w, expiry.settle) == 1 and run(w, expiry.settle) == 0
    assert_nothing_left(w)
    w.set("13:12:00")
    assert cycle(w, sources) == {}
    assert run(w, cancel.close_expired_waiting) == 1 and run(w, cancel.close_expired_waiting) == 0
    assert w.count("call_events", "call_id = %s and after_status = 'UNMATCHED'", CALL) == 1
    assert_nothing_left(w)


@pytest.mark.parametrize("unfit", [
    ["update vehicles set taxi_type = 'DELUXE' where vehicle_id = 'V1'", "update registrations set taxi_type = 'DELUXE' where vehicle_id = 'V1'"],
    ["update vehicles set capacity = 1 where vehicle_id = 'V1'"],
    ["update shifts set duty_status = 'OFFLINE', offline_at = '2026-12-24T13:04:01Z' where vehicle_id = 'V1'"],
    ["update dispatch_presence set recorded_at = recorded_at - interval '40 seconds' where shift_id = 'S-V1'"],
    None,
], ids=["다른 차종", "정원 부족", "영업 종료", "오래된 위치", "늦는 차"])
def test_a_car_that_cannot_take_the_reservation_is_passed_over(w, monkeypatch, unfit):  # noqa: F811
    sources = drivers(w, monkeypatch, "V1", "V2")
    w.sql("update call_conditions set headcount = 2 where call_id = %s", CALL)
    for change in unfit or ():
        w.sql(change)
    if not unfit:
        async def load(conn, *args, **kw):
            return w.supply({("V1", "A"): "13:12:01", ("V2", "A"): "13:08:00"})
        monkeypatch.setattr(pipeline.supply, "load", load)
    assert cycle(w, sources)[JOB]["outcome"] == "APPLIED"
    assert asked(w) == [(1, "V2", True)]


@pytest.mark.parametrize("taxi, headcount", [("MEDIUM", 2), ("MEDIUM", 4), ("DELUXE", 3)])
def test_headcount_time_and_dropoff_are_kept_to_the_driver_screen(w, monkeypatch, taxi, headcount):  # noqa: F811
    sources = drivers(w, monkeypatch, "V1", taxi=taxi)
    for table in ("vehicles", "registrations"):
        w.sql(f"update {table} set capacity = 4")
    w.sql("update call_conditions set headcount = %s where call_id = %s", headcount, CALL)
    w.sql("update party_members set dropoff_address = '서울 송파구 문정동 100-1' where party_id = 'PA-RSV'")
    assert cycle(w, sources)[JOB]["outcome"] == "APPLIED"
    assert w.sql("select start_at, seat_count from reservations") == [(w.at("13:12:00"), headcount)]
    event, = (e[4] for e in w.events("dispatch.requested"))
    shown = run(w, lambda c: views.driver_current(c, "D-V1", engine_adapter.request_viewer(service.request_view), views.trip_view))["pending_request"]
    for seen in (event, shown):
        assert (seen["passenger_count"], seen["pickup_at"], seen["dropoff_areas"]) == (headcount, w.z("13:12:00"), ["송파구 문정동"])
    assert shown["can_respond"]
