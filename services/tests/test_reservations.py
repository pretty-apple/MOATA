"""일반·모범 당일 예약. 시각에 따라 결과가 바뀌지 않게 지금을 오늘 정오(한국 시간)로 둔다."""

from datetime import datetime, timedelta, timezone
from itertools import count
from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb
from test_boarding import POINT, add, assign, events, key, make_shift, person
from test_fare_estimates import road, rule  # noqa: F401
from test_payment_calls import add_card
from test_payments import together

from accounts.customer import KOREA
from fares.estimates import meter_fare
from reservations import service

numbers = count(500000)
PATH = "/customer/reservations"
NOON = datetime.now(KOREA).replace(hour=12, minute=0, second=0, microsecond=0)
FROM = {"name": "잠실", "address": "송파구 1", "lat": 37.5154, "lng": 127.0731}
TO = {"name": "문정", "address": "송파구 2", "lat": 37.4952, "lng": 127.1144}
VIA = {"name": "석촌", "address": "송파구 3", "lat": 37.505, "lng": 127.1}


def fare(at, taxi_type="MEDIUM"):
    return meter_fare(rule().meters[taxi_type], 8000, 1152, at)


@pytest.fixture(autouse=True)
def noon(monkeypatch, road):  # noqa: F811
    async def clock(conn):
        return NOON

    monkeypatch.setattr("test_boarding.numbers", numbers)
    monkeypatch.setattr("reservations.service.clock", clock)


@pytest.fixture
def me(api):
    who = person(api, "customer")
    who.card = add_card(api, who.id)
    return who


def at(hours):
    return (NOON + timedelta(hours=hours)).isoformat()


def book(api, who, status=201, error=None, headers=None, **body):
    return api(
        "POST",
        PATH,
        who.token,
        status,
        error,
        headers=headers or key(),
        json={
            "origin": FROM,
            "destination": TO,
            "scheduled_at": at(3),
            "taxi_type": "MEDIUM",
            "headcount": 2,
            "method_id": who.card,
            **body,
        },
    )


def edit(api, who, booked, status=200, error=None, **body):
    path = f"{PATH}/{booked['reservation_id']}"
    body = {"confirmed_fare_estimate_krw": fare(NOON), **body}
    return api("PATCH", path, who.token, status, error, json=body)


def cancel(api, who, booked, fee, status=200, error=None, headers=None):
    return api(
        "POST",
        f"{PATH}/{booked['reservation_id']}/cancellations",
        who.token,
        status,
        error,
        headers=headers or key(),
        json={"reason": "CHANGE_OF_PLAN", "confirmed_fee_krw": fee},
    )


def look(api, who, booked):
    return api("GET", f"{PATH}/{booked['reservation_id']}", who.token)


def get_call(api, booked, columns):
    return api.sql(
        f"select {columns} from calls where call_id = %s", booked["call_id"]
    )[0]


def confirm(api, booked):
    """기사가 정해진 예약."""
    driver = make_shift(api)
    [(participant,)] = api.sql(
        "select participant_id from party_members join calls using (party_id) where"
        " call_id = %s",
        booked["call_id"],
    )
    rider = SimpleNamespace(participant=participant)
    call = SimpleNamespace(id=booked["call_id"], people=[rider])
    trip = assign(api, call, driver)
    api.sql(
        "update shifts set duty_status = 'ASSIGNED' where shift_id = %s", driver.shift
    )
    api.sql("update calls set status = 'CONFIRMED' where call_id = %s", call.id)
    return SimpleNamespace(trip=trip, driver=driver, ride=rider.ride)


