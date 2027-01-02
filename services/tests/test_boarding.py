import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from itertools import count
from types import SimpleNamespace

import psycopg
import pytest

numbers = count(1)
POINT = "SRID=4326;POINT(127.0731 37.5154)"


def key():
    return {"Idempotency-Key": str(uuid.uuid4())}


def add(api, table, **columns):
    names, marks = ", ".join(columns), ", ".join(["%s"] * len(columns))
    return api.sql(f"insert into {table} ({names}) values ({marks}) returning *", *columns.values())[0][0]


def person(api, app):
    from core.auth import create_access_token
    n = next(numbers)
    if app == "customer":
        user = add(api, "members", phone=f"0107{n:07}", name="김윤서", gender="FEMALE", birth_date="2001-03-15")
    else:
        user = add(api, "drivers", phone=f"0108{n:07}", name="김도현", password_hash="x", status="ACTIVE")
    owner = "member_id" if app == "customer" else "driver_id"
    session = add(api, "sessions", **{owner: user}, refresh_token_hash=uuid.uuid4().hex, expires_at=datetime.now(timezone.utc) + timedelta(days=1))
    return SimpleNamespace(id=user, token=create_access_token(app, user, session)[0])


def make_shift(api):
    driver, plate = person(api, "driver"), f"서울 32바 {next(numbers):04}"
    vehicle = add(api, "vehicles", driver_id=driver.id, plate_number=plate, taxi_type="MEDIUM", capacity=4, status="ACTIVE",
                  registration_ref="r", model="쏘나타", color="파란색")
    application = add(api, "applications", driver_id=driver.id, vehicle_id=vehicle, type="SIGNUP", request_data="{}")
    registration = add(api, "registrations", vehicle_id=vehicle, application_id=application, plate=plate, taxi_type="MEDIUM", capacity=4,
                       valid_from=datetime.now(timezone.utc))
    driver.shift = add(api, "shifts", driver_id=driver.id, vehicle_id=vehicle, registration_id=registration)
    driver.plate = plate
    return driver


def make_call(api, size=2):
    now = datetime.now(timezone.utc)
    policy = add(api, "fare_policies", policy_name=uuid.uuid4().hex, version=1, region="서울", valid_from=now, eligibility="{}", fare_rule="{}")
    party = add(api, "parties", party_status="ACTIVE", mode="PARTY_ONLY")
    people = [person(api, "customer") for _ in range(size)]
    for i, p in enumerate(people):
        invited = {} if i == 0 else {"invite_channel": "LINK", "invite_expires_at": now + timedelta(days=1)}
        p.participant = add(api, "party_members", party_id=party, member_id=p.id, role="REPRESENTATIVE" if i == 0 else "MEMBER",
                            invite_status="ACCEPTED", invite_seq=i + 1, **invited)
    call = add(api, "calls", party_id=party, policy_id=policy, origin=POINT, origin_name="잠실", mode="PARTY_ONLY", payment_type="CARD",
               request_key=uuid.uuid4().hex, status="CONFIRMED")
    return SimpleNamespace(id=call, people=people, party=party)


def assign(api, call, driver, arrived=True, deadline=-1):
    now = datetime.now(timezone.utc)
    proposal = add(api, "proposals", shift_id=driver.shift, pickup_at=now, expires_at=now, status="CONFIRMED", route_plan="{}", entrance="동문")
    add(api, "offer_parties", proposal_id=proposal, call_id=call.id, solo_est=15000, pooled_est=9000, detour=0, wait=0)
    venue = add(api, "event_venues", name="잠실종합운동장")
    zone = add(api, "zones", event_venue_id=venue, name="B구역 · 동문", location=POINT, status="OPEN", sign_text="동문 파란 안내판")
    bay = add(api, "bays", zone_id=zone, bay_no="3", status="OPEN")
    add(api, "reservations", bay_id=bay, proposal_id=proposal, start_at=now, end_at=now + timedelta(minutes=5), seat_count=2, status="RESERVED",
        expires_at=now)
    trip = add(api, "trips", shift_id=driver.shift, final_proposal_id=proposal, plate_shown=driver.plate,
               boarding_deadline_at=now + timedelta(minutes=deadline))
    stop = add(api, "trip_stops", trip_id=trip, sequence=1, kind="PICKUP", name="동문", location=POINT, arrived_at=now if arrived else None)
    ref = uuid.uuid4().hex
    party = add(api, "trip_parties", trip_id=trip, accepted_proposal_id=proposal, call_id=call.id, pin_ref=ref,
                current_rep_id=call.people[0].participant)
    for p in call.people:
        p.ride = add(api, "trip_passengers", trip_party_id=party, participant_id=p.participant, pickup_stop_id=stop)
    return SimpleNamespace(id=trip, party=party, pin_ref=ref, zone=zone, bay=bay)


