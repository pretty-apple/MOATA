"""운영자의 배차 조회. 라우터·권한(TRIP_READ)은 공개 명세 확인 뒤에 붙인다. Postgres가 있어야 돈다."""
import asyncio
import json
import os

import psycopg
import pytest
from dispatch_world import World, install_clock
from test_dispatch_store import EMPTY

from dispatch import admin

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
SECRETS = ("pin", "127.07", "37.51", "payment", "CARD", "문정")


@pytest.fixture(scope="module")
def dsn():
    from conftest import temp_db
    with temp_db() as url:
        with psycopg.connect(url, autocommit=True) as conn:
            install_clock(conn)
        yield url


@pytest.fixture
def w(dsn):
    """C-1042는 기사 요청 중인 제안과 이력을 갖고, C-1043은 대기 중이다."""
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(EMPTY)
        world = World(conn).build()
        world.dsn = dsn
        world.set("13:04:02")
        world.add("operators", operator_id="OP-1", auth_subject="op", password_hash="x", display_name="이하늘", role="DRIVER_REVIEWER")
        world.proposal = world.add("proposals", shift_id="S-V1", pickup_at=world.at("13:14:00"), expires_at=world.at("13:05:00"),
                                   status="DRIVER_PENDING", route_plan="{}", entrance="동문")
        for call in ("C-1042", "C-1043"):
            world.add("offer_parties", proposal_id=world.proposal, call_id=call, solo_est=1, pooled_est=1, detour=0, wait=0)
        world.sql("update calls set status = 'PROVISIONAL', active_proposal_id = %s where call_id = 'C-1042'", world.proposal)
        for call, kind in (("C-1042", "HELD"), ("C-1043", "OTHER_CALL_ONLY")):
            world.add("dispatch_events", proposal_id=world.proposal, call_id=call, kind=kind, actor="SYSTEM", version=1,
                      created_at=world.at("13:03:00"), notified_at=world.at("13:03:01"))
        world.add("driver_requests", proposal_id=world.proposal, attempt_no=1, shift_id="S-V1", driver_id="D-V1", vehicle_id="V1",
                  requested_at=world.at("13:03:30"), expires_at=world.at("13:03:45"), closed_at=world.at("13:03:45"), close_reason="TIMEOUT")
        for call, status in (("C-1042", "REQUESTED"), ("C-1042", "PROVISIONAL"), ("C-1043", "REQUESTED")):
            world.add("call_events", call_id=call, after_status=status, actor="SYSTEM", occurred_at=world.at("13:03:00"))
        yield world


def run(w, function, *args, **kw):
    async def main():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            return await function(conn, "OP-1", *args, **kw)
    return asyncio.run(main())


def safe(value):
    text = json.dumps(value, ensure_ascii=False)
    assert not [s for s in SECRETS if s in text], text
    return value


def test_list_and_search(w):
    out = safe(run(w, admin.list_calls))
    assert (out["total_count"], out["page"], out["size"]) == (2, 1, 20)
    assert [c["call_id"] for c in out["items"]] == ["C-1043", "C-1042"]
    assert [c["call_id"] for c in run(w, admin.list_calls, status="REQUESTED")["items"]] == ["C-1043"]
    number = out["items"][1]["call_no"]
    for keyword in ("C-1042", str(number)):
        assert [c["call_id"] for c in run(w, admin.list_calls, keyword=keyword)["items"]] == ["C-1042"]
    assert run(w, admin.list_calls, keyword="없음")["items"] == []


@pytest.mark.parametrize("page, size", [(0, 20), (1, 0), (1, 101)])
def test_bad_page(w, page, size):
    with pytest.raises(ValueError):
        run(w, admin.list_calls, page=page, size=size)


def test_detail(w):
    out = safe(run(w, admin.call_detail, "C-1042"))
    assert (out["call_status"], out["headcount"], out["trip"]) == ("PROVISIONAL", 2, None)
    assert out["proposal"] == {"proposal_id": w.proposal, "status": "DRIVER_PENDING", "version": 1, "expires_at": w.z("13:05:00")}
    assert out["attempts"] == [{"attempt_no": 1, "driver_id": "D-V1", "requested_at": w.z("13:03:30"), "expires_at": w.z("13:03:45"),
                                "decision": None, "closed_at": w.z("13:03:45"), "close_reason": "TIMEOUT"}]
    waiting = run(w, admin.call_detail, "C-1043")
    assert (waiting["proposal"], waiting["attempts"], waiting["trip"]) == (None, [], None)


def test_dispatch_history_of_one_call(w):
    out = safe(run(w, admin.dispatch_events, "C-1042"))
    assert [(i["kind"], i["attempt_no"], i["occurred_at"]) for i in out["items"]] == [
        ("HELD", None, w.z("13:03:00")), ("DRIVER_REQUESTED", 1, w.z("13:03:30")), ("DRIVER_REQUEST_CLOSED", 1, w.z("13:03:45"))]
    assert out["total_count"] == 3 and out["items"][0]["notified_at"] == w.z("13:03:01")


def test_call_history_pages_are_stable_at_the_same_time(w):
    pages = [run(w, admin.call_events, "C-1042", page=n, size=1) for n in (1, 2, 3)]
    ids = [i["event_id"] for p in pages for i in p["items"]]
    assert len(ids) == 2 == len(set(ids)) and ids == sorted(ids) and pages[0]["total_count"] == 2


def test_trip_history_hides_the_passenger(w):
    trip = w.add("trips", shift_id="S-V1", final_proposal_id=w.proposal, plate_shown="서울 배차 V1")
    w.add("trip_events", trip_id=trip, event_type="ASSIGNED", actor="SYSTEM", occurred_at=w.at("13:04:00"))
    out = safe(run(w, admin.trip_events, trip))
    assert [set(i) for i in out["items"]] == [{"trip_event_id", "event_type", "reason", "actor", "occurred_at"}]
    w.sql("update calls set active_proposal_id = null, status = 'CONFIRMED' where call_id = 'C-1042'")
    assert run(w, admin.call_detail, "C-1043")["trip"] is None


@pytest.mark.parametrize("function", [admin.call_detail, admin.dispatch_events, admin.call_events, admin.trip_events])
def test_not_found_is_not_audited(w, function):
    with pytest.raises(admin.NotFound):
        run(w, function, "없음")
    assert w.count("audit_logs") == 0


def test_every_read_is_audited(w):
    run(w, admin.list_calls)
    run(w, admin.call_detail, "C-1042")
    run(w, admin.dispatch_events, "C-1042")
    run(w, admin.call_events, "C-1042")
    assert w.sql("select action, target_key from audit_logs order by created_at, audit_id") and w.count("audit_logs") == 4
    assert w.count("outbox") == 0


def test_shapes_the_operator_screen_reads(w):  # noqa: F811
    item = run(w, admin.list_calls)["items"][1]
    assert {"passenger_count", "active_proposal_id", "trip_id"} <= set(item)
    proposal, = run(w, admin.call_detail, "C-1042")["proposals"]
    assert proposal["proposal_id"] == w.proposal and proposal["representative_decision"] is None
    assert [(a["attempt_no"], a["vehicle_id"] is not None) for a in proposal["driver_requests"]] == [(1, True)]
    events = run(w, admin.dispatch_events, "C-1042")["items"]
    assert all(e["version"] == 1 and e["created_at"] == e["occurred_at"] for e in events)
