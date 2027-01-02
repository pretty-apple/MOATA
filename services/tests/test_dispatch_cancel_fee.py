"""즉시 호출 취소 수수료. 배차 시험 DB의 시계를 움직여 요청 시각을 고정한다."""

import asyncio
import time
import uuid
from types import SimpleNamespace

import pytest
from dispatch_world import POINT
from psycopg.types.json import Jsonb
from test_boarding import key
from test_call_create import post as request_call
from test_call_create import solo
from test_dispatch_cancel import (
    canceled_earlier,
    confirm_by_hand,
    everything,
    leave,
    limit,
    post,
    to_confirmed,
)
from test_dispatch_customer_api import ask, client  # noqa: F401
from test_dispatch_driver_api import call
from test_dispatch_pickup_change_failure import fail, ride  # noqa: F401
from test_dispatch_pipeline import connect  # noqa: F401
from test_dispatch_store import dsn, hold_alone, pytestmark, race, w  # noqa: F401
from test_fare_estimates import RULE
from test_payment_calls import add_card
from test_payments import fake_pg, work  # noqa: F401
from test_trip_settlement import settled
from test_trips import alight, arrive, board, complete, make_trip, own_numbers, start  # noqa: F401

from core.http import ApiError
from dispatch import cancel, service
from dispatch import repository as repo


@pytest.fixture(autouse=True)
def enable_fee(monkeypatch):
    monkeypatch.setenv("CALL_CANCEL_FEE", "1")


def estimate(w):  # noqa: F811
    return asyncio.run(cancel.estimate(w.member("P2"), "C-1042"))


def confirm(w, taxi="POOL"):  # noqa: F811
    if taxi == "POOL":
        trip = to_confirmed(w)
    else:
        hold_alone(w)
        w.sql("update calls set mode = 'SOLO' where call_id = 'C-1042'")
        w.sql(
            "update call_conditions set taxi_type = %s where call_id = 'C-1042'", taxi
        )
        trip = confirm_by_hand(w)
        party = w.one("select trip_party_id from trip_parties")
        w.add(
            "trip_stops",
            trip_id=trip,
            sequence=1,
            kind="PICKUP",
            name="동문",
            location=POINT,
        )
        w.add("trip_passengers", trip_party_id=party, participant_id="P2")
    w.sql("update trips set assigned_at = %s", w.at("13:00:00"))
    w.sql("update trip_stops set eta = %s where kind = 'PICKUP'", w.at("13:06:00"))
    w.set("13:01:00")
    return trip


