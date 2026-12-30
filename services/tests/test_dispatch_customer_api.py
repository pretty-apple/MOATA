import asyncio
import os
import uuid
from types import SimpleNamespace

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from test_dispatch_driver_api import reply  # noqa: F401
from test_dispatch_pipeline import connect, to_asked, w  # noqa: F401
from test_dispatch_store import dsn  # noqa: F401

from accounts import sessions
from core import auth, http
from dispatch import cancel, contact_api, driver_api, recovery_api
from dispatch import router as customer_api

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


@pytest.fixture
def client(w, connect, monkeypatch):  # noqa: F811
    for module in (auth, cancel, contact_api, customer_api, driver_api, recovery_api):
        monkeypatch.setattr(module, "db", SimpleNamespace(connection=connect))
    app = FastAPI()
    http.install(app)
    app.include_router(customer_api.router)
    app.include_router(driver_api.router)
    app.include_router(recovery_api.router)
    app.include_router(contact_api.router)
    with TestClient(app, raise_server_exceptions=False) as http_client:
        yield http_client


def token(w, person):  # noqa: F811
    async def open_one():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            return await sessions.open_session(conn, "customer", w.member(person))
    return asyncio.run(open_one())["access_token"]


def ask(client, w, person, method, path, status=200, error=None, **kw):  # noqa: F811
    headers = {"Authorization": f"Bearer {token(w, person)}", **kw.pop("headers", {})}
    res = client.request(method, "/api/v1/customer" + path, headers=headers, **kw)
    body = res.json()
    assert (res.status_code, body["error"]) == (status, error), body
    return body["data"]


def test_assignment_after_accept(client, w, connect):  # noqa: F811
    to_asked(w, connect)
    ask(client, w, "P1", "GET", "/calls/C-1042/assignment", 409, "ASSIGNMENT_NOT_READY")
    trip = reply(client, w)["trip_id"]
    mine = ask(client, w, "P1", "GET", "/calls/C-1042/assignment")
    assert (mine["trip_id"], mine["call_status"], mine["trip_status"]) == (trip, "CONFIRMED", "ASSIGNED")
    assert mine["pickup"]["pickup_zone_id"] and mine["stops"] and mine["state_version"]
    other = ask(client, w, "P3", "GET", "/calls/C-1043/assignment")
    assert mine["party_pin"] != other["party_pin"]
    ask(client, w, "P1", "GET", "/calls/C-1043/assignment", 403, "NOT_CALL_MEMBER")
    ask(client, w, "P1", "GET", "/calls/none/assignment", 404, "CALL_NOT_FOUND")


def test_estimate_matches_what_cancel_accepts(client, w, connect):  # noqa: F811
    to_asked(w, connect)
    trip = reply(client, w)["trip_id"]
    before = w.count("trip_events")
    found = ask(client, w, "P2", "GET", "/calls/C-1042/cancellation-estimate")
    assert found["trip_id"] == trip and w.count("trip_events") == before
    assert (found["today_cancel_count"], found["will_be_restricted"], found["restricted_until"]) == (0, False, None)
    body = {"reason": "CHANGE_OF_PLAN", "confirmed_fee_krw": found["fee_krw"], "trip_id": found["trip_id"]}
    done = ask(client, w, "P2", "POST", "/calls/C-1042/cancellations", json=body, headers={"Idempotency-Key": str(uuid.uuid4())})
    assert done["fee_krw"] == found["fee_krw"]
    ask(client, w, "P2", "GET", "/calls/C-1042/cancellation-estimate", 409, "CALL_NOT_CANCELABLE")


def post(client, w, person, path, body, status=200, error=None, key=None):  # noqa: F811
    return ask(client, w, person, "POST", path, status, error, json=body, headers={"Idempotency-Key": str(key or uuid.uuid4())})


