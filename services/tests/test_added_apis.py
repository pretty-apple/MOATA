import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from core.http import utc_z
from test_accounts import PW, get_proof, join_driver, key, new_phone, ready_proof, sms  # noqa: F401
from test_boarding import add, board, events, make_shift, person, ride  # noqa: F401
from test_drivers import applied, approved, decide, folder, operator  # noqa: F401

NEW_PW = "brand-new-pass-2"
AT = datetime(2026, 12, 24, 13, tzinfo=timezone.utc)


def reset(api, phone, proof, status=200, error=None, headers=None, **kw):
    return api("POST", "/driver/auth/password-resets", None, status, error, headers=headers or key(),
               json={"phone": phone, "proof": proof, "password": NEW_PW, "password_confirm": NEW_PW, **kw})


def test_driver_resets_password(api, sms, redis_, join_driver):  # noqa: F811
    me = join_driver()
    proof, h = get_proof(api, sms, redis_, me["phone"], "PASSWORD_RESET"), key()
    reset(api, me["phone"], proof, 400, "PASSWORD_MISMATCH", password_confirm="other-pass-3")
    first = reset(api, me["phone"], proof, headers=h)
    assert first["reset_at"].endswith("Z") and reset(api, me["phone"], proof, headers=h) == first
    reset(api, me["phone"], proof, 400, "INVALID_PHONE_PROOF")
    api("GET", "/driver/applications/current", me["access_token"], 401, "UNAUTHORIZED")
    api("POST", "/driver/auth/tokens", None, 401, "INVALID_REFRESH_TOKEN", json={"refresh_token": me["refresh_token"]})
    api("POST", "/driver/auth/sessions", None, 401, "INVALID_CREDENTIALS", json={"phone": me["phone"], "password": PW})
    api("POST", "/driver/auth/sessions", json={"phone": me["phone"], "password": NEW_PW})


def test_password_reset_needs_its_own_proof(api, join_driver):  # noqa: F811
    me, stranger = join_driver(), new_phone()
    reset(api, me["phone"], ready_proof(me["phone"], "SIGNUP"), 400, "INVALID_PHONE_PROOF")
    reset(api, me["phone"], ready_proof(stranger, "PASSWORD_RESET"), 400, "INVALID_PHONE_PROOF")
    reset(api, stranger, ready_proof(stranger, "PASSWORD_RESET"), 400, "INVALID_PHONE_PROOF")


def test_old_password_login_during_reset_leaves_no_session(api, join_driver, monkeypatch):  # noqa: F811
    from accounts import driver
    me, real = join_driver(), driver.check_password

    async def slow(password, saved):
        ok = await real(password, saved)
        api.sql("update drivers set password_hash = 'changed' where driver_id = %s", me["driver_id"])
        api.sql("update sessions set revoked_at = now() where driver_id = %s", me["driver_id"])
        return ok
    monkeypatch.setattr(driver, "check_password", slow)
    api("POST", "/driver/auth/sessions", None, 401, "INVALID_CREDENTIALS", json={"phone": me["phone"], "password": PW})
    assert api.sql("select count(*) from sessions where driver_id = %s and revoked_at is null", me["driver_id"]) == [(0,)]


def test_reset_fails_when_proof_cannot_be_used_up(api, join_driver, monkeypatch):  # noqa: F811
    from accounts import driver, phone
    me = join_driver()

    async def broken(*keys):
        raise ConnectionError

    async def heavy(password):
        raise AssertionError
    proof = ready_proof(me["phone"], "PASSWORD_RESET")
    with monkeypatch.context() as m:
        m.setattr(phone.r, "delete", broken)
        reset(api, me["phone"], proof, 500, "INTERNAL_SERVER_ERROR")
    api("POST", "/driver/auth/sessions", json={"phone": me["phone"], "password": PW})
    monkeypatch.setattr(driver, "hash_password", heavy)
    reset(api, me["phone"], "pf_none", 400, "INVALID_PHONE_PROOF")


