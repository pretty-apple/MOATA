"""예약 제안의 기사 요청이 한 명씩 이어지고, 끝나면 남는 것이 없는지 DB로 확인한다 (#348). 도보·도로·차 도착은 공급 대역이다."""
import asyncio
import os
from uuid import uuid4

import pytest
from test_dispatch_reservation_registration import CALL
from test_dispatch_reservation_worker import JOB, connector, cycle, prepare
from test_dispatch_store import dsn, run, w  # noqa: F401

from core.http import ApiError
from dispatch import cancel, engine_adapter, expiry, pipeline, recovery, service, views
from reservations import cancellation
from reservations.schemas import CancellationIn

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


def sent(w):  # noqa: F811
    """실제로 보낸 요청의 (근무, 차례)."""
    return [(e[2], e[4]["attempt_no"]) for e in w.events("dispatch.requested")]


def screen(w, vehicle):  # noqa: F811
    """그 기사의 앱에 보이는 배차 요청."""
    view = engine_adapter.request_viewer(service.request_view)
    return run(w, lambda c: views.driver_current(c, f"D-{vehicle}", view, views.trip_view))["pending_request"]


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


RIDE = ("passenger_count", "pickup_at", "dropoff_areas")


@pytest.mark.parametrize("how", ["거절", "무응답"])
def test_the_next_driver_is_asked_once_after_the_first_is_done(w, monkeypatch, how):  # noqa: F811
    sources = drivers(w, monkeypatch, "V1", "V2")
    w.sql("update call_conditions set headcount = 3 where call_id = %s", CALL)
    w.sql("update party_members set dropoff_address = '경기 성남시 분당구 정자동 7' where party_id = 'PA-RSV'")
    assert cycle(w, sources)[JOB]["outcome"] == "APPLIED"
    follow_up(w, 2)
    assert asked(w) == [(1, "V1", True)] and sent(w) == [("S-V1", 1)]  # 답을 기다리는 동안 다른 기사에게 묻지 않는다
    first = screen(w, "V1")
    assert (first["attempt_no"], first["respond_by"], first["can_respond"]) == (1, w.z("13:04:17"), True) and screen(w, "V2") is None
    if how == "거절":
        assert decline(w)["outcome"] == "APPLIED"
    else:
        let_time_pass(w, "13:04:16")
        follow_up(w)
        assert asked(w) == [(1, "V1", True)]
        let_time_pass(w, "13:04:17")  # 응답 시간은 15초다
    follow_up(w, 2)
    follow_up(w, 2)  # 다시 시작한 워커
    assert asked(w) == [(1, "V1", False), (2, "V2", True)]
    assert sent(w) == [("S-V1", 1), ("S-V2", 2)] and w.count("reservations", "status = 'HELD'") == 1
    shown, event = screen(w, "V2"), w.events("dispatch.requested")[-1][4]
    assert screen(w, "V1") is None and (shown["attempt_no"], shown["can_respond"]) == (2, True)
    for seen in (first, shown, event):
        assert tuple(seen[k] for k in RIDE) == (3, w.z("13:12:00"), ["분당구 정자동"]), seen
    pid, body = w.one("select proposal_id from proposals"), {"version": 1, "attempt_no": 2, "decision": "ACCEPTED", "decline_reason": None}
    with pytest.raises(ApiError) as refused:  # 차례가 지난 기사는 남의 차례에 답할 수 없다
        run(w, lambda c: service.reply_driver(c, "D-V1", pid, body, uuid4(), "h", w.supply()))
    assert refused.value.error == "NOT_REQUESTED_DRIVER" and w.count("trips") == 0
    w.set("13:04:03" if how == "거절" else "13:04:18")  # 요청과 같은 시각의 답은 받지 않는다
    done = run(w, lambda c: service.reply_driver(c, "D-V2", pid, body, uuid4(), "h", w.supply({("V2", "A"): "13:08:01"})))
    assert done["data"]["proposal_status"] == "CONFIRMED" and w.sql("select shift_id from trips") == [("S-V2",)]


def test_a_late_turn_ends_with_the_hold(w, monkeypatch):  # noqa: F811
    """확보가 15초보다 적게 남았으면 다음 기사의 응답 마감도 확보 마감이다."""
    sources = drivers(w, monkeypatch, "V1", "V2")
    cycle(w, sources)
    let_time_pass(w, "13:05:25")
    follow_up(w)
    until = w.one("select expires_at from reservations")
    assert asked(w) == [(1, "V1", False), (2, "V2", True)] and until == w.at("13:05:32")
    assert w.one("select expires_at from driver_requests where attempt_no = 2") == until
    assert w.events("dispatch.requested")[-1][4]["respond_by"] == screen(w, "V2")["respond_by"] == w.z("13:05:32")


def test_three_drivers_at_most_and_nothing_is_left(w, monkeypatch):  # noqa: F811
    sources = drivers(w, monkeypatch, *ALL)
    cycle(w, sources)
    for _ in range(3):
        assert decline(w)["outcome"] == "APPLIED"
        follow_up(w)
    assert asked(w) == [(1, "V1", False), (2, "V2", False), (3, "V3", False)] and sent(w) == [("S-V1", 1), ("S-V2", 2), ("S-V3", 3)]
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