def test_reservation_is_saved_as_a_call(api, me):
    headers = key()
    booked = book(api, me, headers=headers, via=VIA)
    assert booked["reservation_id"].startswith("rsv_")
    assert booked == {
        "reservation_id": booked["reservation_id"],
        "call_id": booked["call_id"],
        "status": "REQUESTED",
        "scheduled_at": (NOON + timedelta(hours=3))
        .astimezone(timezone.utc)
        .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "origin": FROM,
        "destination": TO,
        "via": VIA,
        "taxi_type": "MEDIUM",
        "headcount": 2,
        "fare_estimate_krw": fare(NOON),
        "booking_fee_krw": 2000,
    }
    assert book(api, me, headers=headers, via=VIA) == booked
    book(api, me, 409, "IDEMPOTENCY_KEY_REUSED", headers, headcount=1)
    # 배차는 wait_limit_at이 접수 시각 + wait_limit분일 때만 호출을 받는다
    assert api.sql(
        "select mode, payment_type, wait_limit, wait_limit_at = requested_at +"
        " wait_limit * interval '1 minute', wait_limit_at = scheduled_at, ready_at ="
        " scheduled_at from calls join call_conditions using (call_id) where call_id ="
        " %s",
        booked["call_id"],
    ) == [("SOLO", "CARD", 180, True, True, True)]


def test_fare_uses_the_reserved_time(api, me, road):  # noqa: F811
    booked = book(api, me, scheduled_at=at(11), taxi_type="DELUXE")  # 밤 11시 할증
    late = NOON + timedelta(hours=11)
    assert booked["fare_estimate_krw"] == fare(late, "DELUXE") > fare(NOON, "DELUXE")
    assert road.asked[0].depart_at == late
    seen = api(
        "GET",
        "/customer/route-estimates",
        me.token,
        params={
            "origin_lat": FROM["lat"],
            "origin_lng": FROM["lng"],
            "dest_lat": TO["lat"],
            "dest_lng": TO["lng"],
            "depart_at": at(11),
        },
    )
    prices = {o["taxi_type"]: o["fare_estimate_krw"] for o in seen["options"]}
    assert prices["DELUXE"] == booked["fare_estimate_krw"]


@pytest.mark.parametrize("hours", [-1, 0, 9 / 60, 12, 24])
def test_only_today_from_ten_minutes_later(api, me, hours):
    book(api, me, 422, "INVALID_SCHEDULED_AT", scheduled_at=at(hours))
    assert api("GET", PATH, me.token)["total_count"] == 0


def test_edges_of_the_day_are_allowed(api, me):
    book(api, me, scheduled_at=at(10 / 60))
    book(api, me, scheduled_at=at(11 + 59 / 60))


@pytest.mark.parametrize(
    "body",
    [
        {"taxi_type": "DELUXE", "via": VIA},
        {"taxi_type": "LARGE"},
        {"headcount": 0},
        {"headcount": 5},
        {"method_id": None},
        {"scheduled_at": "2026-12-28T12:00:00"},
        {"parent_call_id": "call_none"},
    ],
)
def test_wrong_requests(api, me, body):
    book(api, me, 400, "INVALID_REQUEST", **body)


def test_someone_elses_card_saves_nothing(api, me):
    other = add_card(api, person(api, "customer").id)
    book(api, me, 404, "PAYMENT_METHOD_NOT_FOUND", method_id=other)
    assert api("GET", PATH, me.token)["total_count"] == 0


def test_unpaid_or_restricted_members_cannot_book(api, me):
    booked = book(api, me)
    confirm(api, booked)
    cancel(api, me, booked, 2000)
    book(api, me, 409, "UNPAID_SHARE_EXISTS")
    limited = person(api, "customer")
    limited.card = add_card(api, limited.id)
    add(
        api,
        "sanctions",
        member_id=limited.id,
        source_type="AUTO",
        action="CALL_LIMIT",
        reason="반복 미탑승",
        status="ACTIVE",
        starts_at=NOON - timedelta(hours=1),
    )
    book(api, limited, 403, "CALL_RESTRICTED")


def test_follow_up_is_made_once(api, me):
    first = book(api, me)
    book(api, me, 400, "INVALID_REQUEST", parent_call_id=first["call_id"])
    cancel(api, me, first, 0)
    stranger = person(api, "customer")
    stranger.card = add_card(api, stranger.id)
    book(api, stranger, 400, "INVALID_REQUEST", parent_call_id=first["call_id"])
    again = book(api, me, parent_call_id=first["call_id"])
    assert get_call(api, again, "parent_call_id") == (first["call_id"],)
    assert book(api, me, parent_call_id=first["call_id"]) == again