def withdraw(api, token, status=200, error=None, **kw):
    return api("POST", "/driver/accounts/me/withdrawals", token, status, error, json={"is_confirmed": True, "reason": "쉬려고요", **kw})


def test_driver_withdraws(api, join_driver):  # noqa: F811
    me = join_driver()
    withdraw(api, me["access_token"], 400, "INVALID_REQUEST", is_confirmed=False)
    done = withdraw(api, me["access_token"])
    assert done["driver_status"] == "WITHDRAWN" and done["withdrawn_at"].endswith("Z")
    assert api.sql("select withdrawal_reason from drivers where driver_id = %s", me["driver_id"]) == [("쉬려고요",)]
    withdraw(api, me["access_token"], 401, "UNAUTHORIZED")
    api("POST", "/driver/auth/sessions", None, 401, "INVALID_CREDENTIALS", json={"phone": me["phone"], "password": PW})
    assert join_driver(phone=me["phone"], proof=ready_proof(me["phone"]))["driver_id"] != me["driver_id"]


def test_plate_is_free_after_leaving(api, applied, approved, operator):  # noqa: F811
    me = approved()
    withdraw(api, me["access_token"])
    assert api.sql("select v.status, r.valid_to is not null from vehicles v join registrations r using (vehicle_id) where v.driver_id = %s", me["driver_id"]) \
        == [("INACTIVE", True)]
    again = applied(me["app"]["vehicle"]["plate_number"])
    assert decide(api, operator(), again["app"])["status"] == "APPROVED"


def test_leaving_while_vehicle_is_being_approved(api, approved):  # noqa: F811
    me = approved()
    with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password) as other, ThreadPoolExecutor() as pool:
        other.execute("select 1 from drivers where driver_id = %s for update", (me["driver_id"],))
        leaving = pool.submit(withdraw, api, me["access_token"])
        for _ in range(100):
            if api.sql("select 1 from pg_stat_activity where wait_event_type = 'Lock' and query like '%%from drivers%%'"):
                break
            time.sleep(0.05)
        other.execute("update registrations r set valid_from = clock_timestamp() from vehicles v where v.vehicle_id = r.vehicle_id and v.driver_id = %s",
                      (me["driver_id"],))
        other.commit()
        assert leaving.result()["driver_status"] == "WITHDRAWN"


def test_shift_and_trip_block_leaving(api, ride):  # noqa: F811
    idle, x = make_shift(api), ride()
    withdraw(api, idle.token, 409, "WITHDRAWAL_BLOCKED_BY_SHIFT")
    withdraw(api, x.driver.token, 409, "WITHDRAWAL_BLOCKED_BY_TRIP")
    api.sql("update shifts set duty_status = 'OFFLINE', offline_at = now() where shift_id = %s", idle.shift)
    withdraw(api, idle.token)


def ask(api, token, status=201, error=None, headers=None, **kw):
    return api("POST", "/driver/cases", token, status, error, headers=headers or key(), json={"category": "ACCOUNT", "body": "문의합니다.", **kw})