def left_alone(client, w, connect):  # noqa: F811
    """두 일행이 확정된 뒤 C-1042 일행이 취소한다."""
    to_asked(w, connect)
    trip = reply(client, w)["trip_id"]
    path = "/calls/C-1043/recovery-options"
    assert ask(client, w, "P3", "GET", path)["options"] == []
    post(client, w, "P2", "/calls/C-1042/cancellations", {"reason": "CHANGE_OF_PLAN", "trip_id": trip, "confirmed_fee_krw": ask(
        client, w, "P2", "GET", "/calls/C-1042/cancellation-estimate")["fee_krw"]})
    return ask(client, w, "P3", "GET", path)


def decision(shown, choice):
    base = {"state_version": shown["state_version"], "decision": choice}
    if choice != "DEPART_WITH_REMAINING":  # 확인값은 출발 선택에서만 보낸다
        return base
    return {**base, "confirmed_headcount": shown["remaining_passenger_count"], "confirmed_cap_krw": shown["party_fare_cap_krw"]}


def test_remaining_party_chooses_once(client, w, connect):  # noqa: F811
    shown = left_alone(client, w, connect)
    assert shown["options"] == ["DEPART_WITH_REMAINING", "FREE_CANCEL"]
    assert shown["situation"] == "OTHER_PARTY_CANCELED" and shown["party_fare_estimate_krw"] is None
    path = "/calls/C-1043/recovery-decisions"
    post(client, w, "P3", path, decision(shown, "REMATCH"), 409, "RECOVERY_OPTION_UNAVAILABLE")
    key = uuid.uuid4()
    done = post(client, w, "P3", path, decision(shown, "DEPART_WITH_REMAINING"), key=key)
    assert post(client, w, "P3", path, decision(shown, "DEPART_WITH_REMAINING"), key=key) == done
    after = ask(client, w, "P3", "GET", "/calls/C-1043/recovery-options")
    assert after["options"] == [] and after["state_version"] > shown["state_version"]
    post(client, w, "P3", path, decision(after, "FREE_CANCEL"), 409, "RECOVERY_OPTION_UNAVAILABLE")
    assert w.count("trip_events", "event_type = 'DEPART_WITH_REMAINING'") == 1 and w.count("trips", "status = 'ASSIGNED'") == 1


def test_remaining_party_cancels_for_free(client, w, connect):  # noqa: F811
    shown = left_alone(client, w, connect)
    path, key = "/calls/C-1043/recovery-decisions", uuid.uuid4()
    done = post(client, w, "P3", path, decision(shown, "FREE_CANCEL"), key=key)
    assert post(client, w, "P3", path, decision(shown, "FREE_CANCEL"), key=key) == done
    assert w.one("select status from calls where call_id = 'C-1043'") == "CANCELED" and w.count("trips", "status = 'ASSIGNED'") == 0


@pytest.mark.parametrize("is_choosing", [False, True])
def test_cancellation_after_choosing_to_depart_is_the_passengers_own(client, w, connect, is_choosing):  # noqa: F811
    """상대가 빠져서 한 취소는 세지 않는다. 남은 인원으로 가겠다고 고른 뒤의 취소는 1회다. 고르고 취소하는 것 모두 실제 API로 한다."""
    shown = left_alone(client, w, connect)
    if is_choosing:
        post(client, w, "P3", "/calls/C-1043/recovery-decisions", decision(shown, "DEPART_WITH_REMAINING"))
    path = "/calls/C-1043/cancellation-estimate"
    found = ask(client, w, "P3", "GET", path)
    assert found["today_cancel_count"] == 0
    post(client, w, "P3", "/calls/C-1043/cancellations",
         {"reason": "CHANGE_OF_PLAN", "confirmed_fee_krw": found["fee_krw"], "trip_id": found["trip_id"], "state_version": found["state_version"]})
    w.call("C-new", "PA-new", w.at("13:05:00"), None, [("P3-new", 0)], members={"P3-new": w.member("P3")})
    assert ask(client, w, "P3", "GET", path.replace("C-1043", "C-new"))["today_cancel_count"] == int(is_choosing)


