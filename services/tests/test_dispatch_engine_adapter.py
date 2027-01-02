import asyncio
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone

import pytest
from psycopg.types.json import Jsonb
from test_dispatch_views import ask, confirm, dsn, run, trip_view, w  # noqa: F401

from dispatch import engine_adapter as adapter
from dispatch import views
from dispatch.service import request_view

needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
NOW = datetime(2026, 12, 24, 13, 4, tzinfo=timezone.utc)


@dataclass(frozen=True)
class Selected:
    job_id: str
    candidate_id: str
    quote_request_id: str
    quote_id: str
    supply: dict


@pytest.mark.parametrize("reply", ["REPLAY", "REQUOTE", "STALE_CANDIDATE"])
def test_selected_is_built_once_and_the_reply_is_untouched(reply):
    got, conn, supply = [], object(), {"etas": {}}

    async def propose(*args):
        got.append(args)
        return reply
    out = asyncio.run(adapter.proposer(Selected, propose)(conn, "J", "C", "QR", "Q", supply))
    assert out == reply and got == [(conn, Selected("J", "C", "QR", "Q", supply))]
    assert got[0][1].supply is supply


def test_eta_source_passes_only_allowed_fields():
    got = []

    async def estimate(*args):
        got.append(args)
        return []
    ask_eta, version = adapter.eta_source(estimate, "MAP-2")
    car = {"driver_id": "d", "vehicle_id": "v", "lat": 1, "lng": 2, "recorded_at": NOW, "seq": 3, "shift_id": "s"}
    asyncio.run(ask_eta({"zone_id": "B", "pickup_point_id": "P", "lat": 1, "lng": 2}, [car], NOW))
    pickup, candidates, depart_at = got[0]
    assert version == "MAP-2" and pickup == {"pickup_point_id": "P", "lat": 1, "lng": 2} and depart_at == NOW
    assert set(candidates[0]) == {"driver_id", "vehicle_id", "lat", "lng", "recorded_at"}


@pytest.mark.parametrize("version", [None, "", "  ", 2])
def test_no_cost_version_no_source(version):
    assert adapter.eta_source(None, version) is None


def test_ports_use_a_fresh_connection():
    got, opened = [], []

    @asynccontextmanager
    async def connect():
        opened.append(object())
        yield opened[-1]

    async def consume_next(conn, proposal_id, *, supply):
        got.append((conn, proposal_id, supply))

    async def open_attempt(*args):
        got.append(args)
        return "r"

    async def main():
        first = await adapter.consume_port(connect, consume_next)("p", {"a": 1})
        second = await adapter.open_port(connect, open_attempt)("p", 1, 0, {"a": 2})
        return first, second
    assert asyncio.run(main()) == (None, "r")
    assert got == [(opened[0], "p", {"a": 1}), (opened[1], "p", 1, 0, {"a": 2})]


def material(w, **changes):
    w.add("dispatch_jobs", job_id="J-1", request_body="{}", basis="{}")
    w.sql("update party_members set dropoff_address = '서울 송파구 문정동 100-1' where participant_id in ('P1', 'P2', 'P3')")
    stops = [{"alight": ["P1", "P2"]}, {"alight": ["P3"]}]
    snapshot = {"seat_count": 3, "quote": {"estimated_income_krw": 24000}, "route_plan": {"stops": stops}, **changes}
    w.add("dispatch_context", proposal_id=w.proposal, job_id="J-1", candidate_id="c", zone_id="B", held_at=w.at("13:04:00"),
          secure_by=w.at("13:05:00"), quote_id="q", quote_until=w.at("13:07:00"), snapshot=Jsonb(snapshot))


def current(w, shown):
    def request_view(p, attempt):
        shown.append((p, attempt))
        return {"proposal_id": p["proposal_id"]}
    return run(w, views.driver_current, "D-V1", adapter.request_viewer(request_view), trip_view)


@needs_db
def test_request_material_without_private_data(w):
    ask(w)
    material(w)
    shown = []
    assert current(w, shown)["pending_request"]["proposal_id"] == w.proposal
    p, attempt = shown[0]
    assert (p["place"]["bay"]["bay_id"], p["snapshot"]["seat_count"], attempt["attempt_no"]) == ("B-3", 3, 1)
    assert set(p["calls"]["C-1042"]["people"][0]) == {"participant_id", "dropoff_address"}