def test_driver_cases(api, ride, operator):  # noqa: F811
    x, other, h = ride(), person(api, "driver"), key()
    first = ask(api, x.driver.token, headers=h)
    assert first["case_no"].startswith("Q-") and (first["category"], first["status"]) == ("ACCOUNT", "RECEIVED")
    assert ask(api, x.driver.token, headers=h) == first
    second = ask(api, x.driver.token, category="CALL", trip_id=x.trip.id)
    for bad, error in (({"body": "  "}, "CASE_BODY_REQUIRED"), ({"body": None}, "CASE_BODY_REQUIRED"), ({"category": "LOST"}, "INVALID_REQUEST")):
        ask(api, x.driver.token, 400, error, **bad)
    for trip in (x.trip.id, "trip_none"):
        ask(api, other.token, 403, "NOT_ASSIGNED_DRIVER", trip_id=trip)

    page = api("GET", "/driver/cases", x.driver.token)
    assert [i["case_id"] for i in page["items"]] == [second["case_id"], first["case_id"]] and page["total_count"] == 2
    assert page["items"][1] == first
    assert api("GET", "/driver/cases", x.driver.token, params={"status": "RESOLVED"})["items"] == []
    assert api("GET", "/driver/cases", other.token)["total_count"] == 0

    agent = operator("CUSTOMER_SUPPORT")["operator_id"]
    add(api, "replies", case_id=second["case_id"], operator_id=agent, body="처리했어요.", status="SENT", sent_at=AT)
    add(api, "replies", case_id=second["case_id"], operator_id=agent, body="아직 안 보냄", status="QUEUED")
    found = api("GET", f"/driver/cases/{second['case_id']}", x.driver.token)
    assert (found["body"], found["trip_id"], [r["body"] for r in found["replies"]]) == ("문의합니다.", x.trip.id, ["처리했어요."])
    assert found["replies"][0]["sent_at"] == "2026-12-24T13:00:00Z" and found["result_summary"] is None
    api("GET", f"/driver/cases/{second['case_id']}", other.token, 403, "NOT_CASE_OWNER")
    api("GET", "/driver/cases/case_none", other.token, 404, "CASE_NOT_FOUND")


def test_found_item(api, ride, operator):  # noqa: F811
    x, other, h = ride(), person(api, "driver"), key()
    path = f"/driver/trips/{x.trip.id}/found-items"
    body = {"item_name": "무선 이어폰", "features": "흰색", "found_location": "뒷좌석", "found_at": "2026-12-24T13:00:00Z"}
    done = api("POST", path, x.driver.token, 201, json=body, headers=h)
    assert done["case_no"].startswith("F-") and done["status"] == "RECEIVED" and done["received_at"].endswith("Z")
    assert api("POST", path, x.driver.token, 201, json=body, headers=h) == done
    assert api.sql("select trip_id, kind, item_name, features, location, occurred_at, status from lost_items where case_id = %s", done["case_id"]) \
        == [(x.trip.id, "FOUND", "무선 이어폰", "흰색", "뒷좌석", AT, "UNMATCHED")]
    api("POST", path, x.driver.token, 400, "ITEM_NAME_REQUIRED", json={"item_name": " "}, headers=key())
    api("POST", path, other.token, 403, "NOT_ASSIGNED_DRIVER", json=body, headers=key())
    api("POST", "/driver/trips/trip_none/found-items", other.token, 404, "TRIP_NOT_FOUND", json=body, headers=key())
    assert api("GET", f"/driver/cases/{done['case_id']}", x.driver.token)["trip_id"] == x.trip.id
    [seen] = api("GET", f"/admin/drivers/{x.driver.id}/cases", operator("ADMIN")["access_token"])["items"]
    assert seen["case_no"] == done["case_no"]


def test_location_share(api, ride):  # noqa: F811
    x, stranger = ride(), person(api, "customer")
    a, b = x.people
    path, body = f"/customer/calls/{x.call.id}/location-shares", {"lat": 37.5154, "lng": 127.0731, "note": "3번 표지판 앞"}
    done = api("POST", path, a.token, 201, json=body)
    [(_, kind, _, data)] = [e for e in events(api, x.driver.shift) if e[0] == "passenger.location_shared"]
    assert kind == "SHIFT" and data == {**body, **done, "call_id": x.call.id, "trip_id": x.trip.id}
    api("POST", path, a.token, 400, "INVALID_REQUEST", json={"lat": 91, "lng": 0})
    api("POST", path, stranger.token, 403, "NOT_CALL_MEMBER", json=body)
    api("POST", "/customer/calls/call_none/location-shares", a.token, 404, "CALL_NOT_FOUND", json=body)
    board(api, x, [a])
    api("POST", path, a.token, 409, "CONTACT_NOT_ALLOWED", json=body)
    api("POST", path, b.token, 201, json=body)
    api.sql("update trip_parties set left_at = now() where trip_party_id = %s", x.trip.party)
    api("POST", path, b.token, 409, "ASSIGNMENT_NOT_READY", json=body)