@pytest.fixture
def ride(api):
    def go(size=2, **kw):
        from core.pin import boarding_pin
        driver, call = make_shift(api), make_call(api, size)
        trip = assign(api, call, driver, **kw)
        return SimpleNamespace(driver=driver, call=call, trip=trip, people=call.people, pin=boarding_pin(trip.pin_ref))
    return go


def board(api, x, people, status=200, error=None, driver=None, **kw):
    return api("POST", f"/driver/calls/{x.call.id}/boarding", (driver or x.driver).token, status, error,
               json={"trip_id": x.trip.id, "pin": x.pin, "participant_ids": [p.participant for p in people], **kw})


def absent(api, x, people, status=200, error=None, **kw):
    return api("POST", f"/driver/calls/{x.call.id}/no-show", x.driver.token, status, error,
               json={"trip_id": x.trip.id, "participant_ids": [p.participant for p in people], "is_contact_attempted": True, **kw})


def wrong(pin):
    return f"{(int(pin) + 1) % 10000:04}"


def events(api, *scope_ids):
    return api.sql("select event_type, entity_kind, state_version, payload from outbox where entity_key = any(%s) order by outbox_id", list(scope_ids))


def test_pin_is_four_digits_and_depends_on_secret(monkeypatch):
    from core.pin import boarding_pin
    monkeypatch.setenv("JWT_SECRET", "a" * 32)
    pins = [boarding_pin(f"ref{i}") for i in range(200)]
    assert all(len(p) == 4 and p.isdecimal() for p in pins) and len(set(pins)) > 150
    assert boarding_pin("ref0") == pins[0]
    monkeypatch.setenv("JWT_SECRET", "b" * 32)
    assert [boarding_pin(f"ref{i}") for i in range(200)] != pins


def test_boards_one_by_one(api, ride):
    x = ride()
    a, b = x.people
    api.sql("update calls set state_version = 5 where call_id = %s", x.call.id)
    api.sql("update shifts set state_version = 8 where shift_id = %s", x.driver.shift)
    data = board(api, x, [a])
    assert (data["call_id"], data["call_status"], data["is_pin_checked"], data["state_version"]) == (x.call.id, "BOARDED", True, 6)
    assert [(p["participant_id"], p["status"]) for p in data["passengers"]] == [(a.participant, "BOARDED"), (b.participant, "WAITING")]
    assert data["passengers"][0]["boarded_at"].endswith("Z") and data["passengers"][1]["boarded_at"] is None
    board(api, x, [a, b], 409, "PASSENGER_ALREADY_PROCESSED")
    data = board(api, x, [b], pin=None)
    assert [p["status"] for p in data["passengers"]] == ["BOARDED", "BOARDED"] and data["state_version"] == 7
    assert api.sql("select before_status, after_status, actor from call_events where call_id = %s", x.call.id) == [("CONFIRMED", "BOARDED", "DRIVER")]
    sent = events(api, x.call.id, x.driver.shift)
    assert [(e[0], e[1], e[2]) for e in sent] == [("boarding.updated", "CALL", 6), ("boarding.updated", "SHIFT", 9),
                                                  ("boarding.updated", "CALL", 7), ("boarding.updated", "SHIFT", 10)]
    assert api.sql("select version from calls where call_id = %s", x.call.id) == [(1,)]
    assert sent[0][3]["call_id"] == x.call.id and sent[0][3]["passengers"][0]["status"] == "BOARDED"