def test_alternative_bays_are_read_only(client, w, connect):  # noqa: F811
    to_asked(w, connect)
    ask(client, w, "P1", "GET", "/calls/C-1042/pickup-alternatives", 409, "ASSIGNMENT_NOT_READY")
    reply(client, w)
    before = w.sql("select bay_id, status from reservations")
    found = ask(client, w, "P1", "GET", "/calls/C-1042/pickup-alternatives")
    assert not found["current_bay"]["is_blocked"]
    assert found["current_bay"]["bay_id"] not in [b["bay_id"] for b in found["same_zone_bays"]]
    assert found["alternatives"] == [] and found["current"]["name"] and not found["current"]["is_closed"]
    assert w.sql("select bay_id, status from reservations") == before


def test_messages_and_arrival_between_parties(client, w, connect):  # noqa: F811
    to_asked(w, connect)
    ask(client, w, "P1", "GET", "/calls/C-1042/messages", 409, "ASSIGNMENT_NOT_READY")
    reply(client, w)
    path, key = "/calls/C-1042/messages", uuid.uuid4()
    headers = {"Idempotency-Key": str(key)}
    sent = ask(client, w, "P1", "POST", path, 201, json={"body": "곧 도착해요"}, headers=headers)
    assert ask(client, w, "P1", "POST", path, 201, json={"body": "곧 도착해요"}, headers=headers) == sent
    assert [m["message_id"] for m in ask(client, w, "P2", "GET", path)["items"]] == [sent["message_id"]]
    assert ask(client, w, "P2", "GET", f"{path}?after={sent['message_id']}")["items"] == []
    ask(client, w, "P3", "GET", path, 403, "NOT_CALL_MEMBER")

    def arrival(person, call, body, status=201, error=None):
        return ask(client, w, person, "POST", f"/calls/{call}/arrival-updates", status, error, json=body,
                   headers={"Idempotency-Key": str(uuid.uuid4())})
    later = "2099-01-01T00:00:00Z"
    arrival("P3", "C-1043", {"type": "REPLY", "expected_arrival_at": later}, 409, "NO_ARRIVAL_QUESTION")
    arrival("P1", "C-1042", {"type": "ASK", "expected_arrival_at": later}, 400, "INVALID_REQUEST")
    arrival("P1", "C-1042", {"type": "ASK"})
    assert arrival("P3", "C-1043", {"type": "REPLY", "expected_arrival_at": later})["expected_arrival_at"]
    assert w.count("arrival_updates") == 2


def test_closed_bay_is_shown_as_blocked(client, w, connect):  # noqa: F811
    to_asked(w, connect)
    reply(client, w)
    w.sql("update bays set status = 'CLOSED' where bay_id = (select bay_id from reservations where status <> 'RELEASED')")
    assert ask(client, w, "P1", "GET", "/calls/C-1042/pickup-alternatives")["current_bay"]["is_blocked"]


@pytest.mark.parametrize("status", ["NO_SHOW", "ALIGHTED"])
def test_a_rider_who_left_cannot_contact_anyone(client, w, connect, status):  # noqa: F811
    to_asked(w, connect)
    reply(client, w)
    w.sql("update trip_passengers set status = %s where participant_id = (select participant_id from party_members where member_id = %s)",
          status, w.member("P1"))
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    ask(client, w, "P1", "GET", "/calls/C-1042/messages", 409, "CONTACT_NOT_ALLOWED")
    ask(client, w, "P1", "POST", "/calls/C-1042/messages", 409, "CONTACT_NOT_ALLOWED", json={"body": "가요"}, headers=headers)
    ask(client, w, "P1", "POST", "/calls/C-1042/arrival-updates", 409, "CONTACT_NOT_ALLOWED", json={"type": "ASK"}, headers=headers)
    ask(client, w, "P1", "GET", "/calls/C-1042/pickup-alternatives", 409, "PICKUP_CHANGE_NOT_AVAILABLE")
    assert w.count("messages") == w.count("arrival_updates") == 0
    ask(client, w, "P2", "GET", "/calls/C-1042/messages")


