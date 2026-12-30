"""#299 일행 전용 호출이 워커의 즉시 배차 흐름에서 기사 요청과 운행까지 간다. 도보·도로·도착 시각은 공급 대역이다."""
import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.types.json import Jsonb
from test_dispatch_party_inputs import PARTY, add_route
from test_dispatch_solo_inputs import POINT, Sources, area
from test_dispatch_solo_resume import stop_before_hold, written
from test_dispatch_store import dsn, run, w  # noqa: F401
from test_fare_estimates import RULE

from dispatch import pipeline, recovery, service, solo_resume
from fares import quotes

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
CALL = "C-P1"
ORDER = (["P2R-2"], ["P1R-1"], ["P3R-3"])
SHARED = (["P3R-3"], ["P1R-1", "P2R-2"])


def add_party(w, stops=ORDER, **route):  # noqa: F811
    """P06에서 확정한 경로로 P07이 접수한 일행 전용 호출."""
    add_route(w, stops=stops, **route)
    if stops == SHARED:
        w.sql("update party_members set dropoff = (select dropoff from party_members where participant_id = 'P1R-1') where participant_id = 'P2R-2'")
    w.add("calls", call_id=CALL, party_id=PARTY, policy_id="FARE-12", origin=POINT, origin_name="잠실종합운동장", mode="PARTY_ONLY",
          route_plan_id="RP-1", requested_at=w.at("13:04:00"), wait_limit_at=w.at("13:19:00"), payment_type="CARD", request_key=CALL)
    w.add("call_conditions", call_id=CALL, ready_at=w.at("13:04:00"), headcount=3, taxi_type="MEDIUM", walk_limit=8, wait_limit=15, detour_limit=10)


def along_the_way(answers):
    """확인한 순서로 가면 아무도 돌아가지 않는 도로."""
    def seconds(leg):
        return 300 if leg["from"].startswith("STOP") else 300 * int(leg["to"].split("-")[1])
    return [a | {"duration_seconds": seconds(a)} for a in answers]


@pytest.fixture
def worker(w, monkeypatch):  # noqa: F811
    w.sql("update fare_policies set fare_rule = %s", Jsonb(RULE))
    sources = Sources(w, walk=120)
    sources.change = along_the_way

    @asynccontextmanager
    async def connect():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            yield conn

    async def load(conn, zones=(), **kw):
        return w.supply()

    async def within(call_id):
        return area(w, "B")

    async def is_current(version, valid_until):
        return True
    monkeypatch.setattr(pipeline.supply, "source", object())
    monkeypatch.setattr(pipeline.supply, "load", load)
    given = pipeline.SoloSources(within, sources.walks, sources.legs, sources.cost_version, 60, is_current)
    return SimpleNamespace(sources=sources, start=lambda: asyncio.run(pipeline.start_solo(connect, given)),
                           cycle=lambda: asyncio.run(recovery.run_once(pipeline.recovery_ports(connect))))


@pytest.mark.parametrize("stops", [ORDER, SHARED], ids=["세 곳", "두 명이 같은 곳"])
def test_a_party_call_becomes_one_trip_in_the_confirmed_order(w, worker, stops):  # noqa: F811
    add_party(w, stops)
    for _ in range(2):  # 다시 시작해도 한 건이다
        worker.start()
        worker.cycle()
    assert written(w) == (1, 1, 1, 1, 0)
    assert w.sql("select seat_count from reservations") == [(3,)]
    assert w.sql("select rep_by from dispatch_context") == [(None,)]  # 대표 동의(P08)를 기다리지 않는다

    pid = w.one("select proposal_id from proposals")
    body = {"version": 1, "attempt_no": 1, "decision": "ACCEPTED", "decline_reason": None}
    assert run(w, lambda c: service.reply_driver(c, "D-V1", pid, body, uuid.uuid4(), "accept", w.supply()))["outcome"] == "APPLIED"
    worker.start()
    worker.cycle()
    assert written(w) == (1, 1, 1, 1, 1)
    assert run(w, lambda c: solo_resume.read(c, CALL)).action == "ASSIGNED"
    dropped = w.sql("select s.sequence, array_agg(p.participant_id order by p.participant_id) from trip_stops s"
                    " join trip_passengers p on p.dropoff_stop_id = s.stop_id where s.kind = 'DROPOFF' group by s.sequence order by s.sequence")
    assert dropped == [(i, ids) for i, ids in enumerate(stops, 2)]


@pytest.mark.parametrize("route", [{"status": "DRAFT"}, {"confirmed": 1}, {"version": 3}], ids=["미확정", "옛 버전 확인", "다른 버전"])
def test_a_route_not_confirmed_by_everyone_starts_nothing(w, worker, route):  # noqa: F811
    add_party(w, **route)
    worker.start()
    assert written(w) == (0, 0, 0, 0, 0)
    assert worker.sources.asked_legs == []


@pytest.mark.parametrize("way", [("STOP-1", "STOP-2"), ("POINT-01", "STOP-3")], ids=["정차 사이", "승차에서 하차"])
def test_a_missing_road_is_not_replaced_by_another_order(w, worker, way):  # noqa: F811
    add_party(w)
    worker.sources.change = lambda answers: [
        a | {"status": "NO_ROUTE"} if (a["from"], a["to"]) == way else a for a in along_the_way(answers)]
    worker.start()
    assert written(w) == (0, 0, 0, 0, 0)


def test_a_detour_over_the_limit_holds_nothing(w, worker):  # noqa: F811
    add_party(w)
    worker.sources.change = lambda answers: [a | {"duration_seconds": 900} for a in answers]  # 마지막 사람이 30분 돌아간다
    worker.start()
    assert written(w)[1:] == (0, 0, 0, 0)


WITHDRAWN = "update party_members set confirmed_route_version = 1 where participant_id = 'P3R-3'"


def test_a_confirmation_withdrawn_after_registration_holds_nothing(w, worker, monkeypatch):  # noqa: F811
    add_party(w)
    resume = stop_before_hold(monkeypatch)
    worker.start()
    resume()
    w.sql(WITHDRAWN)
    worker.start()
    assert written(w) == (1, 0, 0, 0, 0)


def test_a_confirmation_withdrawn_while_quoting_holds_nothing(w, worker, monkeypatch):  # noqa: F811
    add_party(w)
    make_quote = quotes.make_quote

    async def withdrawn_meanwhile(conn, basis):
        quote = await make_quote(conn, basis)
        w.sql(WITHDRAWN)
        return quote
    monkeypatch.setattr(quotes, "make_quote", withdrawn_meanwhile)
    worker.start()
    assert written(w) == (1, 0, 0, 0, 0)