def test_boarding_is_refused(api, ride):
    x, other = ride(), ride()
    board(api, x, x.people, 409, "PIN_MISMATCH", pin=wrong(x.pin))
    board(api, x, x.people, 400, "INVALID_REQUEST", pin="12")
    board(api, x, x.people, 400, "INVALID_REQUEST", pin="１２３４")
    board(api, x, [], 400, "INVALID_REQUEST")
    board(api, x, [x.people[0], other.people[0]], 400, "INVALID_REQUEST")
    board(api, x, x.people, 403, "NOT_ASSIGNED_DRIVER", driver=other.driver)
    board(api, x, x.people, 403, "NOT_ASSIGNED_DRIVER", trip_id=other.trip.id)
    api("POST", "/driver/calls/call_none/boarding", x.driver.token, 404, "CALL_NOT_FOUND",
        json={"trip_id": x.trip.id, "pin": x.pin, "participant_ids": ["a"]})
    api("POST", f"/driver/calls/{x.call.id}/boarding", x.people[0].token, 401, "UNAUTHORIZED", json={})
    early = ride(arrived=False)
    board(api, early, early.people, 409, "DRIVER_NOT_ARRIVED")
    absent(api, early, early.people, 409, "DRIVER_NOT_ARRIVED")
    assert api.sql("select count(*) from trip_passengers where status <> 'WAITING' and trip_party_id = any(%s)",
                   [x.trip.party, early.trip.party]) == [(0,)]
    assert events(api, x.call.id, early.call.id) == []


def test_driver_boards_without_a_pin(api, ride):
    x = ride()
    data = board(api, x, x.people, pin=None)
    assert data["call_status"] == "BOARDED" and {p["status"] for p in data["passengers"]} == {"BOARDED"}


def test_pin_tries_are_limited(api, ride, redis_):
    x = ride()
    for _ in range(10):
        board(api, x, x.people, 409, "PIN_MISMATCH", pin=wrong(x.pin))
    board(api, x, x.people, 429, "PIN_ATTEMPTS_EXCEEDED")
    left = redis_.ttl(f"pin:tries:{x.trip.party}")
    assert 0 < left <= 300
    redis_.delete(f"pin:tries:{x.trip.party}")
    board(api, x, x.people)


def test_previous_driver_loses_access(api, ride):
    x = ride()
    api("POST", f"/driver/calls/{x.call.id}/messages", x.driver.token, 201, json={"body": "곧 도착해요"}, headers=key())
    old, old_trip, old_pin = x.driver, x.trip, x.pin
    api.sql("update trips set status = 'CANCELED' where trip_id = %s", old_trip.id)
    board(api, x, x.people, 403, "NOT_ASSIGNED_DRIVER")
    api.sql("update trip_parties set left_at = now() where trip_id = %s", old_trip.id)
    new = make_shift(api)
    trip = assign(api, x.call, new)
    board(api, x, x.people, 403, "NOT_ASSIGNED_DRIVER")
    absent(api, x, x.people, 403, "NOT_ASSIGNED_DRIVER")
    api("GET", f"/driver/calls/{x.call.id}/messages", old.token, 403, "NOT_ASSIGNED_DRIVER")
    api("POST", f"/driver/calls/{x.call.id}/messages", old.token, 403, "NOT_ASSIGNED_DRIVER", json={"body": "a"}, headers=key())
    assert api("GET", f"/driver/calls/{x.call.id}/messages", new.token) == {"items": []}
    from core.pin import boarding_pin
    x.driver, x.trip, x.pin = new, trip, boarding_pin(trip.pin_ref)
    assert board(api, x, x.people)["call_status"] == "BOARDED"


def test_no_show(api, ride):
    x = ride(deadline=5)
    a, b = x.people
    absent(api, x, [b], 409, "BOARDING_DEADLINE_NOT_PASSED")
    api.sql("update trips set boarding_deadline_at = null where trip_id = %s", x.trip.id)
    absent(api, x, [b], 409, "BOARDING_DEADLINE_NOT_PASSED")
    api.sql("update trips set boarding_deadline_at = now() - interval '1 second' where trip_id = %s", x.trip.id)
    board(api, x, [a])
    data = absent(api, x, [b])
    assert data == {"call_id": x.call.id, "call_status": "BOARDED", "passengers": [{"participant_id": b.participant, "status": "NO_SHOW"}],
                    "is_representative_change_required": False, "state_version": 2}
    assert [(e[1], e[2]) for e in events(api, x.call.id, x.driver.shift)] == [("CALL", 1), ("SHIFT", 1), ("CALL", 2), ("SHIFT", 2)]
    assert api.sql("select version from calls where call_id = %s", x.call.id) == [(1,)]
    absent(api, x, [b], 409, "PASSENGER_ALREADY_PROCESSED")
    board(api, x, [b], 409, "PASSENGER_ALREADY_PROCESSED")
    assert api.sql("select event_type, reason, actor from trip_events where trip_id = %s order by occurred_at", x.trip.id) == [
        ("BOARDED", None, "DRIVER"), ("NO_SHOW", "CONTACT_ATTEMPTED", "DRIVER")]