@pytest.mark.usefixtures("connect")
class TestCallCancelFee:
    @pytest.mark.parametrize("taxi", ["MEDIUM", "DELUXE", "POOL"])
    @pytest.mark.parametrize(
        "clock, arrived, fee, reason",
        [
            ("13:00:59", None, 0, "FREE_MINUTE"),
            ("13:01:00", None, 2000, "ASSIGNED_CANCEL"),
            ("13:07:00", "13:06:00", 2000, "ASSIGNED_CANCEL"),
            ("13:11:00", None, 2000, "ASSIGNED_CANCEL"),
            ("13:11:01", None, 0, "DRIVER_LATE"),
            ("13:13:00", "13:12:00", 2000, "ASSIGNED_CANCEL"),
        ],
    )
    def test_estimate_and_charge(self, w, taxi, clock, arrived, fee, reason):  # noqa: F811
        trip = confirm(w, taxi)
        w.set(clock)
        if arrived:
            w.sql(
                "update trip_stops set arrived_at = %s where kind = 'PICKUP'",
                w.at(arrived),
            )
        shown = estimate(w)
        assert (shown["fee_krw"], shown["fee_reason"]) == (fee, reason)
        assert shown["free_until"] == (
            w.z("13:01:00") if reason == "FREE_MINUTE" else None
        )
        done = leave(w, trip_id=trip, confirmed_fee_krw=shown["fee_krw"])
        assert done["fee_krw"] == fee and "free_until" not in done
        assert w.sql("select cancel_fee from order_shares") == ([(fee,)] if fee else [])
        assert w.count("orders") == int(fee > 0)

    @pytest.mark.parametrize("late", [False, True])
    def test_free_estimate_never_authorizes_a_charge(self, w, late):  # noqa: F811
        trip = confirm(w)
        w.set("13:11:01" if late else "13:00:59")
        assert estimate(w)["fee_krw"] == 0
        if late:
            w.sql(
                "update trip_stops set arrived_at = clock_timestamp() where kind = 'PICKUP'"
            )
        else:
            w.set("13:01:01")
        before = everything(w)
        with pytest.raises(ApiError) as error:
            leave(w, trip_id=trip)
        assert (error.value.status_code, error.value.error) == (
            409,
            "CANCEL_FEE_CHANGED",
        )
        assert everything(w) == before and not w.count("orders")

    def test_lock_wait_does_not_cost_the_free_minute(self, w):  # noqa: F811
        trip = confirm(w)
        w.set("13:00:59")
        step = leave(w, trip_id=trip, step=True)
        [done] = race(w, step, meanwhile=lambda: w.set("13:01:02"))
        assert done["fee_krw"] == 0 and done["canceled_at"] == w.z("13:01:02")
        assert not w.count("orders")

    @pytest.mark.parametrize("late", [False, True])
    def test_restriction_during_lock_wait(self, w, late):  # noqa: F811
        trip = confirm(w)
        for _ in range(2):
            canceled_earlier(w, w.at("03:00:00"))
        w.set("13:11:01" if late else "13:11:00")

        def another_cancellation():
            w.set("13:11:02")
            canceled_earlier(w, w.at("13:11:02"))
            w.add(
                "sanctions",
                member_id=w.member("P2"),
                source_type="AUTO",
                action="CALL_LIMIT",
                status="ACTIVE",
                reason="당일 자진 취소 3회",
                starts_at=w.at("13:11:02"),
                ends_at=w.at("14:00:00"),
            )

        step = leave(w, trip_id=trip, step=True, confirmed_fee_krw=0 if late else 2000)
        [done] = race(w, step, meanwhile=another_cancellation)
        assert w.count("sanctions") == 1
        assert done["restricted_until"] == w.z("14:00:00")

    def test_waiting_on_a_rolled_back_key_keeps_the_request_time(self, w):  # noqa: F811
        trip, same = confirm(w), uuid.uuid4()
        w.set("13:00:59")
        # 앞 요청이 거절돼 키가 풀리면 뒤 요청도 처음 받은 시각으로 계산한다.
        wrong = leave(
            w,
            trip_id=trip,
            key=same,
            step=True,
            confirmed_fee_krw=2000,
            request_hash="wrong",
        )
        retry = leave(w, trip_id=trip, key=same, step=True)
        error, done = race(w, wrong, retry, meanwhile=lambda: w.set("13:01:02"))
        assert isinstance(error, ApiError) and error.error == "CANCEL_FEE_CHANGED"
        assert done["fee_krw"] == 0 and done["canceled_at"] == w.z("13:01:02")
        assert not w.count("orders")

    def test_arrival_during_lock_wait_is_after_the_request(self, w):  # noqa: F811
        trip = confirm(w)
        w.sql("update trip_stops set eta = null where kind = 'PICKUP'")
        w.sql("update proposals set pickup_at = %s", w.at("13:06:00"))
        w.set("13:11:01")
        assert estimate(w)["fee_reason"] == "DRIVER_LATE"

        def arrive_later():
            w.set("13:11:02")
            w.sql(
                "update trip_stops set arrived_at = clock_timestamp() where kind = 'PICKUP'"
            )

        [done] = race(w, leave(w, trip_id=trip, step=True), meanwhile=arrive_later)
        assert done["fee_krw"] == 0 and not w.count("orders")

    @pytest.mark.parametrize(
        "late,depart", [(False, False), (True, False), (True, True)]
    )
    def test_only_lateness_exempts_the_count(self, w, late, depart):  # noqa: F811
        trip = confirm(w)
        for _ in range(2):
            canceled_earlier(w, w.at("03:00:00"))
        if depart:
            leave(w, "P3", "C-1043", trip_id=trip, confirmed_fee_krw=2000)
            w.add(
                "trip_events",
                trip_id=trip,
                event_type="DEPART_WITH_REMAINING",
                reason="C-1042",
                actor="CUSTOMER",
            )
        w.sql("update fare_policies set fare_rule = '{}'")
        w.set("13:11:01" if late else "13:00:59")
        until = None if late else w.z("14:00:00")
        assert limit(w) == (2, not late, until)
        assert leave(w, trip_id=trip)["restricted_until"] == until
        assert w.sql(
            "select reason, actor from trip_events where event_type = 'DRIVER_LATE'"
        ) == ([("C-1042", "CUSTOMER")] if late else [])
        w.sql(
            "update trip_stops set eta = clock_timestamp(), arrived_at = clock_timestamp() where kind = 'PICKUP'"
        )
        w.call(
            "C-new",
            "PA-new",
            w.at("13:15:00"),
            None,
            [("P2-new", 0)],
            members={"P2-new": w.member("P2")},
        )
        assert limit(w, "P2", "C-new") == (2 if late else 3, not late, until)

    def test_unknown_past_representative_does_not_hide_the_fee(self, w):  # noqa: F811
        trip = confirm(w)
        past, _ = canceled_earlier(w, w.at("03:00:00"))
        w.sql("update trip_parties set current_rep_id = null where call_id = %s", past)
        w.sql(
            "update fare_policies set fare_rule = %s",
            Jsonb({**RULE, "cancel_fee_krw": 3100}),
        )
        shown = estimate(w)
        assert shown["today_cancel_count"] is None and shown["fee_krw"] == 3100
        assert (
            leave(w, trip_id=trip, confirmed_fee_krw=3100)["restricted_until"] is None
        )
        assert w.one("select cancel_fee from order_shares") == 3100

    def test_switch_off_restores_the_original_count(self, w, monkeypatch):  # noqa: F811
        trip = confirm(w)
        past, previous = canceled_earlier(w, w.at("03:00:00"))
        w.add(
            "trip_events",
            trip_id=previous,
            event_type="DRIVER_LATE",
            reason=past,
            actor="CUSTOMER",
        )
        assert estimate(w)["today_cancel_count"] == 0
        monkeypatch.delenv("CALL_CANCEL_FEE")
        shown = estimate(w)
        assert shown["today_cancel_count"] == 1
        assert shown["fee_reason"] == "FREE" and "free_until" not in shown
        assert leave(w, trip_id=trip)["fee_krw"] == 0 and not w.count("orders")

    def test_zero_policy_fee_is_free_but_counts(self, w):  # noqa: F811
        trip = confirm(w)
        w.sql(
            "update fare_policies set fare_rule = %s",
            Jsonb({**RULE, "cancel_fee_krw": 0}),
        )
        for _ in range(2):
            canceled_earlier(w, w.at("03:00:00"))
        shown = estimate(w)
        assert shown["fee_reason"] == "FREE" and shown["free_until"] is None
        assert leave(w, trip_id=trip)["restricted_until"] == w.z("14:00:00")
        assert not w.count("orders")

    def test_same_key_waits_and_replays_one_order(self, w):  # noqa: F811
        args = {"trip_id": confirm(w), "key": uuid.uuid4(), "confirmed_fee_krw": 2000}
        step = leave(w, step=True, **args)
        first, second = race(w, step, step)
        assert first == second == leave(w, **args)
        assert w.count("orders") == w.count("order_shares") == 1

    @pytest.mark.parametrize("absent", [False, True])
    def test_other_party_leaves_or_does_not_show(self, w, absent):  # noqa: F811
        trip = confirm(w)
        if absent:
            ride_id = w.one(
                "select ride_id from trip_passengers where participant_id = 'P3'"
            )
            w.add(
                "trip_events",
                trip_id=trip,
                ride_id=ride_id,
                event_type="NO_SHOW",
                actor="DRIVER",
            )
        else:
            w.set("13:00:59")
            leave(w, "P3", "C-1043", trip_id=trip)
        w.set("13:02:00")
        w.sql("update fare_policies set fare_rule = '{}'")
        assert estimate(w)["fee_reason"] == "FREE"
        assert leave(w, trip_id=trip)["fee_krw"] == 0 and not w.count("orders")

    def test_bad_policy_refuses_estimate_and_cancellation(self, w):  # noqa: F811
        trip = confirm(w)
        w.sql("update fare_policies set fare_rule = '{}'")
        before = everything(w)
        for action in (lambda: estimate(w), lambda: leave(w, trip_id=trip)):
            with pytest.raises(ApiError) as error:
                action()
            assert (error.value.status_code, error.value.error) == (
                503,
                "CANCEL_FEE_UNAVAILABLE",
            )
        assert everything(w) == before and not w.count("orders")

    def test_failed_cancellation_rolls_back_the_order(self, w, monkeypatch):  # noqa: F811
        trip = confirm(w)
        before = everything(w)

        async def crash(conn, *_):
            shares = await conn.execute("select cancel_fee from order_shares")
            assert await shares.fetchall() == [(2000,)]
            raise RuntimeError("저장 실패")

        monkeypatch.setattr(cancel, "_leave_trip", crash)
        with pytest.raises(RuntimeError, match="저장 실패"):
            leave(w, trip_id=trip, confirmed_fee_krw=2000)
        assert (
            everything(w) == before
            and not w.count("orders")
            and not w.count("order_shares")
        )

    @pytest.mark.parametrize("value", [None, "", "true", "0"])
    def test_disabled_keeps_the_deluxe_price(self, w, monkeypatch, value):  # noqa: F811
        if value is None:
            monkeypatch.delenv("CALL_CANCEL_FEE")
        else:
            monkeypatch.setenv("CALL_CANCEL_FEE", value)
        trip = confirm(w, "DELUXE")
        w.set("13:11:01")
        shown = estimate(w)
        assert "free_until" not in shown and shown["fee_reason"] == "ASSIGNED_CANCEL"
        assert leave(w, trip_id=trip, confirmed_fee_krw=2000)["fee_krw"] == 2000
        assert not w.count("orders") and not w.count(
            "trip_events", "event_type = 'DRIVER_LATE'"
        )


