import asyncio
import os
import uuid
from types import SimpleNamespace

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from planning_world import add_curb, control, forecast, offers
from test_dispatch_driver_api import call, client as driver_client, reply  # noqa: F401
from test_dispatch_pipeline import connect, to_asked  # noqa: F401
from test_dispatch_store import dsn, run, w  # noqa: F401
from test_planning_ledger import apply_controls, finish, p, plan  # noqa: F401

from core import auth, http
from dispatch import repository as repo
from dispatch import shifts
from planning import driver_api
from prediction import router as prediction_router
from prediction import views

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
CURRENT = "/zone-recommendations/current"
ONE = forecast((1, 0))


@pytest.fixture
def client(p, connect, monkeypatch):  # noqa: F811
    for module in (auth, driver_api, views):
        monkeypatch.setattr(module, "db", SimpleNamespace(connection=connect))
    app = FastAPI()
    http.install(app)
    app.include_router(driver_api.router)
    app.include_router(prediction_router.router)
    with TestClient(app, raise_server_exceptions=False) as found:
        yield found


def current(client, p, driver):  # noqa: F811
    return call(client, p, "GET", CURRENT, driver=driver)


def answer(client, p, offer, driver, decision="ACCEPT", status=200, error=None, key=None):  # noqa: F811
    return call(client, p, "POST", f"/zone-recommendations/{offer}/responses", status, error, driver, key or uuid.uuid4(), json={"decision": decision})


def asked(p):  # noqa: F811
    plan(p, ask=ONE)
    (offer, driver), = p.sql("select recommendation_id, driver_id from zone_recommendations")
    return offer, driver


def events(p):  # noqa: F811
    return p.sql("select entity_key, payload->>'recommendation_id' from outbox where event_type = 'zone.recommended' order by outbox_id")


def add_offer(w, status="OFFERED"):  # noqa: F811
    w.sql("set session_replication_role = replica")
    w.sql("insert into zone_recommendations (recommendation_id, allocation_id, event_venue_id, shift_id, driver_id, vehicle_id, zone_id, slot_at, slot_end,"
          " status, reasons, distance_meters, drive_seconds, created_at, expires_at, responded_at)"
          " values ('zrc-1', 'none', 'VENUE-1', 'S-V1', 'D-V1', 'V1', 'A', %s, %s, %s, '{이유}', 1, 1, %s, %s, %s)",
          w.at("13:15:00"), w.at("13:20:00"), status, w.at("13:04:00"), w.at("13:30:00"), w.at("13:04:01") if status == "ACCEPTED" else None)
    w.sql("set session_replication_role = origin")


def test_a_recommendation_is_shown_then_accepted(client, p):  # noqa: F811
    others = {"D-V1", "D-V2", "D-V3"}
    assert all(current(client, p, d) is None for d in others)
    offer, driver = asked(p)
    shown = current(client, p, driver)
    place = p.sql("select st_y(vehicle_point::geometry), st_x(vehicle_point::geometry), zone_id from planning_targets where target_count > 0")[0]
    assert (shown["recommendation_id"], shown["status"], shown["expected_people"], shown["is_replay"]) == (offer, "OFFERED", None, False)
    assert (shown["pickup_zone"]["lat"], shown["pickup_zone"]["lng"], shown["pickup_zone"]["pickup_zone_id"]) == place
    assert shown["pickup_zone"]["name"] and shown["reasons"] and shown["distance_meters"] == 1000 and shown["drive_seconds"] == 300
    assert all(current(client, p, d) is None for d in others - {driver})
    assert answer(client, p, offer, driver) == {"recommendation_id": offer, "status": "ACCEPTED"}
    p.set("13:06:00")
    assert current(client, p, driver)["status"] == "ACCEPTED"
    assert events(p) == [(f"S-{driver[2:]}", offer)] * 2
    assert p.one("select duty_status from shifts where driver_id = %s", driver) == "ONLINE"


def test_the_same_key_gives_the_first_answer_even_after_it_ended(client, p):  # noqa: F811
    offer, driver = asked(p)
    key = uuid.uuid4()
    first = answer(client, p, offer, driver, key=key)
    p.sql("update zone_recommendations set status = 'CLOSED', closed_at = clock_timestamp()")
    assert answer(client, p, offer, driver, key=key) == first
    answer(client, p, offer, driver, "DECLINE", 409, "IDEMPOTENCY_KEY_REUSED", key)
    answer(client, p, offer, driver, "ACCEPT", 409, "RECOMMENDATION_CLOSED")
    assert offers(p)[0][2] == "CLOSED" and current(client, p, driver) is None


def test_others_and_missing_recommendations_look_the_same(client, p):  # noqa: F811
    offer, driver = asked(p)
    other = next(d for d in ("D-V1", "D-V2", "D-V3") if d != driver)
    answer(client, p, offer, other, status=404, error="RECOMMENDATION_NOT_FOUND")
    answer(client, p, "zrc_none", driver, status=404, error="RECOMMENDATION_NOT_FOUND")
    assert offers(p)[0][2] == "OFFERED" and len(events(p)) == 1


def test_a_late_answer_is_refused_and_stays_recorded(client, p):  # noqa: F811
    offer, driver = asked(p)
    p.set("13:04:33")
    assert current(client, p, driver) is None
    key = uuid.uuid4()
    answer(client, p, offer, driver, "ACCEPT", 409, "RECOMMENDATION_EXPIRED", key)
    assert offers(p)[0][2] == "EXPIRED" and len(events(p)) == 2
    answer(client, p, offer, driver, "ACCEPT", 409, "RECOMMENDATION_EXPIRED", key)
    assert offers(p)[0][2] == "EXPIRED" and len(events(p)) == 2