def test_representative_and_everyone_absent(api, ride):
    x = ride()
    a, b = x.people
    data = absent(api, x, [a], is_contact_attempted=False)
    assert (data["call_status"], data["is_representative_change_required"]) == ("CONFIRMED", True)
    data = absent(api, x, [b])
    assert (data["call_status"], data["is_representative_change_required"]) == ("NO_SHOW", False)
    assert api.sql("select status from calls where call_id = %s", x.call.id) == [("NO_SHOW",)]
    absent(api, x, [b], 409, "PASSENGER_ALREADY_PROCESSED")


def test_same_passenger_at_the_same_time(api, ride):
    x = ride()

    def go(_):
        return api.client.post(f"/api/v1/driver/calls/{x.call.id}/boarding", headers={"Authorization": f"Bearer {x.driver.token}"},
                               json={"trip_id": x.trip.id, "pin": x.pin, "participant_ids": [x.people[0].participant]}).status_code
    with ThreadPoolExecutor(4) as pool:
        assert sorted(pool.map(go, range(4))) == [200, 409, 409, 409]
    assert api.sql("select state_version from calls where call_id = %s", x.call.id) == [(1,)]


def test_canceled_call_is_not_boarded(api, ride):
    x = ride()
    api.sql("update calls set status = 'CANCELED' where call_id = %s", x.call.id)
    board(api, x, x.people, 403, "NOT_ASSIGNED_DRIVER")
    assert api.sql("select status from calls where call_id = %s", x.call.id) == [("CANCELED",)]


def test_waits_for_redispatch_and_locks_the_new_trip(api, ride):
    from core.pin import boarding_pin
    x, new = ride(), make_shift(api)
    other = psycopg.connect(api.conn.info.dsn, password=api.conn.info.password)
    moving = SimpleNamespace(sql=lambda q, *a: (lambda c: c.fetchall() if c.description else None)(other.execute(q, a)))
    other.execute("select 1 from trips where trip_id = %s for update", (x.trip.id,))
    old = x.trip
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(board, api, x, x.people, 403, "NOT_ASSIGNED_DRIVER")
        time.sleep(0.5)
        assert not waiting.done()
        other.execute("update trip_parties set left_at = now() where trip_id = %s", (old.id,))
        trip = assign(moving, x.call, new)
        other.commit()
        waiting.result()
    other.close()
    x.driver, x.trip, x.pin = new, trip, boarding_pin(trip.pin_ref)
    assert board(api, x, x.people)["call_status"] == "BOARDED"