def test_driver_reads_shared_locations(api, ride):  # noqa: F811
    x, other = ride(), person(api, "driver")
    a, b = x.people
    path, mine = f"/driver/calls/{x.call.id}/location-shares", f"/customer/calls/{x.call.id}/location-shares"
    assert api("GET", path, x.driver.token) == {"items": []}
    api("POST", mine, a.token, 201, json={"lat": 37.1, "lng": 127.1})
    second = api("POST", mine, b.token, 201, json={"lat": 37.2, "lng": 127.2})
    last = api("POST", mine, a.token, 201, json={"lat": 37.3, "lng": 127.3, "note": "3번 표지판 앞"})
    items = api("GET", path, x.driver.token)["items"]
    assert items == [{**last, "participant_id": a.participant, "lat": 37.3, "lng": 127.3, "note": "3번 표지판 앞"},
                     {**second, "participant_id": b.participant, "lat": 37.2, "lng": 127.2, "note": None}]
    api("GET", path, other.token, 403, "NOT_ASSIGNED_DRIVER")
    api("GET", "/driver/calls/call_none/location-shares", x.driver.token, 404, "CALL_NOT_FOUND")
    board(api, x, [a])
    assert [i["participant_id"] for i in api("GET", path, x.driver.token)["items"]] == [b.participant]


def test_safe_number(api, ride, monkeypatch):  # noqa: F811
    from boarding import shares
    x, other, h = ride(), person(api, "driver"), key()
    path, body = f"/driver/calls/{x.call.id}/safe-number-calls", {"trip_id": x.trip.id}
    api("POST", path, x.driver.token, 502, "SAFE_NUMBER_UNAVAILABLE", json=body, headers=h)
    monkeypatch.setattr(shares, "FAKE_SAFE_NUMBER", True)
    done = api("POST", path, x.driver.token, 201, json=body, headers=h)
    assert done["safe_number"] == "0500-0000-0000" and api("POST", path, x.driver.token, 201, json=body, headers=h) == done
    assert api.sql("select call_id, trip_id from safe_number_calls where safe_call_id = %s", done["safe_call_id"]) == [(x.call.id, x.trip.id)]
    api("POST", path, x.driver.token, 400, "INVALID_REQUEST", json={"trip_id": "trip_old"}, headers=key())
    api("POST", path, other.token, 403, "NOT_ASSIGNED_DRIVER", json=body, headers=key())
    board(api, x, x.people)
    api("POST", path, x.driver.token, 409, "PASSENGER_ALREADY_PROCESSED", json=body, headers=key())


def test_guardian_page(api, ride):  # noqa: F811
    x = ride()
    a, now = x.people[0], datetime.now(timezone.utc)

    def link(scope=("MY_LOCATION", "VEHICLE"), minutes=60, **kw):
        ref = uuid.uuid4().hex
        add(api, "share_links", ride_id=a.ride, expires_at=now + timedelta(minutes=minutes), scope=list(scope), link_ref=ref, **kw)
        return f"/public/share-links/{ref}"
    live = link()
    seen = api("GET", live)
    assert seen["vehicle"] == {"plate_number": x.driver.plate, "model": "쏘나타", "color": "파란색"}
    assert (seen["status"], seen["passenger_location"]) == ("ACTIVE", None)
    assert set(seen) == {"status", "passenger_location", "vehicle", "started_at", "expires_at"}
    assert api("GET", link(scope=["MY_LOCATION"]))["vehicle"] is None
    api("GET", "/public/share-links/none", None, 404, "SHARE_LINK_NOT_FOUND")
    for ended in (link(minutes=-1), link(revoked_at=now)):
        api("GET", ended, None, 410, "SHARE_LINK_EXPIRED")
    api.sql("update trip_passengers set status = 'ALIGHTED', alighted_at = now() where ride_id = %s", a.ride)
    api("GET", live, None, 410, "SHARE_LINK_EXPIRED")


