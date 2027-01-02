import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from itertools import count

import psycopg
import pytest
from test_boarding import add, key, make_call, person
from test_payments import fake_pg, work  # noqa: F401
from test_trips import alight, boarded, complete, make_trip, riding

numbers = count(780000)
SCOPE = ["MY_LOCATION", "VEHICLE"]
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


@pytest.fixture(autouse=True)
def own_numbers(monkeypatch):
    monkeypatch.setattr("test_boarding.numbers", numbers)


def share(api, x, who, status=201, error=None, call=None):
    return api("POST", f"/customer/calls/{(call or x.calls[0]).id}/share-links", who.token, status, error)


def stop(api, share_id, who, status=200, error=None):
    return api("DELETE", f"/customer/share-links/{share_id}", who.token, status, error)


def panic(api, x, who, status=201, error=None, call=None, **kw):
    return api("POST", f"/customer/calls/{(call or x.calls[0]).id}/safety-events", who.token, status, error, **(kw or {"json": {}}))


def report(api, x, who, status=201, error=None, call=None, headers=None, **body):
    return api("POST", f"/customer/calls/{(call or x.calls[0]).id}/non-boarding-reports", who.token, status, error, headers=headers or key(), json=body)


def page(api, made, status=200, error=None):
    return api("GET", f"/public/share-links/{made['share_url'].split('#')[1]}", None, status, error)


def links(api, who):
    return api.sql("select link_id, revoked_at from share_links where ride_id = %s order by started_at", who.ride)


def cases(api, who):
    return api.sql("select kind, category, original, status from cases where member_id = %s", who.id)


def finished(api, work):  # noqa: F811
    x = riding(api, [2, 3], [4])
    a, b, c = x.people
    alight(api, x, [a], 2, 9000)
    alight(api, x, [b], 3, 15000)
    alight(api, x, [c], 4, 16000)
    complete(api, x, 16000)
    if work:
        work()
    return x


def shares(api, *people):
    return api.sql("select s::text from order_shares s where ride_id = any(%s) order by share_id", [p.ride for p in people])


def hold(api, who):
    return api.sql("select amount, effective_amount, status, billing_hold, settlement_status, hold_case_id from order_shares where ride_id = %s", who.ride)[0]


def pending(api, who, status):
    order, share_id, amount = api.sql("select order_id, share_id, amount from order_shares where ride_id = %s", who.ride)[0]
    return add(api, "payments", order_id=order, share_id=share_id, attempt_no=1, amount=amount, method="CARD", status=status, payment_type="INITIAL",
               idempotency_key=key()["Idempotency-Key"])


def pay(api, who, amount, status=201, error=None):
    card = api("POST", "/customer/payment-methods", who.token, 201, headers=key(), json={"billing_auth_key": "fake-ok"})["method_id"]
    share_id, = api.sql("select share_id from order_shares where ride_id = %s", who.ride)[0]
    return api("POST", f"/customer/order-shares/{share_id}/payments", who.token, status, error, headers=key(),
               json={"method_id": card, "confirmed_amount_krw": amount})


def unpaid(api, who):
    return api("GET", "/customer/accounts/me", who.token)["unpaid_amount_krw"]


@contextmanager
def transaction():
    from core.db import db
    with psycopg.connect(db.conninfo) as conn:
        yield conn


def wait_for(api, waiting):
    for _ in range(200):
        if api.sql("select count(*) from pg_stat_activity where datname = current_database() and wait_event_type = 'Lock'")[0][0] >= waiting:
            return
        time.sleep(0.02)
    raise AssertionError("잠금을 기다리지 않았다")


def while_waiting(api, x, send, *changes):
    with ThreadPoolExecutor(1) as pool:
        with transaction() as conn:
            conn.execute("select 1 from trips where trip_id = %s for update", (x.id,))
            job = pool.submit(send)
            wait_for(api, 1)
            for query, value in changes:
                conn.execute(query, (value,))
        return job.result(10)


def test_login_is_required(api):
    for method, path in (("POST", "calls/call_none/share-links"), ("DELETE", "share-links/shl_none"), ("POST", "calls/call_none/safety-events"),
                         ("POST", "calls/call_none/non-boarding-reports")):
        api(method, f"/customer/{path}", None, 401, "UNAUTHORIZED", headers=key(), json={})