@pytest.mark.parametrize(
    "clock, arrived, reason",
    [
        ("13:11:01", None, "DRIVER_LATE"),
        ("13:11:01", "13:11:00.500", "DRIVER_LATE"),
        ("13:01:01", None, "FREE_MINUTE"),
    ],
)
def test_slow_clock_exemption(client, w, monkeypatch, clock, arrived, reason):  # noqa: F811
    trip = confirm(w)
    for _ in range(2):
        canceled_earlier(w, w.at("03:00:00"))
    if arrived:
        w.sql(
            "update trip_stops set arrived_at = %s where kind = 'PICKUP'", w.at(arrived)
        )

    # 세 번 모두 DB에서 시각을 읽은 뒤 응답만 2초 늦는다.
    read_clock, elapsed = repo.clock, 0

    async def slow_reply(conn):
        nonlocal elapsed
        now = await read_clock(conn)
        elapsed += 2
        w.sql("update fake.clock set at = at + interval '2 seconds'")
        return now

    timer = SimpleNamespace(monotonic=lambda: elapsed)
    monkeypatch.setattr("core.http.time", timer)
    monkeypatch.setattr(service, "time", timer)
    monkeypatch.setattr(repo, "clock", slow_reply)

    w.set(clock)
    ask(
        client,
        w,
        "P2",
        "POST",
        "/calls/C-1042/cancellations",
        409,
        "CANCEL_FEE_CHANGED",
        headers=key(),
        json={"reason": "CHANGE_OF_PLAN", "trip_id": trip, "confirmed_fee_krw": 2000},
    )
    assert w.statuses()["C-1042"] == "CONFIRMED"
    assert not w.count("orders") and not w.count("sanctions")
    assert not w.count("trip_events", "event_type = 'DRIVER_LATE'")

    w.set(clock)
    shown = ask(client, w, "P2", "GET", "/calls/C-1042/cancellation-estimate")
    assert (shown["fee_krw"], shown["fee_reason"]) == (0, reason)
    assert shown["will_be_restricted"] == (reason == "FREE_MINUTE")