def another_zone(w, monkeypatch, valid_until="2099-01-01T00:00:00Z"):  # noqa: F811
    """원 작업에 다른 승차장(POINT-02) 후보와 견적을 합성해 넣는다."""
    monkeypatch.setenv("DISPATCH_ROUTE_COST_VERSION", w.j["request"]["route_cost_version"])
    request, result = w.sql("select request_body, result_body from dispatch_jobs")[0]
    chosen = w.one("select candidate_id from dispatch_context")
    original = next(c for c in result["candidates"] if c["candidate_id"] == chosen)
    other = {**original, "candidate_id": "ALT", "pickup_point_id": "POINT-02"}
    result["candidates"].append(other)
    for asked in request["calls"]:
        asked["pickup_candidates"] = [p for p in asked["pickup_candidates"] if p["pickup_point_id"] != "POINT-02"] + [
            {**asked["pickup_candidates"][0], "pickup_point_id": "POINT-02", "walk_seconds": 240}]
    w.sql("update dispatch_jobs set request_body = %s, result_body = %s", Jsonb(request), Jsonb(result))
    basis, quote = w.sql("select basis, quote_body from dispatch_quotes where candidate_id = %s and quote_body is not null", chosen)[0]
    basis = {**basis, "candidate": other}
    quote = {**quote, "quote_id": "q_alt", "candidate_id": "ALT", "valid_until": valid_until}
    w.sql("insert into dispatch_quotes (quote_request_id, job_id, candidate_id, basis, requested_at, quote_id, quote_body, received_at)"
          " select 'qr_alt', job_id, 'ALT', %s, now(), 'q_alt', %s, now() from dispatch_context", Jsonb(basis), Jsonb(quote))


def alternatives(client, w, person="P1", call="C-1042", status=200, error=None):  # noqa: F811
    return ask(client, w, person, "GET", f"/calls/{call}/pickup-alternatives", status, error)


def test_other_zone_is_compared_without_changing_anything(client, w, connect, monkeypatch):  # noqa: F811
    to_asked(w, connect)
    reply(client, w)
    assert alternatives(client, w)["other_zones"] == []
    another_zone(w, monkeypatch)
    before = w.sql("select bay_id, status from reservations"), w.count("dispatch_quotes"), w.count("outbox")
    found = alternatives(client, w)
    assert [z["walk_seconds"] for z in found["other_zones"]] == [240] and found["other_zones"][0]["needs_consent"]
    assert "C-1043" not in str(found)
    assert (w.sql("select bay_id, status from reservations"), w.count("dispatch_quotes"), w.count("outbox")) == before
    alternatives(client, w, "P3", "C-1042", 404, "CALL_NOT_FOUND")


@pytest.mark.parametrize("broken", ["quote", "cost"])
def test_other_zone_without_valid_evidence_is_hidden(client, w, connect, monkeypatch, broken):  # noqa: F811
    to_asked(w, connect)
    reply(client, w)
    another_zone(w, monkeypatch, "2000-01-01T00:00:00Z" if broken == "quote" else "2099-01-01T00:00:00Z")
    if broken == "cost":
        monkeypatch.setenv("DISPATCH_ROUTE_COST_VERSION", "other")
    found = alternatives(client, w)
    assert found["other_zones"] == [] and found["other_zones_reason"] in ("NO_VALID_ALTERNATIVE", "ROUTE_COST_OUTDATED")


def test_free_cancel_takes_no_confirmation_values(client, w, connect):  # noqa: F811
    shown = left_alone(client, w, connect)
    path = "/calls/C-1043/recovery-decisions"
    post(client, w, "P3", path, {**decision(shown, "DEPART_WITH_REMAINING"), "decision": "FREE_CANCEL"}, 400, "INVALID_REQUEST")
    done = post(client, w, "P3", path, decision(shown, "FREE_CANCEL"))
    assert (done["decision"], done["call_status"]) == ("FREE_CANCEL", "CANCELED")