def test_a_controlled_place_is_refused(client, p):  # noqa: F811
    offer, driver = asked(p)
    control(p, offers(p)[0][1])
    answer(client, p, offer, driver, "ACCEPT", 409, "RECOMMENDATION_CLOSED")
    assert current(client, p, driver) is None and len(events(p)) == 2


def test_declining_hides_it(client, p):  # noqa: F811
    offer, driver = asked(p)
    assert answer(client, p, offer, driver, "DECLINE")["status"] == "DECLINED"
    assert current(client, p, driver) is None and len(events(p)) == 2


def test_the_periodic_close_tells_the_app_once(p):  # noqa: F811
    asked(p)
    p.set("13:04:33")
    assert [finish(p), finish(p)] == [1, 0]
    assert len(events(p)) == 2


def test_a_plan_that_is_not_saved_tells_nothing(p, monkeypatch):  # noqa: F811
    from planning.supply import ledger

    async def fail(*args):
        raise RuntimeError
    monkeypatch.setattr(ledger, "_save_idle", fail)
    with pytest.raises(RuntimeError):
        plan(p, ask=ONE)
    assert not offers(p) and not events(p)


def test_the_route_goes_to_the_recommended_side_of_the_road(client, p, monkeypatch):  # noqa: F811
    p.sql("update planning_places set permission = 'BLOCKED'")
    add_curb(p)
    apply_controls(p)
    offer, driver = asked(p)
    seen = []

    async def calculate(route):
        seen.append(route.destination)
        return {}
    monkeypatch.setattr(prediction_router.service, "calculate_route", calculate)
    here = {"lat": 37.5, "lng": 127.0}
    zone = p.one("select st_y(location::geometry) from zones where zone_id = 'R'"), p.one("select st_x(location::geometry) from zones where zone_id = 'R'")
    call(client, p, "POST", "/pickup-zones/R/route", driver=driver, json=here)
    answer(client, p, offer, driver)
    call(client, p, "POST", "/pickup-zones/R/route", driver=driver, json=here)
    target = p.sql("select st_y(vehicle_point::geometry), st_x(vehicle_point::geometry) from planning_targets where target_count > 0")[0]
    assert [(d.lat, d.lng, d.heading_degrees) for d in seen] == [(*zone, None), (*target, 90)] and zone != target


@pytest.mark.parametrize("status", ["OFFERED", "ACCEPTED"])
def test_a_confirmed_dispatch_ends_it_at_once(driver_client, w, connect, status):  # noqa: F811
    to_asked(w, connect)
    add_offer(w, status)
    assert reply(driver_client, w)["result"] == "CONFIRMED"
    assert w.sql("select status, close_reason from zone_recommendations") == [("CLOSED", "ACTUAL_DISPATCH")]
    assert events(w) == [("S-V1", "zrc-1")]


def test_a_dispatch_that_fails_to_save_leaves_it_open(driver_client, w, connect, monkeypatch):  # noqa: F811
    to_asked(w, connect)
    add_offer(w)
    note, seen = repo.note, []

    async def expire(conn, found, status, *args):
        if status == "CONFIRMED":
            seen.append(await repo.row(conn, "select status from zone_recommendations"))
            await conn.execute("update reservations set expires_at = clock_timestamp() - interval '1 second' where proposal_id = %s", (found["proposal_id"],))
        return await note(conn, found, status, *args)
    monkeypatch.setattr(repo, "note", expire)
    reply(driver_client, w, status=409, error="RECHECK_FAILED")
    assert seen == [{"status": "CLOSED"}] and not w.count("trips")
    assert w.sql("select status from zone_recommendations") == [("OFFERED",)] and not events(w)


def test_ending_the_shift_ends_it_too(w):  # noqa: F811
    w.sql("update calls set status = 'CANCELED'")
    add_offer(w, "ACCEPTED")

    async def undone(conn):
        async with conn.transaction():
            await shifts.end(conn, "D-V1", "S-V1")
            raise RuntimeError
    with pytest.raises(RuntimeError):
        run(w, undone)
    assert w.sql("select status from zone_recommendations") == [("ACCEPTED",)] and not events(w)
    run(w, lambda c: shifts.end(c, "D-V1", "S-V1"))
    assert w.sql("select status, close_reason from zone_recommendations") == [("CLOSED", "SHIFT_CLOSED")]
    assert events(w) == [("S-V1", "zrc-1")]


def test_an_unanswered_one_stays_expired_when_the_shift_ends_first(w):  # noqa: F811
    w.sql("update calls set status = 'CANCELED'")
    add_offer(w)
    w.sql("update zone_recommendations set expires_at = %s", w.at("13:04:02"))
    run(w, lambda c: shifts.end(c, "D-V1", "S-V1"))
    assert w.sql("select status, close_reason from zone_recommendations") == [("EXPIRED", "EXPIRED")]


def test_an_accepted_one_disappears_after_its_slot_even_without_the_worker(client, p):  # noqa: F811
    offer, driver = asked(p)
    answer(client, p, offer, driver)
    p.set("13:24:59")
    assert current(client, p, driver)["status"] == "ACCEPTED"
    p.set("13:25:00")
    assert current(client, p, driver) is None


def test_two_answers_at_once_give_one_result(client, p):  # noqa: F811
    offer, driver = asked(p)
    from planning.supply import ledger

    async def go():
        async def one(decision):
            async with await psycopg.AsyncConnection.connect(p.dsn) as conn:
                return await ledger.respond(conn, offer, driver, decision)
        return await asyncio.gather(one("ACCEPTED"), one("DECLINED"), return_exceptions=True)
    results = [str(r) for r in asyncio.run(go())]
    assert sorted(results) in (["ACCEPTED", "CLOSED"], ["CLOSED", "DECLINED"]) and len(events(p)) == 2
