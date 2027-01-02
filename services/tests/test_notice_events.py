import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from test_boarding import add, make_call, make_shift, person
from test_trips import alight, arrive, interrupt, make_trip, riding

NOTICES = "/customer/me/notifications"


class FakeRedis:
    def __init__(self):
        self.sent = []

    async def publish(self, channel, text):
        self.sent.append(text)


def connect(api):
    return psycopg.AsyncConnection.connect(api.conn.info.dsn, password=api.conn.info.password, autocommit=True, options="-c statement_timeout=5s")


def publish(api):
    from core.outbox import publish_pending

    async def go():
        r = FakeRedis()
        async with await connect(api) as conn:
            while await publish_pending(conn, r):
                pass
        return len(r.sent)
    return asyncio.run(go())


def emit(api, event, call_id, data=None, dedupe_key=None, scope="CALL"):
    from core.outbox import add_event

    async def go():
        async with await connect(api) as conn:
            await add_event(conn, event, scope, call_id, data or {}, dedupe_key=dedupe_key)
    asyncio.run(go())


def notices(api, p):
    return [(n["event_type"], n["category"], n["title"], n["target"]) for n in api("GET", NOTICES, p.token)["items"]]


def propose(api, status="REP_PENDING", seconds=45):
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return add(api, "proposals", status=status, expires_at=expires_at, pickup_at=expires_at, route_plan="{}", entrance="동문")


def call_target(call):
    return {"type": "CALL", "id": call.id}


def test_arrival_reaches_everyone_in_the_calls_once(api):
    x = make_trip(api, [2, 2], [3])
    stranger = person(api, "customer")
    arrive(api, x)
    publish(api)
    api.sql("update outbox set published_at = null where event_type = 'driver.arrived' and entity_key = %s", x.calls[0].id)
    publish(api)
    for call in x.calls:
        for p in call.people:
            assert notices(api, p) == [("driver.arrived", "DISPATCH", "기사님이 승차 지점에 도착했어요", call_target(call))]
    assert notices(api, stranger) == []
    assert api.sql("select count(*) from notices where driver_id = %s", x.driver.id) == [(0,)]


def test_interruption_reaches_only_people_still_on_board(api):
    x = riding(api, [2, 3], [2])
    early, late = x.calls[0].people
    gone = x.calls[1].people[0]
    alight(api, x, [early], 2, 9000)
    alight(api, x, [gone], 2, 9000)
    interrupt(api, x, 12000)
    publish(api)
    assert notices(api, late)[0] == ("trip.interrupted", "TRIP", "운행이 중단됐어요", call_target(x.calls[0]))
    for p in (early, gone):
        assert "trip.interrupted" not in [n[0] for n in notices(api, p)]


def test_proposal_asks_the_representative_and_tells_the_party(api):
    call = make_call(api, 2)
    rep, member = call.people
    emit(api, "proposal.created", call.id, {"proposal_id": propose(api)})
    publish(api)
    assert notices(api, rep) == [("proposal.created", "DISPATCH", "함께 탈 일행을 찾았어요. 시간 안에 답해 주세요", call_target(call))]
    assert notices(api, member) == [("proposal.created", "DISPATCH", "함께 탈 일행을 찾았어요", call_target(call))]


@pytest.mark.parametrize("status, seconds", [("REP_PENDING", -5), ("DRIVER_PENDING", 45), ("CLOSED", 45)])
def test_proposal_that_no_longer_waits_for_an_answer_is_not_announced(api, status, seconds):
    call = make_call(api, 1)
    emit(api, "proposal.created", call.id, {"proposal_id": propose(api, status, seconds)})
    publish(api)
    assert notices(api, call.people[0]) == []


@pytest.mark.parametrize("status, call_status, expected", [
    ("REP_PENDING", "REQUESTED", []), ("DRIVER_PENDING", "REQUESTED", []), ("CLOSED", "CANCELED", []),
    ("CLOSED", "REQUESTED", ["이번 조합이 무산됐어요"])])
def test_only_a_closed_proposal_of_a_live_call_is_announced(api, status, call_status, expected):
    call = make_call(api, 1)
    api.sql("update calls set status = %s where call_id = %s", call_status, call.id)
    emit(api, "proposal.updated", call.id, {"status": status})
    publish(api)
    assert [n[2] for n in notices(api, call.people[0])] == expected