def test_list_is_mine_in_time_order(api, me):
    late, soon = book(api, me, scheduled_at=at(5)), book(api, me, scheduled_at=at(1))
    cancel(api, me, late, 0)
    items = api("GET", PATH, me.token)["items"]
    assert [i["reservation_id"] for i in items] == [
        soon["reservation_id"],
        late["reservation_id"],
    ]
    left = api("GET", PATH, me.token, params={"status": "REQUESTED"})["items"]
    assert left == [soon]
    assert api("GET", PATH, person(api, "customer").token)["total_count"] == 0
    api("GET", PATH, me.token, 400, "INVALID_REQUEST", params={"status": "OPEN"})


def test_detail_before_and_after_a_driver_is_found(api, me):
    booked = book(api, me)
    seen = look(api, me, booked)
    assert seen["trip_id"] is None and seen["fail_reason"] is None
    assert seen["cancel_fee_krw"] == 0
    x = confirm(api, booked)
    seen = look(api, me, booked)
    assert (seen["status"], seen["trip_id"]) == ("CONFIRMED", x.trip.id)
    # 승차 구역이 출발지와 같은 자리라 걸을 시간이 없다
    assert seen["leave_at"] == booked["scheduled_at"]
    path, other = f"{PATH}/{booked['reservation_id']}", person(api, "customer").token
    api("GET", path, other, 404, "RESERVATION_NOT_FOUND")
    api("GET", f"{PATH}/rsv_none", me.token, 404, "RESERVATION_NOT_FOUND")


def test_detail_tells_the_fee_to_cancel_now(api, me):
    """앱이 보여 주고 확인받을 금액이다. 정책이 바뀌어도 맞아야 한다."""
    booked = book(api, me)
    confirm(api, booked)
    [(policy, terms)] = api.sql(
        "select policy_id, fare_rule from fare_policies join calls using (policy_id)"
        " where call_id = %s",
        booked["call_id"],
    )
    change = "update fare_policies set fare_rule = %s where policy_id = %s"
    api.sql(change, Jsonb({**terms, "cancel_fee_krw": 3000}), policy)
    try:
        assert look(api, me, booked)["cancel_fee_krw"] == 3000
        cancel(api, me, booked, 2000, 409, "CANCEL_FEE_CHANGED")
        assert cancel(api, me, booked, 3000)["fee_krw"] == 3000
    finally:
        api.sql(change, Jsonb(terms), policy)
    assert look(api, me, booked)["cancel_fee_krw"] is None


def test_failed_reservation_tells_why(api, me):
    booked = book(api, me)
    api.sql(
        "update calls set status = 'UNMATCHED' where call_id = %s", booked["call_id"]
    )
    assert look(api, me, booked)["fail_reason"] == "NO_DRIVER"
    cancel(api, me, booked, 0, 409, "RESERVATION_ALREADY_ENDED")


def test_change_restarts_the_search(api, me):
    booked = book(api, me)
    before = get_call(api, booked, "version, dispatch_generation")
    moved = {**TO, "name": "가락"}
    changed = edit(api, me, booked, scheduled_at=at(5), destination=moved)
    assert changed["destination"] == moved and changed["origin"] == FROM
    assert datetime.fromisoformat(changed["scheduled_at"]) == NOON + timedelta(hours=5)
    after = get_call(api, booked, "version, dispatch_generation")
    assert after == (before[0] + 1, before[1] + 1)
    assert api.sql(
        "select wait_limit, wait_limit_at = requested_at + wait_limit * interval '1"
        " minute', ready_at = scheduled_at from calls join call_conditions using"
        " (call_id) where call_id = %s",
        booked["call_id"],
    ) == [(300, True, True)]