@needs_db
def test_driver_sees_the_bay_name(w):
    name = w.one("select bay_no from bays where bay_id = 'B-3'") + "번 칸"
    ask(w)
    material(w)
    pending = run(w, views.driver_current, "D-V1", adapter.request_viewer(request_view), trip_view)["pending_request"]
    assert (pending["pickup"]["bay_id"], pending["pickup"]["bay_name"]) == ("B-3", name)
    trip = confirm(w)
    shown = run(w, views.trip_view, "D-V1", trip)["pickup"]
    assert (shown["bay_id"], shown["bay_name"]) == ("B-3", name)


@needs_db
@pytest.mark.parametrize("changes", [
    {"quote": {}}, {"route_plan": {"stops": [{"alight": ["P1", "P2"]}, {"alight": ["없음"]}]}},
    {"route_plan": {"stops": [{"alight": ["P1", "P2"]}]}}, {"route_plan": {"stops": [{"alight": ["P1", "P1"]}, {"alight": ["P3"]}]}}, {"route_plan": {"stops": []}}, {"route_plan": {"stops": [{"alight": []}]}},
    {"seat_count": None}, {"seat_count": 0}, {"seat_count": True}, {"quote": {"estimated_income_krw": None}}])
def test_missing_material_shows_nothing(w, changes):
    ask(w)
    material(w, **changes)
    shown = []
    assert current(w, shown)["pending_request"] is None and shown == []


def solo(w, seats, **changes):
    """C-1042를 대표 P1 한 명만 저장한 단독 호출로 바꾼다."""
    ask(w)
    material(w, **{"seat_count": seats, "route_plan": {"stops": [{"alight": ["P1"]}]}, **changes})
    w.sql("delete from offer_parties where proposal_id = %s and call_id <> 'C-1042'", w.proposal)
    w.sql("delete from party_members where party_id = (select party_id from calls where call_id = 'C-1042') and participant_id <> 'P1'")
    w.sql("update calls set mode = 'SOLO' where call_id = 'C-1042'")
    w.sql("update call_conditions set headcount = %s where call_id = 'C-1042'", seats)
    w.sql("update reservations set seat_count = %s", seats)


@needs_db
@pytest.mark.parametrize("seats", [1, 2, 4])
def test_call_of_one_stored_rider_is_shown_with_its_headcount(w, seats):
    solo(w, seats)
    shown = []
    assert current(w, shown)["pending_request"]["proposal_id"] == w.proposal
    assert shown[0][0]["snapshot"]["seat_count"] == seats


@needs_db
@pytest.mark.parametrize("change", [
    "update dispatch_context set snapshot = snapshot || '{\"seat_count\": 3}'", "update reservations set seat_count = 1",
    "update call_conditions set headcount = 4 where call_id = 'C-1042'", "delete from call_conditions where call_id = 'C-1042'",
    "update party_members set invite_status = 'DECLINED' where participant_id = 'P1'",
    "update dispatch_context set snapshot = jsonb_set(snapshot, '{route_plan,stops}', '[]')",
], ids=["제안 좌석", "확보 좌석", "신청 인원", "조건 없음", "수락하지 않은 참여자", "하차지 없음"])
def test_solo_request_that_does_not_match_what_was_held_is_not_shown(w, change):
    solo(w, 2)
    assert current(w, [])["pending_request"]
    w.sql(change)
    shown = []
    assert current(w, shown)["pending_request"] is None and shown == []


@needs_db
@pytest.mark.parametrize("change", ["update reservations set seat_count = 2", "update party_members set invite_status = 'DECLINED' where participant_id = 'P2'"],
                         ids=["확보 좌석", "수락하지 않은 참여자"])
def test_pool_request_that_does_not_match_what_was_held_is_not_shown(w, change):
    ask(w)
    material(w)
    w.sql(change)
    assert current(w, [])["pending_request"] is None


@needs_db
def test_reading_does_not_wait_for_locks(w):
    ask(w)
    material(w)
    with w.conn.transaction():
        w.sql("select 1 from proposals for update")
        w.sql("select 1 from driver_requests for update")
        assert current(w, [])["pending_request"]