def test_messages(api, ride):
    x = ride()
    path, headers = f"/driver/calls/{x.call.id}/messages", key()
    first = api("POST", path, x.driver.token, 201, json={"body": " 파란색 3번 표지판 앞에 있어요. "}, headers=headers)
    assert set(first) == {"message_id", "sender_type", "body", "status", "sent_at"}
    assert (first["sender_type"], first["body"], first["status"]) == ("DRIVER", "파란색 3번 표지판 앞에 있어요.", "SENT")
    assert api("POST", path, x.driver.token, 201, json={"body": " 파란색 3번 표지판 앞에 있어요. "}, headers=headers) == first
    api("POST", path, x.driver.token, 409, "IDEMPOTENCY_KEY_REUSED", json={"body": "다른 말"}, headers=headers)
    api("POST", path, x.driver.token, 400, "INVALID_REQUEST", json={"body": "  "}, headers=key())
    api("POST", path, x.driver.token, 400, "INVALID_REQUEST", json={"body": "a"})
    add(api, "messages", trip_id=x.trip.id, call_id=x.call.id, participant_id=x.people[0].participant, sender_type="CUSTOMER", body="동문이에요",
        sent_at=datetime.now(timezone.utc) + timedelta(seconds=1))
    assert [m["sender_type"] for m in api("GET", path, x.driver.token)["items"]] == ["DRIVER", "CUSTOMER"]
    assert [m["body"] for m in api("GET", f"{path}?after={first['message_id']}", x.driver.token)["items"]] == ["동문이에요"]
    api("GET", f"{path}?after=msg_none", x.driver.token, 400, "INVALID_REQUEST")
    api("GET", path, make_shift(api).token, 403, "NOT_ASSIGNED_DRIVER")
    api("GET", "/driver/calls/call_none/messages", x.driver.token, 404, "CALL_NOT_FOUND")
    assert [(e[0], e[1], e[3]) for e in events(api, x.call.id)] == [("message.received", "CALL", {**first, "call_id": x.call.id})]
    board(api, x, x.people)
    api("POST", path, x.driver.token, 409, "CONTACT_NOT_ALLOWED", json={"body": "a"}, headers=key())
    assert len(api("GET", path, x.driver.token)["items"]) == 2


def test_pickup_guide(api, ride):
    x = ride()
    path = f"/customer/calls/{x.call.id}/pickup-guide"
    data = api("GET", path, x.people[1].token)
    assert data == {
        "pickup": {"pickup_zone_id": x.trip.zone, "name": "B구역 · 동문", "bay_id": x.trip.bay, "bay_name": "3번 칸", "lat": 37.5154, "lng": 127.0731},
        "sign_text": "동문 파란 안내판", "walk_seconds": None, "walk_polyline": None, "crossing": None,
        "vehicle": {"plate_number": x.driver.plate, "model": "쏘나타", "taxi_type": "MEDIUM", "color": "파란색"},
        "driver": {"name": "김도현", "photo_url": None}, "vehicle_location": None, "is_path_blocked": False}
    near = api("GET", f"{path}?lat=37.5164&lng=127.0731", x.people[0].token)
    assert near["walk_polyline"] and near["walk_seconds"] > 110  # 직선으로는 93초지만 길을 따라 돌아간다
    for bad in ("lat=37.5", "lng=127", "lat=91&lng=0", "lat=nan&lng=0"):
        api("GET", f"{path}?{bad}", x.people[0].token, 400, "INVALID_REQUEST")
    api("GET", path, ride().people[0].token, 403, "NOT_CALL_MEMBER")
    api("GET", "/customer/calls/call_none/pickup-guide", x.people[0].token, 404, "CALL_NOT_FOUND")
    waiting = make_call(api)
    api("GET", f"/customer/calls/{waiting.id}/pickup-guide", waiting.people[0].token, 409, "ASSIGNMENT_NOT_READY")


def test_guide_shows_approved_driver_photo(api, ride, tmp_path, monkeypatch):
    from drivers import files
    monkeypatch.setattr(files, "FOLDER", tmp_path)
    monkeypatch.setattr(files, "BUCKET", None)
    x = ride()

    def photo(name, status, days):
        at = datetime.now(timezone.utc) - timedelta(days=days)
        (tmp_path / name).write_bytes(b"\x89PNG\r\n\x1a\n" + name.encode())
        application = add(api, "applications", driver_id=x.driver.id, type="SIGNUP", request_data="{}", status=status, submitted_at=at, reviewed_at=at)
        add(api, "documents", driver_id=x.driver.id, application_id=application, kind="DRIVER_PHOTO", storage_ref=name)
    photo("old.png", "APPROVED", 3)
    photo("new.png", "APPROVED", 2)
    photo("bad.png", "REJECTED", 1)
    driver = api("GET", f"/customer/calls/{x.call.id}/pickup-guide", x.people[1].token)["driver"]
    assert driver["name"] == "김도현" and api.client.get(driver["photo_url"]).content.endswith(b"new.png")


ASK = {"purpose": "FIND_VEHICLE", "message": "B구역 동문에 있는데 차량이 안 보여요. 서울 32바 4829 맞나요?", "is_approved": True}