def test_change_records_the_previous_pickup(api, me):
    booked = book(api, me)
    call_id = booked["call_id"]
    [(zone,)] = api.sql(
        "select zone_id from call_conditions where call_id = %s", call_id
    )
    edit(api, me, booked, scheduled_at=at(5), origin=VIA)
    [(before, after, reason, actor, detail)] = api.sql(
        "select before_status, after_status, reason, actor, detail::jsonb"
        " from call_events where call_id = %s",
        call_id,
    )
    assert before == after == "REQUESTED"
    assert (reason, actor) == ("RESERVATION_CHANGED", "CUSTOMER")
    assert datetime.fromisoformat(detail.pop("scheduled_at")) == NOON + timedelta(
        hours=3
    )
    assert detail == {"lat": FROM["lat"], "lng": FROM["lng"], "zone_id": zone}


def test_change_and_its_history_roll_back_together(api, me, monkeypatch):
    booked = book(api, me)

    async def fail(conn, origin):
        raise service._change_failed()

    monkeypatch.setattr(service, "_find_zone", fail)
    edit(api, me, booked, 409, "RESERVATION_CHANGE_FAILED", scheduled_at=at(5))
    assert api("GET", PATH, me.token)["items"] == [booked]
    assert not api.sql(
        "select 1 from call_events where call_id = %s", booked["call_id"]
    )


def test_failed_change_keeps_the_reservation(api, me, road):  # noqa: F811
    booked = book(api, me)
    edit(api, me, booked, 409, "FARE_ESTIMATE_CHANGED", scheduled_at=at(11))
    edit(api, me, booked, 422, "INVALID_SCHEDULED_AT", scheduled_at=at(20))
    edit(api, me, booked, 400, "INVALID_REQUEST")
    road.status = "NO_ROUTE"
    edit(api, me, booked, 409, "RESERVATION_CHANGE_FAILED", destination=VIA)
    road.status = "OK"
    stranger = person(api, "customer")
    edit(api, stranger, booked, 404, "RESERVATION_NOT_FOUND", scheduled_at=at(4))
    assert api("GET", PATH, me.token)["items"] == [booked]
    confirm(api, booked)
    edit(api, me, booked, 409, "RESERVATION_CHANGE_FAILED", scheduled_at=at(4))
    assert not api.sql(
        "select 1 from call_events where call_id = %s and reason = 'RESERVATION_CHANGED'",
        booked["call_id"],
    )


def test_cancel_before_a_driver_is_free(api, me):
    booked, headers = book(api, me), key()
    cancel(api, me, booked, 2000, 409, "CANCEL_FEE_CHANGED")
    done = cancel(api, me, booked, 0, headers=headers)
    assert done.pop("canceled_at").endswith("Z")
    assert done == {
        "reservation_id": booked["reservation_id"],
        "call_status": "CANCELED",
        "fee_krw": 0,
        "restricted_until": None,
    }
    cancel(api, me, booked, 0, headers=headers)
    assert api.sql(
        "select before_status, after_status, reason, actor from call_events where"
        " call_id = %s",
        booked["call_id"],
    ) == [("REQUESTED", "CANCELED", "CHANGE_OF_PLAN", "CUSTOMER")]
    assert [e[0] for e in events(api, booked["call_id"])] == ["call.canceled"]
    cancel(api, person(api, "customer"), booked, 0, 404, "RESERVATION_NOT_FOUND")


