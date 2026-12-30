import uuid
from datetime import datetime, timedelta, timezone
from itertools import count

import pytest
from test_boarding import POINT, add, assign, board, make_call, make_shift, person, ride  # noqa: F401

HOUR = timedelta(hours=1)
KEYS = {"call", "active_proposal", "trip", "pickup", "my_ride", "my_share", "server_time"}
numbers = count(200000)


@pytest.fixture(autouse=True)
def own_numbers(monkeypatch):
    monkeypatch.setattr("test_boarding.numbers", numbers)


def now():
    return datetime.now(timezone.utc)


def z(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def current(api, who, status=200, error=None):
    return api("GET", "/customer/calls/current", who.token, status, error)


def still(data):
    return {k: v for k, v in data.items() if k != "server_time"}


def call_of(api, status, size=1):
    call = make_call(api, size)
    api.sql("update calls set status = %s where call_id = %s", status, call.id)
    return call


def conditions(api, call, **kw):
    add(api, "call_conditions", **{"call_id": call.id, "ready_at": now(), "headcount": 3, "taxi_type": "MEDIUM", "gender_rule": "ANY",
                                   "max_size": 4, "walk_limit": 10, "wait_limit": 15, "detour_limit": 10, **kw})


def propose(api, call, status="REP_PENDING", expires_at=None):
    proposal = add(api, "proposals", pickup_at=now() + HOUR, expires_at=expires_at or now() + HOUR, status=status, route_plan="{}", entrance="동문")
    add(api, "offer_parties", proposal_id=proposal, call_id=call.id, rep_id=call.people[0].participant, solo_est=15000, pooled_est=9000, detour=0, wait=0)
    return proposal


def snapshot(api, call):
    return [api.sql(q, call.id) for q in (
        "select c::text from calls c where call_id = %s",
        "select p::text from proposals p join offer_parties o using (proposal_id) where o.call_id = %s order by p.proposal_id",
        "select o::text from offer_parties o where call_id = %s order by offer_party_id",
        "select count(*) from dispatch_events where call_id = %s",
        "select count(*) from call_events where call_id = %s")] + [api.sql("select count(*) from outbox")]


def move(api, call):
    api.sql("update trips set status = 'CANCELED' where trip_id in (select trip_id from trip_parties where call_id = %s)", call.id)
    api.sql("update trip_parties set left_at = now() where call_id = %s", call.id)
    api.sql("update calls set state_version = state_version + 1 where call_id = %s", call.id)
    return assign(api, call, make_shift(api))


def test_nothing_in_progress(api):
    assert current(api, person(api, "customer")) is None
    api("GET", "/customer/calls/current", None, 401, "UNAUTHORIZED")
    current(api, person(api, "driver"), 401, "UNAUTHORIZED")


@pytest.mark.parametrize("status", ["COMPLETED", "CANCELED", "UNMATCHED", "NO_SHOW"])
def test_ended_call_is_not_shown(api, status):
    assert current(api, call_of(api, status).people[0]) is None


def test_waiting_call_has_only_the_call(api):
    call = call_of(api, "REQUESTED")
    conditions(api, call)
    api.sql("update calls set state_version = 7, version = 3 where call_id = %s", call.id)
    data = current(api, call.people[0])
    requested_at = api.sql("select requested_at from calls where call_id = %s", call.id)[0][0]
    assert set(data) == KEYS
    assert still(data) == {
        "call": {"call_id": call.id, "mode": "PARTY_ONLY", "status": "REQUESTED",
                 "origin": {"name": "잠실", "address": None, "lat": 37.5154, "lng": 127.0731}, "destination": None, "headcount": 3,
                 "requested_at": z(requested_at), "wait_limit_at": z(requested_at + timedelta(minutes=15)), "state_version": 7},
        "active_proposal": None, "trip": None, "pickup": None, "my_ride": None, "my_share": None}
    limit = now() + HOUR
    api.sql("update calls set wait_limit_at = %s where call_id = %s", limit, call.id)
    assert current(api, call.people[0])["call"]["wait_limit_at"] == z(limit)


def test_call_without_conditions_counts_the_party(api):
    call = call_of(api, "REQUESTED", 3)
    api.sql("update party_members set invite_status = 'PENDING' where participant_id = %s", call.people[2].participant)
    seen = current(api, call.people[0])["call"]
    assert (seen["headcount"], seen["wait_limit_at"]) == (2, None)
    assert current(api, call.people[2]) is None


def test_proposal_waiting_for_an_answer(api):
    call = call_of(api, "REQUESTED")
    expires_at = now() + HOUR
    proposal = propose(api, call, expires_at=expires_at)
    seen = current(api, call.people[0])
    assert seen["active_proposal"] == {"proposal_id": proposal, "status": "REP_PENDING", "expires_at": z(expires_at), "decision": None}
    assert (seen["trip"], seen["pickup"], seen["my_ride"]) == (None, None, None)


@pytest.mark.parametrize("status, left", [("REP_PENDING", -HOUR), ("CLOSED", HOUR), ("HELD", HOUR), ("DRIVER_PENDING", HOUR), ("CONFIRMED", HOUR)])
def test_other_proposals_are_not_shown_or_closed(api, status, left):
    call = call_of(api, "REQUESTED")
    propose(api, call, status, now() + left)
    before = snapshot(api, call)
    assert current(api, call.people[0])["active_proposal"] is None
    assert snapshot(api, call) == before


def test_deadline_and_server_time_use_one_database_clock(api, monkeypatch):
    from calls import service
    call = call_of(api, "REQUESTED")
    propose(api, call, expires_at=now() + HOUR)
    assert current(api, call.people[0])["active_proposal"]
    monkeypatch.setattr(service, "CALL", service.CALL.replace("clock_timestamp()", "clock_timestamp() + interval '2 hours'"))
    seen = current(api, call.people[0])
    assert seen["active_proposal"] is None and seen["server_time"] > z(now() + HOUR)


def test_decision_counts_only_for_this_version(api):
    call = call_of(api, "PROVISIONAL")
    proposal = propose(api, call)
    api.sql("update offer_parties set decision = 'ACCEPTED', replied_at = now() where proposal_id = %s", proposal)
    add(api, "dispatch_events", proposal_id=proposal, call_id=call.id, kind="REP_ACCEPTED", actor="CUSTOMER", version=1)
    assert current(api, call.people[0])["active_proposal"]["decision"] == "ACCEPTED"
    api.sql("update proposals set version = 2 where proposal_id = %s", proposal)
    assert current(api, call.people[0])["active_proposal"]["decision"] is None


def test_old_proposal_does_not_hide_the_one_held_now(api):
    call = call_of(api, "PROVISIONAL")
    old = propose(api, call, "CONFIRMED", now() + 3 * HOUR)
    new = propose(api, call)
    api.sql("update calls set active_proposal_id = %s where call_id = %s", new, call.id)
    api.sql("update offer_parties set decision = 'ACCEPTED', replied_at = now() where proposal_id = any(%s)", [old, new])
    add(api, "dispatch_events", proposal_id=new, call_id=call.id, kind="REP_ACCEPTED", actor="CUSTOMER", version=1)
    seen = current(api, call.people[0])["active_proposal"]
    assert (seen["proposal_id"], seen["status"], seen["decision"]) == (new, "REP_PENDING", "ACCEPTED")
    api.sql("update proposals set version = 2 where proposal_id = %s", new)
    assert current(api, call.people[0])["active_proposal"]["decision"] is None
    api.sql("update proposals set status = 'DRIVER_PENDING' where proposal_id = %s", new)
    api.sql("update proposals set status = 'REP_PENDING' where proposal_id = %s", old)
    assert current(api, call.people[0])["active_proposal"] is None


def test_old_proposal_does_not_hide_a_new_one_from_matching(api):
    call = call_of(api, "REQUESTED")
    propose(api, call, "CONFIRMED", now() + 3 * HOUR)
    new = propose(api, call)
    assert current(api, call.people[0])["active_proposal"]["proposal_id"] == new


def test_assigned_call_has_everything(api, ride):  # noqa: F811
    x = ride()
    api.sql("update calls set mode = 'EXTERNAL_POOL', origin_name = '잠실종합운동장', origin_address = '서울 송파구 올림픽로 25' where call_id = %s", x.call.id)
    api.sql("update party_members set dropoff = 'SRID=4326;POINT(127.0276 37.4979)', dropoff_name = '강남역 11번 출구',"
            " dropoff_address = '서울 강남구 강남대로 지하396' where participant_id = %s", x.people[0].participant)
    before = snapshot(api, x.call)
    started = now().replace(microsecond=0)
    data = current(api, x.people[0])
    assert snapshot(api, x.call) == before
    assert z(started) <= data["server_time"] <= z(now())
    call = data["call"]
    assert (call["mode"], call["status"], call["headcount"]) == ("EXTERNAL_POOL", "CONFIRMED", 2)
    assert call["origin"] == {"name": "잠실종합운동장", "address": "서울 송파구 올림픽로 25", "lat": 37.5154, "lng": 127.0731}
    assert call["destination"] == {"name": "강남역 11번 출구", "address": "서울 강남구 강남대로 지하396", "lat": 37.4979, "lng": 127.0276}
    assert data["trip"] == {"trip_id": x.trip.id, "status": "ASSIGNED"}
    assert data["pickup"] == {"pickup_zone_id": x.trip.zone, "name": "B구역 · 동문", "bay_id": x.trip.bay, "bay_name": "3번 칸", "lat": 37.5154, "lng": 127.0731}
    assert data["my_ride"] == {"participant_id": x.people[0].participant, "status": "WAITING"}
    assert (data["active_proposal"], data["my_share"]) == (None, None)
    other = current(api, x.people[1])
    assert other["my_ride"]["participant_id"] == x.people[1].participant and other["call"]["destination"] is None


def test_started_trip_keeps_the_pickup(api, ride):  # noqa: F811
    x = ride()
    board(api, x, x.people)
    api.sql("update reservations set status = 'RELEASED' where bay_id = %s", x.trip.bay)
    api.sql("update trips set status = 'IN_PROGRESS', started_at = now() where trip_id = %s", x.trip.id)
    data = current(api, x.people[0])
    assert (data["call"]["status"], data["trip"]["status"], data["my_ride"]["status"]) == ("BOARDED", "IN_PROGRESS", "BOARDED")
    assert data["pickup"]["bay_id"] == x.trip.bay

    api.sql("update trip_passengers set status = 'ALIGHTED', alighted_at = now() where ride_id = %s", x.people[0].ride)
    data = current(api, x.people[0])
    assert (data["call"]["status"], data["trip"]["trip_id"], data["my_ride"]["status"]) == ("BOARDED", x.trip.id, "ALIGHTED")
    assert current(api, x.people[1])["my_ride"]["status"] == "BOARDED"


def test_missing_records_become_null(api, ride):  # noqa: F811
    x = ride()
    full = still(current(api, x.people[0]))
    api.sql("delete from trip_passengers where ride_id = %s", x.people[0].ride)
    assert still(current(api, x.people[0])) == {**full, "my_ride": None}
    api.sql("delete from reservations where bay_id = %s", x.trip.bay)
    assert still(current(api, x.people[0])) == {**full, "my_ride": None, "pickup": None}


def test_reassigned_call_shows_the_new_trip(api, ride):  # noqa: F811
    x = ride()
    api.sql("update trips set status = 'CANCELED' where trip_id = %s", x.trip.id)
    data = current(api, x.people[0])
    assert (data["trip"], data["pickup"], data["my_ride"]) == (None, None, None)
    api.sql("update trips set status = 'ASSIGNED' where trip_id = %s", x.trip.id)
    api.sql("update trip_parties set left_at = now() where trip_party_id = %s", x.trip.party)
    assert current(api, x.people[0])["trip"] is None
    new = move(api, x.call)
    data = current(api, x.people[0])
    assert (data["trip"]["trip_id"], data["pickup"]["bay_id"]) == (new.id, new.bay)


def test_reassignment_during_the_read_is_not_mixed(api, ride, monkeypatch):  # noqa: F811
    from calls import service
    x, read, moved = ride(), service.row, []
    board(api, x, x.people[:1])
    before = still(current(api, x.people[0]))

    async def pause(conn, query, *values):
        if query != service.CALL and not moved:
            moved.append(move(api, x.call))
        return await read(conn, query, *values)
    monkeypatch.setattr(service, "row", pause)
    assert still(current(api, x.people[0])) == before
    after = current(api, x.people[0])
    assert (after["trip"]["trip_id"], after["pickup"]["bay_id"], after["my_ride"]["status"]) == (moved[0].id, moved[0].bay, "WAITING")
    assert after["call"]["state_version"] == before["call"]["state_version"] + 1


def test_the_ride_happening_now_comes_first(api):
    me, calls = person(api, "customer"), {}
    for i, status in enumerate(["REQUESTED", "PROVISIONAL", "CONFIRMED", "BOARDED"]):
        calls[status] = call_of(api, status)
        api.sql("update party_members set member_id = %s where party_id = %s", me.id, calls[status].party)
        api.sql("update calls set requested_at = %s where call_id = %s", now() - i * HOUR, calls[status].id)
        assert current(api, me)["call"]["call_id"] == calls[status].id
    older = call_of(api, "BOARDED")
    api.sql("update party_members set member_id = %s where party_id = %s", me.id, older.party)
    api.sql("update calls set requested_at = %s where call_id = %s", now() - 9 * HOUR, older.id)
    assert current(api, me)["call"]["call_id"] == calls["BOARDED"].id


def test_two_parties_see_only_their_own(api, ride):  # noqa: F811
    x, call = ride(), make_call(api, 1)
    proposal = api.sql("select final_proposal_id from trips where trip_id = %s", x.trip.id)[0][0]
    add(api, "offer_parties", proposal_id=proposal, call_id=call.id, solo_est=15000, pooled_est=9000, detour=0, wait=0)
    party = add(api, "trip_parties", trip_id=x.trip.id, accepted_proposal_id=proposal, call_id=call.id, pin_ref=uuid.uuid4().hex)
    add(api, "trip_passengers", trip_party_id=party, participant_id=call.people[0].participant, status="BOARDED")
    for who, name in ((x.people[0], "선릉역"), (call.people[0], "강남역")):
        api.sql("update party_members set dropoff = %s, dropoff_name = %s where participant_id = %s", POINT, name, who.participant)
    a, b = current(api, x.people[0]), current(api, call.people[0])
    assert a["trip"] == b["trip"] and a["pickup"] == b["pickup"]
    assert (a["call"]["call_id"], a["call"]["destination"]["name"], a["my_ride"]["status"]) == (x.call.id, "선릉역", "WAITING")
    assert (b["call"]["call_id"], b["call"]["destination"]["name"], b["my_ride"]["status"]) == (call.id, "강남역", "BOARDED")
    phones = api.sql("select phone from members where member_id = any(%s) union all select phone from drivers where driver_id = %s",
                     [p.id for p in (*x.people, *call.people)], x.driver.id)
    for mine, others in ((a, call), (b, x.call)):
        assert set(mine) == KEYS and set(mine["trip"]) == {"trip_id", "status"} and set(mine["my_ride"]) == {"participant_id", "status"}
        assert set(mine["call"]) == {"call_id", "mode", "status", "origin", "destination", "headcount", "requested_at", "wait_limit_at", "state_version"}
        assert set(mine["pickup"]) == {"pickup_zone_id", "name", "bay_id", "bay_name", "lat", "lng"}
        body = str(mine)
        assert not any(p.participant in body or p.id in body for p in others.people) and others.id not in body
        assert not any(secret in body for secret in ("김윤서", "김도현", x.trip.pin_ref, x.driver.plate, *(phone for phone, in phones)))