def test_guardian_sees_the_taxi_only_while_the_passenger_rides(api, ride):  # noqa: F811
    x, other = ride(), ride()
    a, b = x.people[0], x.people[1]
    now = datetime.now(timezone.utc)
    boarded = now - timedelta(minutes=10)

    def link(scope=("MY_LOCATION", "VEHICLE"), **kw):
        ref = uuid.uuid4().hex
        add(api, "share_links", ride_id=a.ride, expires_at=now + timedelta(hours=1), scope=list(scope), link_ref=ref, **kw)
        return f"/public/share-links/{ref}"

    def place(shift, at, lng=127.05, seq=1):
        api.sql("insert into dispatch_presence (shift_id, recorded_at, seq, received_at, position, phase) values (%s, %s, %s, now(),"
                " st_setsrid(st_makepoint(%s, 37.5), 4326)::geography, 'NEARBY') on conflict (shift_id) do update"
                " set recorded_at = excluded.recorded_at, position = excluded.position", shift, at, seq, lng)

    def status(person, value, **kw):
        api.sql("update trip_passengers set status = %s, boarded_at = %s, alighted_at = %s where ride_id = %s",
                value, kw.get("boarded"), kw.get("alighted"), person.ride)

    def seen(path):
        return api("GET", path)["passenger_location"]
    live = link()
    shift, = api.sql("select shift_id from trips where trip_id = %s", x.trip.id)[0]
    elsewhere, = api.sql("select shift_id from trips where trip_id = %s", other.trip.id)[0]
    place(elsewhere, now, lng=126.9)
    status(a, "PIN_VERIFIED")
    status(b, "BOARDED", boarded=boarded)
    place(shift, now)
    assert seen(live) is None
    status(a, "BOARDED", boarded=boarded)
    place(shift, boarded - timedelta(seconds=1))
    assert seen(live) is None
    place(shift, boarded)
    assert seen(live) == {"lat": 37.5, "lng": 127.05, "recorded_at": utc_z(boarded)}
    assert seen(link(scope=["VEHICLE"])) is None
    for ended in (link(revoked_at=now), link(started_at=now - timedelta(hours=4))):
        api.sql("update share_links set expires_at = now() - interval '1 second' where link_ref = %s and revoked_at is null", ended.rsplit("/", 1)[1])
        assert api("GET", ended, None, 410, "SHARE_LINK_EXPIRED") is None
    api.sql("delete from dispatch_presence where shift_id = %s", shift)
    assert seen(live) is None
    place(shift, now)
    status(a, "ALIGHTED", boarded=boarded, alighted=now)
    assert api.sql("select status from trips where trip_id = %s", x.trip.id)[0][0] in ("ASSIGNED", "IN_PROGRESS")
    assert api("GET", live, None, 410, "SHARE_LINK_EXPIRED") is None