@pytest.mark.parametrize("is_open", [True, False], ids=["응답 대기", "시간 초과"])
def test_cancel_while_a_driver_is_asked(api, me, monkeypatch, is_open):
    """잡아 둔 칸과 기사 요청을 풀어 다른 호출이 쓰게 한다. 열려 있던 요청만 기사에게 한 번 알린다."""
    booked, driver = book(api, me), make_shift(api)
    call, now = booked["call_id"], datetime.now(timezone.utc)
    until = now + timedelta(minutes=5)
    api.sql(
        "update calls set wait_limit_at = %s where call_id = %s",
        now + timedelta(hours=1),
        call,
    )
    venue = add(api, "event_venues", name="잠실")
    zone = add(
        api, "zones", event_venue_id=venue, name="B", location=POINT, status="OPEN"
    )
    bay = add(api, "bays", zone_id=zone, bay_no="1", status="OPEN")
    api.sql(
        "insert into dispatch_pickup_policy (zone_id, pickup_point_id, stop_seconds,"
        " cutoff_lead_seconds, revision) values (%s, %s, 60, 0, 1)",
        zone,
        zone,
    )
    job = add(api, "dispatch_jobs", job_id=f"job-{call}", request_body=Jsonb({}))
    proposal = add(
        api,
        "proposals",
        pickup_at=until,
        expires_at=until,
        status="DRIVER_PENDING",
        route_plan=Jsonb({}),
        entrance="동문",
    )
    offer = {"solo_est": 15000, "pooled_est": 15000, "detour": 0, "wait": 0}
    add(api, "offer_parties", proposal_id=proposal, call_id=call, **offer)
    add(
        api,
        "dispatch_context",
        proposal_id=proposal,
        job_id=job,
        candidate_id="1",
        zone_id=zone,
        held_at=now,
        secure_by=until,
        quote_id="q",
        quote_until=until,
        snapshot=Jsonb({"route_plan": {}, "bay_id": bay}),
    )
    add(
        api,
        "dispatch_member_holds",
        member_id=me.id,
        proposal_id=proposal,
        call_id=call,
    )
    add(
        api,
        "reservations",
        bay_id=bay,
        proposal_id=proposal,
        start_at=until,
        end_at=until + timedelta(minutes=1),
        seat_count=2,
        status="HELD",
        expires_at=until,
    )
    [(vehicle,)] = api.sql(
        "select vehicle_id from shifts where shift_id = %s", driver.shift
    )
    add(
        api,
        "driver_requests",
        proposal_id=proposal,
        shift_id=driver.shift,
        driver_id=driver.id,
        vehicle_id=vehicle,
        attempt_no=1,
        requested_at=now,
        expires_at=until,
    )
    api.sql(
        "update calls set status = 'PROVISIONAL', active_proposal_id = %s where"
        " call_id = %s",
        proposal,
        call,
    )
    if not is_open:
        api.sql(
            "update driver_requests set closed_at = %s, close_reason = 'TIMEOUT' where"
            " proposal_id = %s",
            now,
            proposal,
        )

    def told():
        return api.sql(
            "select state_version, array(select payload->>'reason' from outbox where"
            " entity_kind = 'SHIFT' and entity_key = shift_id and event_type ="
            " 'dispatch.request_closed') from shifts where shift_id = %s",
            driver.shift,
        )[0]

    def kept():
        """제안 · 칸 · 회원 점유와 기사 요청의 지금 상태."""
        return api.sql(
            "select p.status, p.close_reason, r.status, d.closed_at, h.member_id from"
            " proposals p join reservations r using (proposal_id) join driver_requests"
            " d using (proposal_id) left join dispatch_member_holds h using"
            " (proposal_id) where proposal_id = %s",
            proposal,
        )

    async def crash(*args):
        raise RuntimeError

    before, held = told(), kept()
    assert held[0][:3] == ("DRIVER_PENDING", None, "HELD") and held[0][4] == me.id
    with monkeypatch.context() as patch:
        patch.setattr("dispatch.repository.release_benefits", crash)
        cancel(api, me, booked, 0, 500, "INTERNAL_SERVER_ERROR")
    assert told() == before and get_call(api, booked, "status") == ("PROVISIONAL",)
    assert kept() == held and (held[0][3] is None) == is_open

    done = cancel(api, me, booked, 0)
    assert done["fee_krw"] == 0
    after = (before[0] + is_open, ["CALL_CANCELED"] * is_open)
    assert before[1] == [] and told() == after
    assert cancel(api, me, booked, 0) == done and told() == after
    assert get_call(api, booked, "status, active_proposal_id") == ("CANCELED", None)
    assert api.sql(
        "select p.status, p.close_reason, r.status, d.close_reason, d.closed_at is not"
        " null from proposals p join reservations r using (proposal_id) join"
        " driver_requests d using (proposal_id) where proposal_id = %s",
        proposal,
    ) == [
        (
            "CLOSED",
            "CALL_CANCELED",
            "RELEASED",
            "CALL_CANCELED" if is_open else "TIMEOUT",
            True,
        )
    ]
    assert not api.sql(
        "select 1 from dispatch_member_holds where proposal_id = %s", proposal
    )