def test_connection_wait_keeps_the_free_minute(client, w, monkeypatch):  # noqa: F811
    trip = confirm(w)
    # 요청은 확정 59초 뒤에 들어왔고, 인증과 연결 대기 후 DB 시각은 62초다.
    w.set("13:01:02")
    monkeypatch.setattr(
        "core.http.time", SimpleNamespace(monotonic=lambda: time.monotonic() - 3)
    )
    shown = ask(client, w, "P2", "GET", "/calls/C-1042/cancellation-estimate")
    assert (shown["fee_krw"], shown["fee_reason"]) == (0, "FREE_MINUTE")
    assert shown["free_until"] == w.z("13:01:00")

    done = ask(
        client,
        w,
        "P2",
        "POST",
        "/calls/C-1042/cancellations",
        headers=key(),
        json={
            "reason": "CHANGE_OF_PLAN",
            "trip_id": trip,
            "state_version": shown["state_version"],
            "confirmed_fee_krw": shown["fee_krw"],
        },
    )
    assert done["fee_krw"] == 0 and done["canceled_at"] == w.z("13:01:02")
    assert not w.count("orders")


def test_driver_cancellation_and_waiting_call_are_free(client, w):  # noqa: F811
    trip = to_confirmed(w)
    version = w.one("select state_version from shifts")
    w.set("13:05:30")
    call(
        client,
        w,
        "POST",
        f"/trips/{trip}/cancellation",
        key=uuid.uuid4(),
        json={"state_version": version, "reason": "ETC"},
    )
    assert not w.count("orders")
    shown = estimate(w)
    assert (shown["fee_reason"], shown["free_until"], shown["today_cancel_count"]) == (
        "FREE",
        None,
        0,
    )
    assert leave(w)["fee_krw"] == 0 and not w.count("orders")