def test_admin_pickup_zones(api, operator):  # noqa: F811
    token, now = operator("CUSTOMER_SUPPORT")["access_token"], datetime.now(timezone.utc)
    venue = add(api, "event_venues", name="잠실종합운동장")
    zone = add(api, "zones", event_venue_id=venue, name="B구역", location="SRID=4326;POINT(127.0731 37.5154)", status="OPEN")
    empty = add(api, "zones", event_venue_id=venue, name="C구역", location="SRID=4326;POINT(127.08 37.51)", status="CLOSED")
    for no, status in (("1", "OPEN"), ("2", "OPEN"), ("3", "CLOSED")):
        add(api, "bays", zone_id=zone, bay_no=no, status=status)
    for ago, waiting in ((5, 99), (1, 12)):
        add(api, "zone_metrics", zone_id=zone, bucket_at=now - timedelta(minutes=ago), waiting=waiting, inbound=8, occupied_bays=1, boarded=0)
    for ago, minutes, waiting in ((3, 5, 99), (1, 5, 10), (30, 10, 8)):
        add(api, "forecasts", zone_id=zone, as_of=now - timedelta(minutes=ago), horizon_min=minutes, model_ver="v", waiting_est=waiting, wait_min=7,
            capacity_left_est=6)
    stale = add(api, "zones", event_venue_id=venue, name="D구역", location="SRID=4326;POINT(127.08 37.51)", status="OPEN")
    add(api, "zone_metrics", zone_id=stale, bucket_at=AT, waiting=1, inbound=0, occupied_bays=0, boarded=0)
    page = api("GET", "/admin/pickup-zones", token, params={"event_venue_id": venue})
    b, c, _ = page["zones"]
    assert (b["pickup_zone_id"], b["is_closed"], b["waiting_passenger_count"], b["entering_vehicle_count"], b["free_bay_count"]) == (zone, False, 12, 8, 1)
    assert b["forecast_5m"] == {"wait_seconds": 420, "remaining_capacity": 6, "waiting_passenger_count": 10} and b["forecast_10m"] is None
    assert (b["lat"], b["lng"]) == (37.5154, 127.0731)
    assert (c["pickup_zone_id"], c["is_closed"], c["waiting_passenger_count"], c["free_bay_count"]) == (empty, True, None, None)
    assert page["measured_at"] == "2026-12-24T13:00:00Z"
    assert api("GET", "/admin/pickup-zones", token, params={"event_venue_id": "venue_none"}) == {"measured_at": None, "zones": []}
    everywhere = {z["pickup_zone_id"]: z for z in api("GET", "/admin/pickup-zones", token)["zones"]}
    assert everywhere[zone] == b and (b["event_venue_id"], b["event_venue_name"]) == (venue, api.sql("select name from event_venues where event_venue_id = %s", venue)[0][0])
    api("GET", "/admin/pickup-zones", token, 400, "INVALID_REQUEST", params={"event_venue_id": "v" * 51})


@pytest.fixture
def payment(api):
    def go(**columns):
        api.sql("set session_replication_role = replica")
        try:
            return add(api, "payment_tasks", payment_id=f"pay_{uuid.uuid4().hex}", amount=6000, requested_by_type="CUSTOMER", reason="이중 결제",
                       request_key=uuid.uuid4().hex, **columns)
        finally:
            api.sql("set session_replication_role = default")
    return go


def test_admin_payment_tasks(api, operator, payment):  # noqa: F811
    token = operator("CUSTOMER_SUPPORT")["access_token"]
    old = payment(kind="REFUND", status="FAILED", fail_reason="카드사 오류", queued_at=AT, completed_at=AT)
    new = payment(kind="DUPLICATE_CORRECTION")

    def get(**params):
        return api("GET", "/admin/payment-tasks", token, params=params)
    page = get()
    assert [i["task_id"] for i in page["items"]] == [new, old] and page["total_count"] == 2
    assert page["items"][1] == {**page["items"][1], "kind": "REFUND", "amount_krw": 6000, "status": "FAILED", "requested_by_type": "CUSTOMER",
                                "operator_id": None, "queued_at": "2026-12-24T13:00:00Z", "completed_at": "2026-12-24T13:00:00Z", "fail_reason": "카드사 오류"}
    for params in ({"kind": "REFUND"}, {"status": "FAILED"}, {"keyword": old}, {"keyword": page["items"][1]["payment_id"]}):
        assert [i["task_id"] for i in get(**params)["items"]] == [old]
    assert len(get(size=1, page=2)["items"]) == 1
    api("GET", "/admin/payment-tasks", token, 400, "INVALID_REQUEST", params={"kind": "GIFT"})
    api("GET", "/admin/payment-tasks", operator("DRIVER_REVIEWER")["access_token"], 403, "PERMISSION_DENIED")