def test_cancel_after_a_driver_is_found_costs_2000(api, me):
    booked = book(api, me)
    x = confirm(api, booked)
    cancel(api, me, booked, 0, 409, "CANCEL_FEE_CHANGED")
    assert get_call(api, booked, "status") == ("CONFIRMED",)
    done = cancel(api, me, booked, 2000)
    assert done["fee_krw"] == 2000
    assert cancel(api, me, booked, 2000) == done  # 새 키로 다시 눌러도 한 번만 받는다
    assert api.sql(
        "select t.status, s.duty_status, y.left_at is not null, r.status from trips t"
        " join shifts s using (shift_id) join trip_parties y using (trip_id) join"
        " reservations r on r.proposal_id = t.final_proposal_id where trip_id = %s",
        x.trip.id,
    ) == [("CANCELED", "ONLINE", True, "RELEASED")]
    assert [e[0] for e in events(api, x.driver.shift)] == ["trip.canceled"]
    assert api.sql(
        "select final_fare, o.status, amount, effective_amount, cancel_fee,"
        " booking_fee, s.status, settlement_status from order_shares s join orders o"
        " using (order_id) where ride_id = %s",
        x.ride,
    ) == [(2000, "BILLED", 2000, 2000, 2000, 0, "UNPAID", "BILLED")]


def test_simultaneous_cancels_charge_once(api, me):
    booked = book(api, me)
    x = confirm(api, booked)
    done = together(*[lambda: cancel(api, me, booked, 2000)] * 4)
    assert {d["fee_krw"] for d in done} == {2000}
    assert api.sql(
        "select count(*) from order_shares where ride_id = %s", x.ride
    ) == [(1,)]


def test_cancel_fee_can_be_paid(api, me, monkeypatch):
    from payments import pg

    monkeypatch.setattr(pg, "FAKE", True)
    booked = book(api, me)
    x = confirm(api, booked)
    cancel(api, me, booked, 2000)
    receipt = api("GET", f"/customer/trips/{x.trip.id}/receipt", me.token)
    assert receipt["cancel_fee_krw"] == receipt["payable_krw"] == 2000
    assert receipt["segments"] == [] and receipt["total_fare_krw"] == 0
    fares = api("GET", f"/driver/trips/{x.trip.id}/fares", x.driver.token)
    assert not fares["is_settled"] and fares["parties"] == []
    assert fares["total_fare_krw"] == 0
    [(share,)] = api.sql("select share_id from order_shares where ride_id = %s", x.ride)
    mine = api("GET", f"/customer/order-shares/{share}/breakdown", me.token)
    assert mine["payable_amount_krw"] == 2000
    paid = api(
        "POST",
        f"/customer/order-shares/{share}/payments",
        me.token,
        201,
        headers=key(),
        json={"method_id": me.card, "confirmed_amount_krw": 2000},
    )
    path = f"/customer/payments/{paid['payment_id']}/receipt"
    assert api("GET", path, me.token)["party_passenger_count"] == 0


@pytest.mark.parametrize(
    "call, trip", [("CONFIRMED", "IN_PROGRESS"), ("BOARDED", "ASSIGNED")]
)
def test_cannot_cancel_after_departure(api, me, call, trip):
    booked = book(api, me)
    x = confirm(api, booked)
    api.sql("update calls set status = %s where call_id = %s", call, booked["call_id"])
    api.sql("update trips set status = %s where trip_id = %s", trip, x.trip.id)
    cancel(api, me, booked, 2000, 409, "TRIP_ALREADY_STARTED")
    api.sql("update trips set status = 'CANCELED' where trip_id = %s", x.trip.id)