@pytest.mark.parametrize("event, title", [
    ("dispatch.assigned", "택시가 배정됐어요"), ("call.unmatched", "택시를 찾지 못했어요"), ("message.received", "기사님이 메시지를 보냈어요")])
def test_titles(api, event, title):
    call = make_call(api, 1)
    emit(api, event, call.id, {"body": "비밀 내용"})
    publish(api)
    assert notices(api, call.people[0]) == [(event, "DISPATCH", title, call_target(call))]


def test_same_event_saved_twice_makes_one_notice(api):
    call = make_call(api, 1)
    key = uuid.uuid4().hex
    for _ in range(2):
        emit(api, "dispatch.assigned", call.id, dedupe_key=key)
        publish(api)
    assert len(notices(api, call.people[0])) == 1


def test_people_who_left_the_party_are_skipped(api):
    call = make_call(api, 2)
    rep, left = call.people
    api.sql("update party_members set invite_status = 'CANCELED' where participant_id = %s", left.participant)
    emit(api, "dispatch.assigned", call.id)
    publish(api)
    assert (len(notices(api, rep)), notices(api, left)) == (1, [])


def delivery(api, owner, user_id):
    return api.sql(f"select channel, result, sent_at from notices where {owner} = %s", user_id)


def test_dispatch_notice_waits_to_be_pushed(api):
    call = make_call(api, 1)
    emit(api, "dispatch.assigned", call.id)
    publish(api)
    assert delivery(api, "member_id", call.people[0].id) == [("PUSH", "PENDING", None)]


@pytest.mark.parametrize("event, is_riding, expected", [
    ("dispatch.assigned", False, ("APP", "SENT", None)), ("trip.interrupted", True, ("PUSH", "PENDING", None))])
def test_dispatch_setting_keeps_the_list_but_stops_the_push(api, event, is_riding, expected):
    call = make_call(api, 1)
    p = call.people[0]
    api("PATCH", "/customer/me/notification-preferences", p.token, json={"is_dispatch_enabled": False})
    emit(api, event, call.id, {"participant_ids": [p.participant]} if is_riding else None)
    publish(api)
    assert (len(notices(api, p)), delivery(api, "member_id", p.id)) == (1, [expected])


@pytest.mark.parametrize("event, title", [
    ("dispatch.requested", "새 배차 요청이 왔어요. 시간 안에 답해 주세요"), ("dispatch.assigned", "배차가 확정됐어요")])
def test_driver_gets_requests_and_assignments(api, event, title):
    driver, other = make_shift(api), make_shift(api)
    emit(api, event, driver.shift, scope="SHIFT")
    publish(api)
    saved = "select title, target_type, target_id from notices where driver_id = %s"
    assert api.sql(saved, driver.id) == [(title, None, None)] and api.sql(saved, other.id) == []
    assert delivery(api, "driver_id", driver.id) == [("PUSH", "PENDING", None)]


def test_other_events_make_no_notice(api):
    call = make_call(api, 1)
    emit(api, "dispatch.searching", call.id)
    driver = make_shift(api)
    emit(api, "driver.arrived", driver.shift, scope="SHIFT")
    publish(api)
    assert notices(api, call.people[0]) == [] == delivery(api, "driver_id", driver.id)


def test_a_locked_member_does_not_stop_events_or_other_notices(api):
    busy, free = make_call(api, 1), make_call(api, 1)
    for call in (busy, free):
        emit(api, "dispatch.assigned", call.id)
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other:
        other.execute("select 1 from members where member_id = %s for update", (busy.people[0].id,))
        started = time.monotonic()
        publish(api)
        assert time.monotonic() - started < 4
    assert (len(notices(api, free.people[0])), notices(api, busy.people[0])) == (1, [])
    assert api.sql("select count(*) from outbox where published_at is null") == [(0,)]


def test_review_result_reaches_the_driver(api):
    driver = make_shift(api)
    emit(api, "application.reviewed", driver.id, {"status": "REJECTED"}, scope="DRIVER")
    publish(api)
    assert api.sql("select category, title, channel, result, member_id, target_type from notices where driver_id = %s", driver.id) \
        == [("CASE", "등록 심사 결과가 나왔어요. 앱에서 확인해 주세요", "PUSH", "PENDING", None, None)]