def test_contact_request(api, ride, monkeypatch):
    from boarding import voice
    x = ride()
    a, b = x.people
    path, headers = f"/customer/calls/{x.call.id}/contact-requests", key()
    body = {**ASK, "confirmed_location": {"lat": 37.5154, "lng": 127.0731, "description": "동문 파란 안내판 앞"}}
    sent = api("POST", path, a.token, 202, json=body, headers=headers)
    assert (sent["call_id"], sent["channel"], sent["status"], sent["message"]) == (x.call.id, "AI_CALL", "FAILED", ASK["message"])
    assert sent["approved_at"].endswith("Z") and sent["result"]["summary"] is None and sent["result"]["ended_at"].endswith("Z")
    assert api("POST", path, a.token, 202, json=body, headers=headers) == sent
    assert api("GET", f"/customer/contact-requests/{sent['request_id']}", a.token) == sent
    api("GET", f"/customer/contact-requests/{sent['request_id']}", b.token, 404, "CONTACT_REQUEST_NOT_FOUND")
    monkeypatch.setattr(voice, "FAKE", True)
    again = api("POST", path, a.token, 202, json=ASK, headers=key())
    assert again["request_id"] != sent["request_id"] and (again["status"], again["result"]) == ("CONNECTING", None)
    api("POST", path, b.token, 409, "CONTACT_IN_PROGRESS", json=ASK, headers=key())


@pytest.mark.parametrize("change", [
    {"is_approved": False}, {"message": " "}, {"message": "010-1234-5678로 전화 주세요"}, {"message": "０１０ １２３４ ５６７８"},
    {"message": "010-1234\n5678"}, {"message": "010/1234/5678"}, {"message": "+82 10 1234 5678"}, {"message": "a@b.com으로 보내 주세요"},
    {"confirmed_location": {"lat": 37.5, "lng": 127, "description": "01012345678"}}])
def test_contact_needs_safe_approved_message(api, ride, change):
    x = ride()
    api("POST", f"/customer/calls/{x.call.id}/contact-requests", x.people[0].token, 400, "MESSAGE_NOT_APPROVED", json={**ASK, **change}, headers=key())


def test_contact_is_only_for_waiting_members(api, ride):
    x = ride()
    a, b = x.people
    path = f"/customer/calls/{x.call.id}/contact-requests"
    api("POST", path, ride().people[0].token, 404, "CALL_NOT_FOUND", json=ASK, headers=key())
    board(api, x, [a])
    api("POST", path, a.token, 409, "CONTACT_NOT_ALLOWED", json=ASK, headers=key())
    api("POST", path, b.token, 202, json=ASK, headers=key())
    waiting = make_call(api)
    api("POST", f"/customer/calls/{waiting.id}/contact-requests", waiting.people[0].token, 409, "CONTACT_NOT_ALLOWED", json=ASK, headers=key())


def test_stream_reaches_only_the_people_concerned(api, ride, redis_, monkeypatch):
    from fastapi.testclient import TestClient
    from psycopg_pool import AsyncConnectionPool

    import realtime
    from core.db import db
    from core.redis import STREAM_EVENTS
    x, other = ride(), ride()
    api.sql("update party_members set invite_status = 'DECLINED' where participant_id = %s", x.people[1].participant)

    async def check(*_):
        pass
    monkeypatch.setattr(realtime, "check_session", check)
    monkeypatch.setattr(realtime, "db", AsyncConnectionPool(db.conninfo, min_size=1, open=False))

    def publish(type, scope, scope_id):
        redis_.publish(STREAM_EVENTS, json.dumps({"type": type, "scope": scope, "scope_id": scope_id}))

    with TestClient(realtime.app) as client, ExitStack() as sockets:
        for _ in range(50):
            if client.get("/ws-health").status_code == 200:
                break
            time.sleep(0.1)

        def connect(app, who):
            ws = sockets.enter_context(client.websocket_connect(f"/api/v1/{app}/stream"))
            ws.send_json({"type": "auth", "data": {"access_token": who.token}})
            assert ws.receive_json()["type"] == "auth.ok"
            return ws
        member, declined, stranger = connect("customer", x.people[0]), connect("customer", x.people[1]), connect("customer", other.people[0])
        driver, other_driver = connect("driver", x.driver), connect("driver", other.driver)
        for event in (("x-call", "CALL", x.call.id), ("x-shift", "SHIFT", x.driver.shift), ("x-driver", "DRIVER", x.driver.id),
                      ("none", "OTHER", x.call.id), ("other-call", "CALL", other.call.id), ("other-shift", "SHIFT", other.driver.shift)):
            publish(*event)
        assert member.receive_json()["type"] == "x-call"
        assert [driver.receive_json()["type"] for _ in range(2)] == ["x-shift", "x-driver"]
        assert stranger.receive_json()["type"] == "other-call"
        assert other_driver.receive_json()["type"] == "other-shift"
        api.sql("update party_members set invite_status = 'ACCEPTED' where participant_id = %s", x.people[1].participant)
        publish("later", "CALL", x.call.id)
        assert declined.receive_json()["type"] == "later"