@pytest.mark.parametrize("free_button", [False, True])
def test_pickup_change_failure_is_free_from_both_buttons(ride, free_button):  # noqa: F811
    from test_dispatch_pickup_change_failure import choose, read

    fail(ride)
    db = ride.w
    db.sql("update trips set assigned_at = clock_timestamp() - interval '2 minutes'")
    db.sql("update fare_policies set fare_rule = '{}'")
    shown = ask(ride.client, db, "P2", "GET", "/calls/C-1042/cancellation-estimate")
    assert (shown["fee_krw"], shown["fee_reason"], shown["free_until"]) == (
        0,
        "FREE",
        None,
    )
    if free_button:
        choose(ride, read(ride))
    else:
        assert leave(db, trip_id=ride.trip)["fee_krw"] == 0
    assert not db.count("orders")
    assert (
        db.count(
            "trip_events", "event_type = 'PICKUP_CHANGE_FAILED' and reason = 'C-1042'"
        )
        == 1
    )


def test_control_ends_during_request_window(ride, monkeypatch):  # noqa: F811
    from test_dispatch_customer_api import post as send

    fail(ride)
    db = ride.w
    for _ in range(2):
        canceled_earlier(db, db.at("03:00:00"))
    db.sql("update zone_controls set ends_at = %s", db.at("13:15:30"))
    db.set("13:15:31")

    async def received_at(conn, started):
        return db.at("13:15:29"), db.at("13:15:31")

    monkeypatch.setattr(service, "_received_at", received_at)
    shown = ask(ride.client, db, "P2", "GET", "/calls/C-1042/cancellation-estimate")
    assert (shown["fee_krw"], shown["fee_reason"]) == (0, "FREE")
    assert shown["today_cancel_count"] == 2 and shown["will_be_restricted"] is False
    assert shown["restricted_until"] is None

    path = "/calls/C-1042/cancellations"
    body = {
        "reason": "CHANGE_OF_PLAN",
        "trip_id": ride.trip,
        "state_version": shown["state_version"],
        "confirmed_fee_krw": 2000,
    }
    send(ride.client, db, "P2", path, body, 409, "CANCEL_FEE_CHANGED")
    assert db.statuses()["C-1042"] == "CONFIRMED"
    body["confirmed_fee_krw"] = shown["fee_krw"]
    done = send(ride.client, db, "P2", path, body)
    assert done["call_status"] == "CANCELED"
    assert done["fee_krw"] == 0 and done["restricted_until"] is None
    assert db.sql(
        "select reason from trip_events where event_type = 'PICKUP_CHANGE_FAILED'"
    ) == [("C-1042",)]
    assert not db.count("orders") and not db.count("sanctions")
    db.call(
        "C-new",
        "PA-new",
        db.at("13:16:00"),
        None,
        [("P2-new", 0)],
        members={"P2-new": db.member("P2")},
    )
    assert limit(db, "P2", "C-new") == (2, False, None)


def test_new_pickup_keeps_the_original_assignment_time(ride):  # noqa: F811
    from test_dispatch_pickup_change_apply import confirmed

    db = ride.w
    db.sql("update trips set assigned_at = clock_timestamp() - interval '2 minutes'")
    confirmed(ride)
    assert estimate(db)["fee_reason"] == "ASSIGNED_CANCEL"
    assert leave(db, trip_id=ride.trip, confirmed_fee_krw=2000)["fee_krw"] == 2000