@pytest.mark.parametrize("at", ["13:04:02", "13:12:00", "13:12:01"], ids=["기사를 찾는 중", "승차 시각 정각", "승차 시각 뒤"])
def test_a_canceled_reservation_lets_everything_go(w, monkeypatch, at):  # noqa: F811
    """워커가 정리하기 전이면 승차 시각이 지나 취소해도 미배정으로 적거나 택시를 못 찾았다고 알리지 않는다."""
    sources = drivers(w, monkeypatch, "V1", "V2")
    cycle(w, sources)
    w.set(at)
    monkeypatch.setattr(cancellation.db, "connection", connector(w))
    member, number = w.member("P1R"), w.one("select reservation_id from calls where call_id = %s", CALL)
    body = CancellationIn(reason="CHANGE_OF_PLAN", confirmed_fee_krw=0)
    assert asyncio.run(cancellation.cancel_reservation(member, number, body, uuid4(), "h"))["call_status"] == "CANCELED"
    assert_nothing_left(w)
    assert cycle(w, sources) == {} and asked(w) == [(1, "V1", False)] and screen(w, "V1") is None
    w.set("13:12:02")
    assert run(w, cancel.close_expired_waiting) == 0
    assert w.sql("select before_status, after_status, reason, actor from call_events where call_id = %s order by event_no desc limit 1", CALL) == [
        ("PROVISIONAL", "CANCELED", "CHANGE_OF_PLAN", "CUSTOMER")]
    assert w.count("call_events", "call_id = %s and after_status in ('CANCELED', 'UNMATCHED')", CALL) == 1
    assert len(w.events("call.canceled")) == 1 and w.events("call.unmatched") == w.events("dispatch.failed") == []
    assert [e[4]["call_status"] for e in w.events("group.closed")] == ["CANCELED"]


@pytest.mark.parametrize("taxi, other", [("MEDIUM", "DELUXE"), ("DELUXE", "MEDIUM")])
@pytest.mark.parametrize("unfit", [
    ["update vehicles set taxi_type = '{other}' where vehicle_id = 'V1'", "update registrations set taxi_type = '{other}' where vehicle_id = 'V1'"],
    ["update vehicles set capacity = 1 where vehicle_id = 'V1'"],
    ["update registrations set capacity = 1 where vehicle_id = 'V1'"],
    ["update shifts set duty_status = 'OFFLINE', offline_at = '2026-12-24T13:04:01Z' where vehicle_id = 'V1'"],
    ["update dispatch_presence set recorded_at = recorded_at - interval '40 seconds' where shift_id = 'S-V1'"],
    None,
], ids=["다른 차종", "차량 정원 부족", "등록 정원 부족", "영업 종료", "오래된 위치", "늦는 차"])
def test_a_car_that_cannot_take_the_reservation_is_never_asked(w, monkeypatch, unfit, taxi, other):  # noqa: F811
    """맞는 차가 거절해 그 차만 남아도 묻지 않고 끝낸다."""
    sources = drivers(w, monkeypatch, "V1", "V2", taxi=taxi)
    w.sql("update call_conditions set headcount = 2 where call_id = %s", CALL)
    for change in unfit or ():
        w.sql(change.format(other=other))
    if not unfit:
        async def load(conn, *args, **kw):
            return w.supply({("V1", "A"): "13:12:01", ("V2", "A"): "13:08:00"})
        monkeypatch.setattr(pipeline.supply, "load", load)
    assert cycle(w, sources)[JOB]["outcome"] == "APPLIED"
    assert asked(w) == [(1, "V2", True)] and screen(w, "V1") is None
    assert decline(w)["outcome"] == "APPLIED"
    follow_up(w)
    assert asked(w) == [(1, "V2", False)] and sent(w) == [("S-V2", 1)] and w.one("select close_reason from proposals") == "NO_DRIVER"
    assert_nothing_left(w)


@pytest.mark.parametrize("taxi, headcount", [("MEDIUM", 2), ("MEDIUM", 4), ("DELUXE", 3)])
def test_headcount_time_and_dropoff_are_kept_to_the_driver_screen(w, monkeypatch, taxi, headcount):  # noqa: F811
    sources = drivers(w, monkeypatch, "V1", taxi=taxi)
    for table in ("vehicles", "registrations"):
        w.sql(f"update {table} set capacity = 4")
    w.sql("update call_conditions set headcount = %s where call_id = %s", headcount, CALL)
    w.sql("update party_members set dropoff_address = '경기 성남시 분당구 정자동 7' where party_id = 'PA-RSV'")
    assert cycle(w, sources)[JOB]["outcome"] == "APPLIED"
    assert w.sql("select start_at, seat_count from reservations") == [(w.at("13:12:00"), headcount)]
    event, = (e[4] for e in w.events("dispatch.requested"))
    shown = run(w, lambda c: views.driver_current(c, "D-V1", engine_adapter.request_viewer(service.request_view), views.trip_view))["pending_request"]
    for seen in (event, shown):
        assert (seen["passenger_count"], seen["pickup_at"], seen["dropoff_areas"]) == (headcount, w.z("13:12:00"), ["분당구 정자동"])
    assert shown["can_respond"]