def test_share_opens_the_guardian_page(api):
    x = make_trip(api, [2])
    a, = x.people
    made = share(api, x, a)
    [(link_id, scope, ref, started, expires)] = api.sql("select link_id, scope, link_ref, started_at, expires_at from share_links where ride_id = %s", a.ride)
    assert made == {"share_id": link_id, "share_url": f"http://localhost:8000/admin/share.html#{ref}", "scope": SCOPE,
                    "started_at": started.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "expires_at": expires.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    assert scope == SCOPE and expires - started == 3 * HOUR and len(ref) == 43 and link_id not in made["share_url"]
    assert abs(datetime.now(timezone.utc) - started) < MINUTE
    assert page(api, made)["vehicle"]["plate_number"] == x.driver.plate
    api("GET", f"/public/share-links/{link_id}", None, 404, "SHARE_LINK_NOT_FOUND")


def test_share_page_address_comes_from_the_environment(api, monkeypatch):
    x = make_trip(api, [2])
    monkeypatch.setenv("SHARE_PAGE_URL", "https://share.example/s.html")
    assert share(api, x, x.people[0])["share_url"].startswith("https://share.example/s.html#")


def test_share_is_reused_until_it_ends(api):
    x = make_trip(api, [2])
    a, = x.people
    first = share(api, x, a)
    assert share(api, x, a) == first
    api.sql("update share_links set started_at = now() - interval '4 hours', expires_at = now() - interval '1 second' where link_id = %s", first["share_id"])
    second = share(api, x, a)
    assert second["share_id"] != first["share_id"] and second["share_url"] != first["share_url"]
    page(api, first, 410, "SHARE_LINK_EXPIRED")
    page(api, second)
    stop(api, second["share_id"], a)
    page(api, second, 410, "SHARE_LINK_EXPIRED")
    third = share(api, x, a)
    assert len({first["share_id"], second["share_id"], third["share_id"]}) == 3
    page(api, third)


def test_share_links_are_per_passenger(api):
    x = riding(api, [2, 3])
    a, b = x.people
    mine, other = share(api, x, a), share(api, x, b)
    assert mine["share_id"] != other["share_id"]
    alight(api, x, [a], 2, 9000)
    page(api, mine, 410, "SHARE_LINK_EXPIRED")
    page(api, other)
    share(api, x, a, 409, "SHARE_NOT_ALLOWED")
    stop(api, other["share_id"], b)
    page(api, other, 410, "SHARE_LINK_EXPIRED")


def test_share_is_only_for_my_call(api):
    x = make_trip(api, [2], [3])
    a, b = x.people
    share(api, x, b, 404, "CALL_NOT_FOUND")
    share(api, x, person(api, "customer"), 404, "CALL_NOT_FOUND")
    api("POST", "/customer/calls/call_none/share-links", a.token, 404, "CALL_NOT_FOUND")
    api.sql("update party_members set invite_status = 'DECLINED' where participant_id = %s", a.participant)
    share(api, x, a, 404, "CALL_NOT_FOUND")
    assert links(api, a) == links(api, b) == []


@pytest.mark.parametrize("change, allowed", [
    ("update calls set status = 'BOARDED' where call_id = %(call)s", True),
    ("update trips set status = 'IN_PROGRESS' where trip_id = %(trip)s", True),
    ("update trip_passengers set status = 'BOARDED' where ride_id = %(ride)s", True),
    ("update calls set status = 'REQUESTED' where call_id = %(call)s", False),
    ("update calls set status = 'COMPLETED' where call_id = %(call)s", False),
    ("update calls set status = 'NO_SHOW' where call_id = %(call)s", False),
    ("update trips set status = 'COMPLETED' where trip_id = %(trip)s", False),
    ("update trips set status = 'CANCELED' where trip_id = %(trip)s", False),
    ("update trips set status = 'INTERRUPTED' where trip_id = %(trip)s", False),
    ("update trip_passengers set status = 'ALIGHTED' where ride_id = %(ride)s", False),
    ("update trip_passengers set status = 'NO_SHOW' where ride_id = %(ride)s", False),
    ("update trip_parties set left_at = now() where trip_id = %(trip)s", False)])
def test_share_needs_a_live_ride(api, change, allowed):
    x = make_trip(api, [2, 2])
    a = x.people[0]
    api.conn.execute(change, {"call": x.calls[0].id, "trip": x.id, "ride": a.ride})
    share(api, x, a, *((201,) if allowed else (409, "SHARE_NOT_ALLOWED")))
    assert len(links(api, a)) == allowed


def test_share_without_a_trip(api):
    call = make_call(api, 1)
    share(api, None, call.people[0], 409, "SHARE_NOT_ALLOWED", call=call)


def test_two_starts_make_one_link(api):
    x = make_trip(api, [2])
    a, = x.people
    with ThreadPoolExecutor(6) as pool:
        made = list(pool.map(lambda _: share(api, x, a), range(6)))
    assert all(m == made[0] for m in made) and len(links(api, a)) == 1


def test_stop_keeps_the_first_time(api):
    x = make_trip(api, [2, 2])
    a, b = x.people
    made = share(api, x, a)
    stop(api, made["share_id"], b, 404, "SHARE_LINK_NOT_FOUND")
    stop(api, "shl_none", a, 404, "SHARE_LINK_NOT_FOUND")
    page(api, made)
    first = stop(api, made["share_id"], a)
    assert first["share_id"] == made["share_id"] and first["revoked_at"].endswith("Z")
    api.sql("update share_links set revoked_at = revoked_at - interval '1 hour' where link_id = %s", made["share_id"])
    [(_, before)] = links(api, a)
    assert stop(api, made["share_id"], a) == {"share_id": made["share_id"], "revoked_at": before.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    assert links(api, a) == [(made["share_id"], before)]


def test_old_links_still_belong_to_their_owner(api):
    x = make_trip(api, [2, 2])
    a, b = x.people
    made = share(api, x, a)
    api.sql("update share_links set expires_at = now() - interval '1 hour' where link_id = %s", made["share_id"])
    api.sql("update trips set status = 'COMPLETED' where trip_id = %s", x.id)
    api.sql("update trip_parties set left_at = now() where trip_id = %s", x.id)
    stop(api, made["share_id"], b, 404, "SHARE_LINK_NOT_FOUND")
    assert links(api, a) == [(made["share_id"], None)]
    stop(api, made["share_id"], a)
    assert links(api, a)[0][1]


def test_safety_event_is_recorded(api):
    x = boarded(api, [2])
    a, = x.people
    seen = panic(api, x, a, json={"lat": 37.5045, "lng": 127.049})
    [(event, member, call, trip, case, lat, lng, plate, opened)] = api.sql(
        "select safety_event_id, member_id, call_id, trip_id, case_id, st_y(location::geometry), st_x(location::geometry), plate_shown, opened_at"
        " from safety_events where member_id = %s", a.id)
    assert (member, call, trip, case, lat, lng, plate) == (a.id, x.calls[0].id, x.id, None, 37.5045, 127.049, x.driver.plate)
    assert seen == {"safety_event_id": event, "plate_number": x.driver.plate, "location": {"lat": 37.5045, "lng": 127.049, "address": None},
                    "emergency_tel": "112", "opened_at": opened.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "case_id": None}
    assert cases(api, a) == []


@pytest.mark.parametrize("kw", [{"json": {}}, {"json": {"lat": None, "lng": None}}, {"content": b""}])
def test_safety_event_without_a_position(api, kw):
    x = boarded(api, [2])
    assert panic(api, x, x.people[0], **kw)["location"] is None
    assert api.sql("select location from safety_events where member_id = %s", x.people[0].id) == [(None,)]


@pytest.mark.parametrize("body", ['{"lat": 37.5}', '{"lng": 127}', '{"lat": 37.5, "lng": null}', '{"lat": 90.1, "lng": 127}', '{"lat": 37.5, "lng": -180.1}',
                                  '{"lat": NaN, "lng": 127}', '{"lat": 37.5, "lng": NaN}', '{"lat": Infinity, "lng": 127}'])
def test_safety_event_refuses_bad_positions(api, body):
    x = boarded(api, [2])
    panic(api, x, x.people[0], 400, "INVALID_REQUEST", content=body, headers={"Content-Type": "application/json"})
    assert api.sql("select 1 from safety_events where member_id = %s", x.people[0].id) == []


def test_safety_event_is_only_for_those_on_board(api):
    x = make_trip(api, [2, 2])
    a, b = x.people
    panic(api, x, person(api, "customer"), 403, "NOT_CALL_MEMBER")
    api("POST", "/customer/calls/call_none/safety-events", a.token, 404, "CALL_NOT_FOUND", json={})
    api.sql("update trip_passengers set status = 'BOARDED' where ride_id = %s", b.ride)
    for status in ("WAITING", "CHECKED_IN", "PIN_VERIFIED", "RECHECK", "ALIGHTED", "NO_SHOW"):
        api.sql("update trip_passengers set status = %s where ride_id = %s", status, a.ride)
        panic(api, x, a, 409, "PASSENGER_NOT_ON_BOARD")
    call = make_call(api, 1)
    panic(api, None, call.people[0], 409, "PASSENGER_NOT_ON_BOARD", call=call)
    panic(api, x, b)
    api.sql("update trip_parties set left_at = now() where trip_id = %s", x.id)
    panic(api, x, b, 409, "PASSENGER_NOT_ON_BOARD")
    assert api.sql("select count(*) from safety_events where member_id = any(%s)", [a.id, b.id, call.people[0].id]) == [(1,)]


def test_secrets_are_not_logged(api, caplog):
    x = boarded(api, [2])
    a, = x.people
    caplog.set_level("DEBUG")
    made = share(api, x, a)
    share(api, x, a)
    stop(api, made["share_id"], a)
    panic(api, x, a, json={"lat": 37.50451, "lng": 127.04912})
    panic(api, x, a, 400, "INVALID_REQUEST", json={"lat": 37.50451, "lng": 927.04912})
    for secret in (made["share_url"].split("#")[1], "share.html", "37.50451", "127.04912", "927.04912"):
        assert secret not in caplog.text


def test_report_before_settlement(api):
    x = riding(api, [2, 3], [4])
    a, b, c = x.people
    made = report(api, x, a, description=" 차량을 만나지 못했어요. ")
    number, created = api.sql("select case_no, created_at from cases where case_id = %s", made["case_id"])[0]
    assert made == {"case_id": made["case_id"], "case_no": f"S-{number:03d}", "status": "RECEIVED", "is_billing_held": False,
                    "received_at": created.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    assert cases(api, a) == [("REPORT", "NO_SHOW", "차량을 만나지 못했어요.", "RECEIVED")]
    assert sorted(api.sql("select trip_id, ride_id, share_id from case_links where case_id = %s", made["case_id"]), key=str) == sorted(
        [(x.id, None, None), (None, a.ride, None)], key=str)
    assert api.sql("select status from trip_passengers where ride_id = %s", a.ride) == [("BOARDED",)]
    assert cases(api, b) == cases(api, c) == []
    assert api("GET", f"/customer/cases/{made['case_id']}", a.token)["trip_id"] == x.id


@pytest.mark.parametrize("body", [{}, {"description": None}, {"description": ""}, {"description": "  "}])
def test_report_without_a_description(api, body):
    x = riding(api, [2])
    report(api, x, x.people[0], **body)
    assert cases(api, x.people[0]) == [("REPORT", "NO_SHOW", "타지 않았는데 운행이 시작됐어요.", "RECEIVED")]


def test_report_needs_a_key_and_a_fair_length(api):
    x = riding(api, [2])
    a, = x.people
    api("POST", f"/customer/calls/{x.calls[0].id}/non-boarding-reports", a.token, 400, "INVALID_REQUEST", json={})
    report(api, x, a, 400, "INVALID_REQUEST", description="가" * 2001)
    assert cases(api, a) == []
    same = key()
    first = report(api, x, a, headers=same, description="가")
    assert report(api, x, a, headers=same, description="가") == first
    report(api, x, a, 409, "IDEMPOTENCY_KEY_REUSED", headers=same, description="나")
    assert len(cases(api, a)) == 1


def test_report_is_only_for_my_call(api):
    x = riding(api, [2], [3])
    a, b = x.people
    report(api, x, b, 404, "CALL_NOT_FOUND")
    report(api, x, person(api, "customer"), 404, "CALL_NOT_FOUND")
    api("POST", "/customer/calls/call_none/non-boarding-reports", a.token, 404, "CALL_NOT_FOUND", headers=key(), json={})
    call = make_call(api, 1)
    report(api, None, call.people[0], 409, "ASSIGNMENT_NOT_READY", call=call)
    assert cases(api, b) == cases(api, call.people[0]) == []


@pytest.mark.parametrize("status, is_started, error", [
    ("ASSIGNED", False, "INVALID_TRIP_STATUS"), ("CANCELED", False, "INVALID_TRIP_STATUS"), ("INTERRUPTED", False, "INVALID_TRIP_STATUS"),
    ("IN_PROGRESS", True, None), ("COMPLETED", True, None), ("INTERRUPTED", True, None)])
def test_report_needs_a_departed_trip(api, status, is_started, error):
    x = make_trip(api, [2])
    api.sql("update trips set status = %s, started_at = case when %s then now() end where trip_id = %s", status, is_started, x.id)
    report(api, x, x.people[0], *((409, error) if error else (201,)))
    assert len(cases(api, x.people[0])) == (not error)


def test_one_report_per_ride(api):
    x = riding(api, [2, 2])
    a, b = x.people
    made = report(api, x, a)
    report(api, x, a, 409, "REPORT_ALREADY_EXISTS")
    api.sql("update cases set status = 'RESOLVED' where case_id = %s", made["case_id"])
    report(api, x, a, 409, "REPORT_ALREADY_EXISTS")
    report(api, x, b)
    other = riding(api, [2])
    api.sql("update trip_passengers set participant_id = %s where ride_id = %s", a.participant, other.people[0].ride)
    api.sql("update trip_parties set left_at = now() where trip_id = %s", x.id)
    api.sql("update trip_parties set call_id = %s, accepted_proposal_id = %s where trip_id = %s", x.calls[0].id, x.proposal, other.id)
    report(api, x, a)
    assert len(cases(api, a)) == 2 and len(cases(api, b)) == 1


def test_other_cases_do_not_block_a_report(api):
    x = riding(api, [2])
    a, = x.people
    api("POST", "/customer/cases", a.token, 201, headers=key(), json={"category": "EXTRA_CHARGE", "body": "더 냈어요", "trip_id": x.id})
    report(api, x, a)


def test_two_reports_make_one_case(api, work):  # noqa: F811
    x = finished(api, work)
    a = x.people[0]

    def send(_):
        res = api.client.post(f"/api/v1/customer/calls/{x.calls[0].id}/non-boarding-reports", headers={"Authorization": f"Bearer {a.token}", **key()}, json={})
        return res.status_code, res.json()["error"]
    with ThreadPoolExecutor(4) as pool:
        assert sorted(pool.map(send, range(4))) == [(201, None)] + [(409, "REPORT_ALREADY_EXISTS")] * 3
    assert len(cases(api, a)) == 1


def test_report_holds_only_my_share(api, work):  # noqa: F811
    x = finished(api, work)
    a, b, c = x.people
    others = shares(api, b, c)
    assert (unpaid(api, a), unpaid(api, b)) == (3000, 6000)
    made = report(api, x, a)
    assert made["is_billing_held"] is True
    assert hold(api, a) == (3000, 3000, "UNPAID", True, "ESTIMATED", made["case_id"])
    share_id, = api.sql("select share_id from order_shares where ride_id = %s", a.ride)[0]
    assert sorted(api.sql("select trip_id, ride_id, share_id from case_links where case_id = %s", made["case_id"]), key=str) == sorted(
        [(x.id, None, None), (None, a.ride, None), (None, None, share_id)], key=str)
    assert (unpaid(api, a), unpaid(api, b)) == (0, 6000)
    pay(api, a, 3000, 409, "BILLING_ON_HOLD")
    assert shares(api, b, c) == others
    pay(api, b, 6000)
    assert api.sql("select status from trip_passengers where ride_id = %s", a.ride) == [("ALIGHTED",)]


def test_order_is_unbilled_only_when_every_share_is_held(api, work):  # noqa: F811
    x = finished(api, work)
    a, b, c = x.people

    def order(who):
        return api.sql("select o.status from orders o join order_shares using (order_id) where ride_id = %s", who.ride)[0][0]
    assert (order(a), order(c)) == ("BILLED", "BILLED")
    report(api, x, a)
    assert (order(a), order(c)) == ("BILLED", "BILLED")
    report(api, x, b)
    assert (order(a), order(c)) == ("ESTIMATED", "BILLED")
    report(api, x, c, call=x.calls[1])
    assert order(c) == "ESTIMATED"


def test_paid_share_is_not_held(api, work):  # noqa: F811
    x = finished(api, work)
    a = x.people[0]
    pay(api, a, 3000)
    before = shares(api, *x.people)
    assert report(api, x, a)["is_billing_held"] is False
    assert shares(api, *x.people) == before and len(cases(api, a)) == 1
    assert api.sql("select count(*) from refunds join payments using (payment_id) join order_shares using (share_id) where ride_id = %s", a.ride) == [(0,)]


@pytest.mark.parametrize("status, is_held", [("PENDING", False), ("CHECKING", False), ("APPROVED", False), ("FAILED", True)])
def test_payment_in_progress_is_not_held(api, work, status, is_held):  # noqa: F811
    x = finished(api, work)
    a = x.people[0]
    payment = pending(api, a, status)
    before = shares(api, *x.people)
    assert report(api, x, a)["is_billing_held"] is is_held
    assert (shares(api, *x.people) == before) is not is_held
    assert api.sql("select status from payments where payment_id = %s", payment) == [(status,)]
    api.sql("update payments set status = 'FAILED' where payment_id = %s", payment)


def test_voided_share_is_not_held(api, work):  # noqa: F811
    x = finished(api, work)
    api.sql("update order_shares set status = 'VOIDED' where ride_id = %s", x.people[0].ride)
    before = shares(api, *x.people)
    assert report(api, x, x.people[0])["is_billing_held"] is False and shares(api, *x.people) == before


def test_payment_started_while_the_report_waits(api, work):  # noqa: F811
    x = finished(api, work)
    a = x.people[0]
    order, share_id = api.sql("select order_id, share_id from order_shares where ride_id = %s", a.ride)[0]
    with ThreadPoolExecutor(1) as pool:
        with transaction() as conn:
            conn.execute("select 1 from order_shares where share_id = %s for update", (share_id,))
            job = pool.submit(report, api, x, a)
            wait_for(api, 1)
            conn.execute("insert into payments (order_id, share_id, attempt_no, amount, method, payment_type, idempotency_key)"
                         " values (%s, %s, 1, 3000, 'CARD', 'INITIAL', %s)", (order, share_id, key()["Idempotency-Key"]))
        assert job.result(10)["is_billing_held"] is False
    assert hold(api, a) == (3000, 3000, "UNPAID", False, "BILLED", None)
    api.sql("update payments set status = 'FAILED' where share_id = %s", share_id)


LEFT = "update trip_parties set left_at = now() where trip_id = %s"
DECLINED = "update party_members set invite_status = 'DECLINED' where participant_id = %s"


@pytest.mark.parametrize("send, left, declined", [
    (share, (409, "SHARE_NOT_ALLOWED"), (404, "CALL_NOT_FOUND")), (panic, (409, "PASSENGER_NOT_ON_BOARD"), (403, "NOT_CALL_MEMBER")),
    (report, (409, "ASSIGNMENT_NOT_READY"), (404, "CALL_NOT_FOUND"))])
def test_nothing_is_saved_if_i_left_while_waiting(api, send, left, declined):
    for query, column, (status, error) in ((LEFT, "id", left), (DECLINED, "participant", declined)):
        x = riding(api, [2])
        a, = x.people
        while_waiting(api, x, lambda: send(api, x, a, status, error), (query, x.id if column == "id" else a.participant))
        assert links(api, a) == cases(api, a) == api.sql("select 1 from safety_events where member_id = %s", a.id) == []


def test_status_is_checked_after_waiting(api):
    x = riding(api, [2])
    a, = x.people
    got_off = ("update trip_passengers set status = 'ALIGHTED' where ride_id = %s", a.ride)
    while_waiting(api, x, lambda: share(api, x, a, 409, "SHARE_NOT_ALLOWED"), got_off)
    api.sql("update trip_passengers set status = 'BOARDED' where ride_id = %s", a.ride)
    while_waiting(api, x, lambda: panic(api, x, a, 409, "PASSENGER_NOT_ON_BOARD"), got_off)
    assert links(api, a) == []


def settle(api, x):
    from core.db import db
    from fares.service import settle_trip

    async def go():
        async with db.connection() as conn:
            return await settle_trip(conn, x.id)
    return api.client.portal.call(go)


@pytest.mark.parametrize("is_settled_first", [True, False])
def test_report_and_settlement_in_order(api, is_settled_first):
    x = finished(api, None)
    a = x.people[0]
    jobs = [lambda: settle(api, x), lambda: report(api, x, a)]
    with ThreadPoolExecutor(2) as pool:
        with transaction() as conn:
            conn.execute("select 1 from trips where trip_id = %s for update", (x.id,))
            sent = []
            for i, job in enumerate(jobs if is_settled_first else jobs[::-1]):
                sent.append(pool.submit(job))
                wait_for(api, i + 1)
        settled, made = [s.result(10) for s in (sent if is_settled_first else sent[::-1])]
    assert settled is True and made["is_billing_held"] is is_settled_first
    assert hold(api, a)[3:] == (True, "ESTIMATED", made["case_id"])


def test_report_and_settlement_together(api):
    for _ in range(5):
        x = finished(api, None)
        a = x.people[0]
        with ThreadPoolExecutor(2) as pool:
            settled, made = pool.submit(settle, api, x), pool.submit(report, api, x, a)
            settled, made = settled.result(10), made.result(10)
        assert settled is True and hold(api, a)[3:] == (True, "ESTIMATED", made["case_id"])


def dropped(api, x, who, category="EARLY_DROPOFF"):
    """목적지 전에 내려 줬다는 신고. 문의 화면에서 보낸다."""
    body = {"category": category, "body": "목적지 전에 내려 줬어요.", "trip_id": x.id}
    return api("POST", "/customer/cases", who.token, 201, headers=key(), json=body)


def test_early_dropoff_holds_only_my_share(api, work):  # noqa: F811
    x = finished(api, work)
    a, b, c = x.people
    others = shares(api, b, c)
    made = dropped(api, x, a)
    assert set(made) == {"case_id", "case_no", "category", "status", "created_at"}
    assert hold(api, a) == (3000, 3000, "UNPAID", True, "ESTIMATED", made["case_id"])
    share_id, = api.sql("select share_id from order_shares where ride_id = %s", a.ride)[0]
    assert sorted(api.sql("select trip_id, ride_id, share_id from case_links where case_id = %s", made["case_id"]), key=str) == sorted(
        [(x.id, a.ride, None), (None, None, share_id)], key=str)
    assert (unpaid(api, a), unpaid(api, b)) == (0, 6000)
    pay(api, a, 3000, 409, "BILLING_ON_HOLD")
    assert shares(api, b, c) == others


def test_early_dropoff_holds_once(api, work):  # noqa: F811
    x = finished(api, work)
    a = x.people[0]
    dropped(api, x, a)
    # 운영자가 확인하고 다시 청구했다
    api.sql("update order_shares set billing_hold = false, hold_case_id = null, settlement_status = 'BILLED' where ride_id = %s", a.ride)
    dropped(api, x, a)
    assert len(cases(api, a)) == 2
    assert hold(api, a) == (3000, 3000, "UNPAID", False, "BILLED", None)
    pay(api, a, 3000)


def test_early_dropoff_keeps_paid_and_other_reports(api, work):  # noqa: F811
    x = finished(api, work)
    a, b, _ = x.people
    pay(api, a, 3000)
    before = shares(api, *x.people)
    dropped(api, x, a)
    dropped(api, x, b, "EXTRA_CHARGE")
    assert shares(api, *x.people) == before


@pytest.mark.parametrize("is_settled_first", [True, False])
def test_early_dropoff_and_settlement_in_order(api, is_settled_first):
    x = finished(api, None)
    a = x.people[0]
    jobs = [lambda: settle(api, x), lambda: dropped(api, x, a)]
    with ThreadPoolExecutor(2) as pool:
        with transaction() as conn:
            conn.execute("select 1 from trips where trip_id = %s for update", (x.id,))
            sent = []
            for i, job in enumerate(jobs if is_settled_first else jobs[::-1]):
                sent.append(pool.submit(job))
                wait_for(api, i + 1)
        settled, made = [s.result(10) for s in (sent if is_settled_first else sent[::-1])]
    assert settled is True
    assert hold(api, a)[3:] == (True, "ESTIMATED", made["case_id"])