def test_driver_arrival_invalidates_the_free_late_estimate(api):
    [(pickup_at,)] = api.sql("select clock_timestamp() - interval '6 minutes'")
    trip = make_trip(api, [2], pickup_at=pickup_at)
    party = trip.calls[0]
    api.sql(
        "update trips set assigned_at = clock_timestamp() - interval '12 minutes'"
        " where trip_id = %s",
        trip.id,
    )
    api.sql(
        "update fare_policies set fare_rule = %s where policy_id ="
        " (select policy_id from calls where call_id = %s)",
        Jsonb(RULE),
        party.id,
    )
    path = f"/customer/calls/{party.id}/cancellation-estimate"
    token = party.people[0].token
    shown = api("GET", path, token)
    assert (shown["fee_reason"], shown["fee_krw"]) == ("DRIVER_LATE", 0)

    arrive(api, trip)
    post(
        api,
        trip,
        party,
        409,
        "STATE_VERSION_CONFLICT",
        state_version=shown["state_version"],
        confirmed_fee_krw=shown["fee_krw"],
    )
    assert api.sql(
        "select c.status, p.left_at from calls c join trip_parties p using (call_id)"
        " where p.trip_party_id = %s",
        party.party,
    ) == [("CONFIRMED", None)]
    assert not api.sql("select 1 from orders where trip_party_id = %s", party.party)
    assert not api.sql(
        "select 1 from trip_events where trip_id = %s and event_type = 'DRIVER_LATE'",
        trip.id,
    )

    updated = api("GET", path, token)
    assert updated["state_version"] > shown["state_version"]
    assert (updated["fee_reason"], updated["fee_krw"]) == ("ASSIGNED_CANCEL", 2000)


def charge(api, trip, payer):
    api.sql(
        "update trips set assigned_at = clock_timestamp() - interval '2 minutes' where trip_id = %s",
        trip.id,
    )
    api.sql(
        "update fare_policies set fare_rule = %s where policy_id = (select policy_id from calls where call_id = %s)",
        Jsonb(RULE),
        trip.calls[0].id,
    )
    done = post(api, trip, trip.calls[0], token=payer.token, confirmed_fee_krw=2000)
    assert done["fee_krw"] == 2000
    [(share, ride_id, amount, status)] = api.sql(
        "select share_id, ride_id, cancel_fee, s.status from order_shares s join orders using (order_id)"
        " join trip_parties using (trip_party_id) where trip_id = %s",
        trip.id,
    )
    assert (ride_id, amount, status) == (payer.ride, 2000, "UNPAID")
    return share


def pay(api, payer, share):
    api(
        "POST",
        f"/customer/order-shares/{share}/payments",
        payer.token,
        201,
        headers=key(),
        json={"method_id": payer.card, "confirmed_amount_krw": 2000},
    )


def test_only_the_current_representative_owes_and_can_pay_before_calling_again(api):
    trip = make_trip(api, [2, 2])
    other, payer = trip.people
    api.sql(
        "update trip_parties set current_rep_id = %s where trip_id = %s",
        payer.participant,
        trip.id,
    )
    for person in trip.people:
        person.card = add_card(api, person.id)
        api.sql(
            "update members set phone_verified = true, identity_verified = true where member_id = %s",
            person.id,
        )
    share = charge(api, trip, payer)
    request_call(api, other, solo(api, other))
    request_call(api, payer, solo(api, payer), 409, "UNPAID_SHARE_EXISTS")
    pay(api, payer, share)
    request_call(api, payer, solo(api, payer))


def test_paid_cancellation_does_not_change_the_remaining_party_fare(api, work):  # noqa: F811
    trips = []
    for paid in (False, True):
        trip = make_trip(api, [2], [2])
        left, stayed = trip.calls
        for party in trip.calls:
            api.sql(
                "update parties set mode = 'EXTERNAL_POOL' where party_id = (select party_id from calls where call_id = %s)",
                party.id,
            )
            api.sql(
                "update calls set mode = 'EXTERNAL_POOL' where call_id = %s", party.id
            )
        if paid:
            payer = left.people[0]
            payer.card = add_card(api, payer.id)
            pay(api, payer, charge(api, trip, payer))
        else:
            assert post(api, trip, left)["fee_krw"] == 0
        arrive(api, trip)
        board(api, trip, stayed)
        start(api, trip)
        alight(api, trip, stayed.people, 2, 12000)
        complete(api, trip, 12000)
        trips.append(trip)
    work()
    free, paid = trips
    assert settled(api, free) == {1: (12000, False)}
    assert settled(api, paid) == {0: (2000, False), 1: (12000, False)}