@pytest.mark.parametrize("body", ["010,1234,5678 전화 주세요", "010:1234:5678", "010\u20131234\u20135678", "010\u20111234\u20115678", "010\u200b1234\u200b5678", "a @ b.com"])
def test_driver_message_and_location_note_hide_contacts(api, ride, body):
    x = ride()
    api("POST", f"/driver/calls/{x.call.id}/messages", x.driver.token, 400, "INVALID_REQUEST", json={"body": body}, headers=key())
    api("POST", f"/customer/calls/{x.call.id}/location-shares", x.people[0].token, 400, "INVALID_REQUEST",
        json={"lat": 37.5, "lng": 127.0, "note": body})


@pytest.mark.parametrize("body", ["3번 출구 앞 12:30 도착", "차량 12가 3456 앞이에요", "2026-12-25 18:30에 봬요"])
def test_driver_message_keeps_normal_numbers(api, ride, body):
    x = ride()
    api("POST", f"/driver/calls/{x.call.id}/messages", x.driver.token, 201, json={"body": body}, headers=key())


def test_driver_reads_boarding_again(api, ride):
    x, other = ride(), ride()
    path, (a, b) = f"/driver/calls/{x.call.id}/boarding", x.people
    before = api("GET", path, x.driver.token)
    assert (before["trip_id"], before["call_status"], before["is_pin_checked"], before["is_representative_change_required"]) == (x.trip.id, "CONFIRMED", False, False)
    assert before["passengers"] == [{"participant_id": p.participant, "status": "WAITING", "boarded_at": None} for p in (a, b)]
    absent(api, x, [a])
    seen = api("GET", path, x.driver.token)
    assert seen["is_representative_change_required"] and [p["status"] for p in seen["passengers"]] == ["NO_SHOW", "WAITING"]
    board(api, x, [b])
    seen = api("GET", path, x.driver.token)
    assert (seen["call_status"], seen["is_pin_checked"]) == ("BOARDED", True)
    assert x.pin not in str(seen)
    api("GET", path, other.driver.token, 403, "NOT_ASSIGNED_DRIVER")
    api("GET", path, a.token, 401, "UNAUTHORIZED")
    api("GET", "/driver/calls/call_none/boarding", x.driver.token, 404, "CALL_NOT_FOUND")


def test_nul_in_path_is_refused(api, ride):
    x = ride()
    api("GET", "/driver/calls/a%00/boarding", x.driver.token, 400, "INVALID_REQUEST")
    api("GET", "/customer/contact-requests/a%00", x.people[0].token, 400, "INVALID_REQUEST")


def test_guide_closes_after_whole_party_no_show(api, ride):
    x = ride()
    absent(api, x, x.people)
    api("GET", f"/customer/calls/{x.call.id}/pickup-guide", x.people[0].token, 409, "ASSIGNMENT_NOT_READY")


def test_guide_closes_for_the_absent_and_the_alighted(api, ride):
    x = ride()
    a, b = x.people
    path = f"/customer/calls/{x.call.id}/pickup-guide"
    absent(api, x, [b])
    api("GET", path, b.token, 409, "ASSIGNMENT_NOT_READY")
    board(api, x, [a])
    api("GET", path, b.token, 409, "ASSIGNMENT_NOT_READY")
    assert api("GET", path, a.token)["driver"]["name"] == "김도현"
    api.sql("update trip_passengers set status = 'ALIGHTED', alighted_at = now() where ride_id = %s", a.ride)
    api("GET", path, a.token, 409, "ASSIGNMENT_NOT_READY")
