"""저장된 예측을 실제 호출과 합치는 규칙과, 그 계획을 운영자가 읽는 API. 지금은 13:04:02, 계획 구간은 13:15와 13:20이다."""
import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import psycopg
import pytest
from conftest import SECRET, temp_db
from fastapi import FastAPI
from fastapi.testclient import TestClient
from planning_world import ORIGIN, add_forecast_tables, connect_to, estimate, forecast, offers, walk
from test_demand_inputs import move
from test_dispatch_admin_api import get, operator
from test_dispatch_store import dsn, run, w  # noqa: F401
from test_planning_ledger import p, plan, read_ledger, respond, waiting  # noqa: F401

from core import auth, http, permissions
from planning import admin_api, cycle, demand
from planning.contract import PlanningError
from reservations import service as reservations
from reservations.schemas import Place
from tools import fake_forecast

START = datetime.fromisoformat("2026-12-24T13:15:00+00:00")
AS_OF = datetime.fromisoformat("2026-12-24T13:04:00+00:00")
MINUTE, SECOND = timedelta(minutes=1), timedelta(seconds=1)
HERE = 962_300, 1_946_100  # ORIGIN 칸 안. 왼쪽 아래 모서리는 (962250, 1946000)이다
INSIDE = "SRID=4326;POINT(127.0731 37.5135)"
BUSAN = "SRID=4326;POINT(129.06 35.18)"
PATH = "/planning/status?event_venue_id=VENUE-1"


def team(name, size=1, pool=False):
    return {"id": name, "size": size, "pool": pool}


def cell(slot, *parties, **changed):
    return {"start_at": START + 5 * slot * MINUTE, "origin": ORIGIN, "status": "OK", "exits": 7, "parties": list(parties), **changed}


def saved(*rows):
    """세 구간의 예측. 두 구간만 주면 마지막은 0명이다."""
    rows = rows if len(rows) != 2 else (*rows, cell(2))
    return {"forecast_id": "f", "model_version": "m", "as_of": AS_OF, "valid_until": AS_OF + 2 * MINUTE, "rows": list(rows)}


def call(name="C", requested=AS_OF + SECOND, leaves=START, size=1, pool=False, at=HERE, slot=0, status="WAITING"):
    return {"call": name, "status": status, "hold_state": "HELD", "origin": 0, "slot": slot, "size": size, "pool": pool,
            "first_requested_at": requested, "leaves_at": leaves, "grid_point": at}


def compose(found, *ledger):
    return demand.compose(found, START, [ORIGIN], ledger)


def estimates(made):
    return [[q["id"] for q in r["parties"] if q["source"] == "ESTIMATE"] for r in made["rows"]]


def calls_in(made):
    return [q["id"] for r in made["rows"] for q in r["parties"] if q["source"] != "ESTIMATE"]


# 합치는 규칙

def test_without_a_forecast_only_calls_are_planned():
    made = compose(None, call())
    assert (made["forecast_id"], made["model_version"], made["unknown_cells"]) == (None, None, 2)
    assert estimates(made) == [[], []] and calls_in(made) == ["C"]


@pytest.mark.parametrize("late, left", [(0, ["a"]), (1, [])])
def test_only_a_call_made_after_the_forecast_takes_a_team_out(late, left):
    made = compose(saved(cell(0, team("a")), cell(1)), call(requested=AS_OF + late * SECOND))
    assert estimates(made)[0] == left and calls_in(made) == ["C"]


@pytest.mark.parametrize("leaves, left", [
    (START - SECOND, [["a"], ["b"]]), (START, [[], ["b"]]), (START + 5 * MINUTE - SECOND, [[], ["b"]]), (START + 5 * MINUTE, [["a"], []]),
    (START + 10 * MINUTE, [["a"], ["b"]])])
def test_a_team_is_taken_from_the_slot_the_caller_leaves_in(leaves, left):
    assert estimates(compose(saved(cell(0, team("a")), cell(1, team("b"))), call(leaves=leaves))) == left


@pytest.mark.parametrize("at, is_inside", [((962_250, 1_946_000), True), ((962_249.9, 1_946_000), False), ((962_300, 1_946_250), False)])
def test_a_call_from_another_cell_takes_nothing(at, is_inside):
    assert estimates(compose(saved(cell(0, team("a")), cell(1)), call(at=at)))[0] == ([] if is_inside else ["a"])


@pytest.mark.parametrize("size, pool, gone", [(2, True, "c"), (2, False, "b"), (4, False, "d"), (1, True, "a")])
def test_the_most_similar_team_is_taken_out(size, pool, gone):
    teams = team("a"), team("b", 2), team("c", 2, True), team("d", 3)
    assert estimates(compose(saved(cell(0, *teams), cell(1)), call(size=size, pool=pool)))[0] == [t["id"] for t in teams if t["id"] != gone]


def test_more_calls_than_expected_teams_leave_none():
    made = compose(saved(cell(0, team("a")), cell(1)), call("C"), call("D"))
    assert estimates(made)[0] == [] and calls_in(made) == ["C", "D"]


def test_a_dispatched_call_takes_a_team_out_but_is_not_planned():
    made = compose(saved(cell(0, team("a")), cell(1)), call(status="ASSIGNED"))
    assert estimates(made)[0] == [] and calls_in(made) == []


def test_an_unknown_cell_is_not_an_empty_one():
    made = compose(saved(cell(0, status="UNKNOWN", exits=None, parties=None), cell(1)), call())
    assert made["forecast_id"] == "f" and made["unknown_cells"] == 1 and calls_in(made) == ["C"]
    assert compose(saved(cell(0), cell(1)))["unknown_cells"] == 0


def test_an_unknown_cell_with_teams_is_not_trusted():
    made = compose(saved(cell(0, team("a")), cell(1, team("b"), status="UNKNOWN", exits=None)), call())
    assert made["forecast_id"] is None and calls_in(made) == ["C"]


def test_the_last_two_of_three_slots_are_used_after_the_boundary():
    made = compose(saved(cell(-1, team("old")), cell(0, team("a")), cell(1, team("b"))))
    assert estimates(made) == [["a"], ["b"]] and [r["start"] for r in made["rows"]] == ["2026-12-24T13:15:00Z", "2026-12-24T13:20:00Z"]


def test_a_forecast_that_knows_neither_slot_is_no_forecast():
    lost = {"status": "UNKNOWN", "exits": None, "parties": None}
    made = compose(saved(cell(0, **lost), cell(1, **lost), cell(2, team("z"))), call())
    assert (made["forecast_id"], made["valid_until"], made["unknown_cells"]) == (None, None, 2) and calls_in(made) == ["C"]


@pytest.mark.parametrize("value", ["", "   "])
@pytest.mark.parametrize("name", ["forecast_id", "model_version"])
def test_a_forecast_without_a_name_is_thrown_away(name, value):
    made = compose({**saved(cell(0, team("a")), cell(1)), name: value}, call())
    assert made["forecast_id"] is made["model_version"] is None and calls_in(made) == ["C"]


@pytest.mark.parametrize("rows", [
    [], [cell(0)], [cell(0), cell(1), cell(3)], [cell(1), cell(2), cell(3)], [cell(0), cell(1), cell(2), cell(3)], [cell(0), cell(1), cell(2, parties=1)],
    [cell(0, team("a")), cell(1), cell(2, team("a"))], [cell(0), cell(0), cell(1)], [cell(0), cell(1), cell(1, origin="다사62504600")], [cell(0, status="?"), cell(1)], [cell(0, exits=None), cell(1)],
    [cell(0, exits=-1), cell(1)], [cell(0, parties=None), cell(1)], [cell(0, team("a", 5)), cell(1)], [cell(0, team("a", True)), cell(1)],
    [cell(0, team("a", pool=None)), cell(1)], [cell(0, team("a")), cell(1, team("a"))], [cell(0, team("C")), cell(1)], [cell(0, team(None)), cell(1)],
    [cell(0, "a"), cell(1)]],
    ids=["빈 예측", "한 구간", "끊긴 구간", "늦은 구간", "네 구간", "뒤 구간의 숫자", "뒤 구간의 같은 팀", "겹친 칸", "모르는 격자", "모르는 상태", "인원 없음", "음수", "팀 없음", "5명", "참거짓", "동승 모름", "같은 팀", "호출과 같은 ID", "ID 없음", "글자"])
def test_a_broken_forecast_is_thrown_away_whole(rows):
    made = compose(saved(*rows), call())
    assert made["forecast_id"] is None and estimates(made) == [[], []] and calls_in(made) == ["C"]


# 저장된 예측

def store(p, name="f1", issued="13:03:30", until="13:05:30", status="OK", teams=(1, 0)):  # noqa: F811
    add_forecast_tables(p)
    p.add("demand_forecasts", forecast_id=name, event_venue_id="VENUE-1", model_version="m", as_of=p.at("13:03:00"), issued_at=p.at(issued),
          valid_until=p.at(until), status=status, reason=None if status == "OK" else "SOURCE_STALE")
    for slot, count in enumerate((*teams, 0)):
        p.add("demand_forecast_rows", forecast_id=name, start_at=START + 5 * slot * MINUTE, origin=ORIGIN, status="OK", exits=0, taxi_people=0,
              parties=json.dumps([team(f"{name}-{slot}-{n}") for n in range(count)]))


def test_a_saved_forecast_is_planned_without_any_replay(p):  # noqa: F811
    store(p)
    plan(p, ask=demand.read)
    assert p.sql("select forecast_id, model_version, unknown_cells, valid_until from planning_runs") == [("f1", "m", 0, p.at("13:05:30"))]
    assert len(offers(p)) == 1 and p.count("event_replays") == 0


@pytest.mark.parametrize("newer, used", [({"status": "UNKNOWN"}, "f1"), ({"until": "13:04:02"}, "f1"), ({}, "f2")], ids=["모름", "만료", "정상"])
def test_the_newest_usable_forecast_is_read(p, newer, used):  # noqa: F811
    store(p)
    store(p, "f2", issued="13:04:00", **{"until": "13:06:00", **newer})
    plan(p, ask=demand.read)
    assert p.one("select forecast_id from planning_runs") == used


@pytest.mark.parametrize("until", ["13:04:02", "13:04:02.9"])
def test_waiting_calls_are_planned_when_the_forecast_has_ended(p, until):  # noqa: F811
    store(p, until=until)
    waiting(p)
    plan(p, ask=demand.read)
    assert p.sql("select forecast_id, model_version, unknown_cells from planning_runs") == [(None, None, 2)]
    assert p.sql("select sum(team_count) from planning_targets") == [(1,)] and len(offers(p)) == 1


@pytest.fixture(scope="module")
def is_migrated():
    """예측 표를 마이그레이션이 만드는지. 시험이 만든 표와 섞이지 않게 새 DB에서 보고, 제약이 빠진 것을 알아채게 제약은 보지 않는다."""
    with temp_db() as url, psycopg.connect(url) as conn:
        return conn.execute("select to_regclass('public.demand_forecasts') is not null").fetchone()[0]


# 예측 담당의 마이그레이션이 있으면 DB가 반드시 먼저 거절해야 하는 변조와, 그 제약이 보는 열
REFUSED = {"demand_forecasts set valid_until = 'infinity'": "valid_until", "demand_forecasts set as_of = issued_at + interval '1 second'": "as_of"}
CHECKS = """
    select c.conname::text from pg_constraint c join pg_attribute a on a.attrelid = c.conrelid and a.attnum = any(c.conkey)
     where c.conrelid = 'public.demand_forecasts'::regclass and c.contype = 'c' and a.attname = %s"""


@pytest.mark.parametrize("change", [
    "demand_forecast_rows set start_at = 'infinity' where start_at = (select max(start_at) from demand_forecast_rows)",
    "demand_forecast_rows set start_at = '9999-12-31 23:59:59Z' where start_at = (select max(start_at) from demand_forecast_rows)",
    "demand_forecast_rows set parties = '[{\"id\": \"x\", \"size\": 1e5000, \"pool\": true}]'", "demand_forecast_rows set parties = (repeat('[', 12000) || repeat(']', 12000))::jsonb",
    "demand_forecasts set as_of = '-infinity'",
    *REFUSED,
    "demand_forecasts set issued_at = issued_at + interval '1 minute', valid_until = valid_until + interval '1 minute'"],
    ids=["끝없는 구간", "먼 구간", "긴 숫자", "깊은 괄호", "끝없는 기준", "끝없는 시한", "발행 뒤의 기준", "앞으로 발행"])
def test_a_forecast_that_cannot_be_trusted_leaves_the_calls(p, is_migrated, change):  # noqa: F811
    add_forecast_tables(p)
    waiting(p)
    if is_migrated and change in REFUSED:
        violation, overflow = psycopg.errors.CheckViolation, psycopg.errors.DatetimeFieldOverflow
        with p.conn.transaction(force_rollback=True):  # 거절된 예측은 저장도 함께 되돌아간다
            store(p)
            # 제약식이 시각을 빼면 무한한 시각은 참거짓을 내기 전에 계산 오류로 거절된다
            with pytest.raises((violation, overflow) if "'infinity'" in change else violation) as refused:
                p.sql(f"update {change}")
        if isinstance(refused.value, overflow):
            assert refused.value.diag.sqlstate == "22008"  # 이 오류에는 제약 이름이 없다
        else:
            assert (refused.value.diag.constraint_name,) in p.sql(CHECKS, REFUSED[change])
        assert p.count("demand_forecasts") == p.count("demand_forecast_rows") == 0
    else:
        store(p)
        p.sql(f"update {change}")
    plan(p, ask=demand.read)
    assert p.sql("select forecast_id, unknown_cells from planning_runs") == [(None, 2)] and p.one("select sum(team_count) from planning_targets") == 1


def test_without_the_forecast_tables_the_calls_are_still_planned(p):  # noqa: F811
    add_forecast_tables(p)
    waiting(p)
    p.sql("alter table public.demand_forecasts rename to gone")
    try:
        plan(p, ask=demand.read)
    finally:
        p.sql("alter table public.gone rename to demand_forecasts")
    assert p.sql("select forecast_id, unknown_cells from planning_runs") == [(None, 2)] and p.one("select sum(team_count) from planning_targets") == 1


def test_a_fake_forecast_is_planned_and_marked(p):  # noqa: F811
    add_forecast_tables(p)
    with psycopg.connect(p.dsn) as conn:
        fake_forecast.save(conn, "VENUE-1", [ORIGIN], p.at("13:04:01"))
    plan(p, ask=demand.read)
    assert p.sql("select model_version, unknown_cells from planning_runs") == [("FAKE", 0)]


def test_a_fake_forecast_is_refused_outside_a_local_database(monkeypatch):
    monkeypatch.setattr(fake_forecast.sys, "argv", ["fake_forecast.py", "VENUE-1", ORIGIN])
    monkeypatch.setattr(fake_forecast, "database_url", lambda: "postgresql://u:p@db.example.com/nmm")
    monkeypatch.setattr(fake_forecast.psycopg, "connect", lambda *_, **__: pytest.fail("DB에 연결함"))
    with pytest.raises(SystemExit, match="로컬"):
        fake_forecast.main()


@pytest.mark.parametrize("change", ["status = 'OK'", "status = 'UNKNOWN', reason = 'SOURCE_STALE'", "as_of = '-infinity'"])
def test_a_failed_read_is_not_taken_for_a_missing_forecast(p, change):  # noqa: F811
    store(p)
    p.sql(f"update demand_forecasts set {change}")
    p.sql("alter table public.demand_forecast_rows rename to gone")
    try:
        with pytest.raises(psycopg.errors.UndefinedTable):
            plan(p, ask=demand.read)
    finally:
        p.sql("alter table public.gone rename to demand_forecast_rows")
    assert not p.count("planning_runs")


def test_a_query_that_fails_on_a_value_is_not_taken_for_a_missing_forecast(p):  # noqa: F811
    store(p)
    p.sql("alter table public.demand_forecast_rows rename to gone")
    p.sql("create view public.demand_forecast_rows as select * from public.gone where 1 / (length(status) - length(status)) = 1")
    try:
        with pytest.raises(psycopg.errors.DivisionByZero):
            plan(p, ask=demand.read)
    finally:
        p.sql("drop view public.demand_forecast_rows")
        p.sql("alter table public.gone rename to demand_forecast_rows")
    assert not p.count("planning_runs")


def test_a_dispatched_call_canceled_while_planning_is_planned_again_soon(p):  # noqa: F811
    waiting(p)
    p.sql("update calls set status = 'CONFIRMED', requested_at = %s, origin = 'SRID=4326;POINT(127.0731 37.5135)' where call_id = 'C-1042'", p.at("13:04:01"))

    async def cancel():
        p.sql("update calls set status = 'CANCELED' where call_id = 'C-1042'")
    ask = forecast((1, 0), before=cancel, as_of=p.at("13:04:00"))
    assert asyncio.run(cycle.run(connect_to(p), "VENUE-1", [ORIGIN], ask, estimate(), walk=walk))[2]
    plan(p, ask=forecast((1, 0), as_of=p.at("13:04:00")))
    assert p.one("select sum(team_count) from planning_targets join planning_runs using (plan_id) where is_published") == 1


def rebook(p, ended="13:03:10", status="CANCELED", requested="13:03:30"):  # noqa: F811
    """13:03 기준 예측 한 칸에 두 팀. 같은 자리에 다시 예약한 한 팀을 합친다."""
    waiting(p)
    waiting(p, "C-1043")
    p.sql("update calls set origin = %s, scheduled_at = %s", INSIDE, START)
    p.sql(
        "update calls set requested_at = %s where call_id = 'C-1043'", p.at("13:02:00")
    )
    p.sql("update call_conditions set headcount = 2 where call_id = 'C-1043'")
    move(p.conn, "C-1043", ("REQUESTED", status, p.at(ended)))
    p.sql(
        "update calls set requested_at = %s, parent_call_id = 'C-1043' where call_id = 'C-1042'",
        p.at(requested),
    )
    store(p, teams=(2, 0))


def planned_teams(p):  # noqa: F811
    plan(p, ask=demand.read)
    assert p.one("select forecast_id from planning_runs") == "f1"
    return p.one("select sum(team_count) from planning_targets")


@pytest.mark.parametrize("status", ["CANCELED", "UNMATCHED"])
def test_rebooking_after_the_previous_call_ended_before_as_of(p, status):  # noqa: F811
    rebook(p, ended="13:02:59", status=status)
    assert planned_teams(p) == 2


@pytest.mark.parametrize("outside", ["cell", "slots", "venue"])
def test_rebooking_from_outside_the_forecast_takes_a_team_out(p, outside):  # noqa: F811
    rebook(p)
    if outside == "cell":
        p.sql("update calls set origin = %s where call_id = 'C-1043'", BUSAN)
    elif outside == "slots":
        p.sql(
            "update calls set scheduled_at = %s where call_id = 'C-1043'",
            START + 15 * MINUTE,
        )
    else:
        p.add("event_venues", event_venue_id="VENUE-2", name="옆 행사장")
        p.add(
            "zones",
            zone_id="Z2",
            event_venue_id="VENUE-2",
            name="옆",
            location=INSIDE,
            status="OPEN",
        )
        p.sql("update call_conditions set zone_id = 'Z2' where call_id = 'C-1043'")
    assert planned_teams(p) == 2


@pytest.mark.parametrize(
    "origin, leaves",
    [("SRID=4326;POINT(127.0731 37.5154)", START), (INSIDE, START + 5 * MINUTE)],
    ids=["cell", "slot"],
)
def test_rebooking_takes_a_team_out_at_the_new_place_or_time(p, origin, leaves):  # noqa: F811
    rebook(p)
    p.sql(
        "update calls set origin = %s, scheduled_at = %s where call_id = 'C-1043'",
        origin,
        leaves,
    )
    assert planned_teams(p) == 2


@pytest.mark.parametrize("change", ["size", "none", "nearby"])
def test_rebooking_in_the_same_cell_and_slot_keeps_the_forecast(p, change):  # noqa: F811
    rebook(p)
    if change == "size":
        p.sql("update call_conditions set headcount = 1 where call_id = 'C-1043'")
    elif change == "nearby":
        p.sql(
            "update calls set origin = 'SRID=4326;POINT(127.0732 37.5135)', scheduled_at = %s where call_id = 'C-1043'",
            START + 2 * MINUTE,
        )
    assert planned_teams(p) == 3


def test_rebooking_twice_back_to_the_original_slot_keeps_the_forecast(p):  # noqa: F811
    rebook(p)
    p.call("C-1044", "PA-3", p.at("13:03:15"), p.at("13:40:00"), [("P1x", 0)])
    p.sql("update calls set parent_call_id = 'C-1044' where call_id = 'C-1042'")
    p.sql(
        "update calls set parent_call_id = 'C-1043', origin = %s, scheduled_at = %s where call_id = 'C-1044'",
        INSIDE,
        START + 5 * MINUTE,
    )
    move(p.conn, "C-1044", ("REQUESTED", "CANCELED", p.at("13:03:20")))
    assert planned_teams(p) == 3


def test_rebooking_exactly_at_as_of_keeps_the_forecast(p):  # noqa: F811
    rebook(p, ended="13:03:00", requested="13:03:00")
    assert planned_teams(p) == 3


def booked(p, leaves=START, origin=INSIDE):  # noqa: F811
    waiting(p, "C-1043")
    p.sql(
        "update calls set requested_at = %s, scheduled_at = %s, origin = %s where call_id = 'C-1043'",
        p.at("13:02:00"),
        leaves,
        origin,
    )
    store(p, teams=(2, 0))


def change_booking(p, leaves=START, at="13:03:05", lng=127.0731):  # noqa: F811
    origin = Place(name="잠실", address="송파구", lat=37.5135, lng=lng)
    destination = Place(name="문정", address="송파구", lat=37.4952, lng=127.1144)
    version = p.one("select version from calls where call_id = 'C-1043'")
    run(
        p,
        lambda c: reservations._change(
            c, "C-1043", version, leaves, origin, destination, 8000
        ),
    )
    # 시험 시계는 clock_timestamp()만 바꾼다. 트랜잭션 시작 시각도 시험 날짜에 맞춘다.
    p.sql(
        "update call_events set occurred_at = %s where event_no = (select max(event_no)"
        " from call_events where call_id = 'C-1043' and reason = 'RESERVATION_CHANGED')",
        p.at(at),
    )


@pytest.mark.parametrize(
    "old, change, teams",
    [
        ({"origin": "SRID=4326;POINT(127.0731 37.5154)"}, {}, 2),
        ({"leaves": START + 5 * MINUTE}, {}, 2),
        ({}, {"leaves": START + 2 * MINUTE, "lng": 127.0732}, 3),
        ({"leaves": START + 5 * MINUTE}, {"at": "13:02:59"}, 3),
    ],
    ids=["cell", "slot", "nearby", "before"],
)
def test_edited_booking_is_compared_with_its_place_at_as_of(p, old, change, teams):  # noqa: F811
    booked(p, **old)
    change_booking(p, **change)
    assert planned_teams(p) == teams


@pytest.mark.parametrize(
    "old, changed, teams",
    [(START, START + 5 * MINUTE, 3), (START + 5 * MINUTE, START, 2)],
    ids=["15-20-15", "20-15-15"],
)
def test_rebooking_after_an_edit_uses_the_original_slot(p, old, changed, teams):  # noqa: F811
    booked(p, old)
    change_booking(p, changed)
    move(p.conn, "C-1043", ("REQUESTED", "CANCELED", p.at("13:03:10")))
    waiting(p)
    p.sql(
        "update calls set parent_call_id = 'C-1043', requested_at = %s, scheduled_at = %s,"
        " origin = %s where call_id = 'C-1042'",
        p.at("13:03:30"),
        START,
        INSIDE,
    )
    assert planned_teams(p) == teams


@pytest.mark.parametrize("second", ["13:03:05", "13:03:20"])
@pytest.mark.parametrize("old, middle, teams", [(0, 5, 3), (5, 0, 2)])
def test_two_edits_use_the_first_record_after_as_of(p, second, old, middle, teams):  # noqa: F811
    booked(p, START + old * MINUTE)
    change_booking(p, START + middle * MINUTE)
    change_booking(p, START, at=second)
    assert planned_teams(p) == teams


def test_edited_booking_uses_the_previous_zone_for_the_venue(p):  # noqa: F811
    booked(p)
    p.add("event_venues", event_venue_id="VENUE-2", name="옆 행사장")
    p.add(
        "zones",
        zone_id="Z2",
        event_venue_id="VENUE-2",
        name="옆",
        location=BUSAN,
        status="OPEN",
    )
    p.sql("update call_conditions set zone_id = 'Z2' where call_id = 'C-1043'")
    change_booking(p)
    assert planned_teams(p) == 2


def test_a_call_made_again_is_as_old_as_the_first_one(p):  # noqa: F811
    waiting(p)
    p.sql("update calls set origin = %s", INSIDE)
    p.sql("update call_conditions set ready_at = %s where call_id = 'C-1043'", START)
    p.sql("update calls set requested_at = %s where call_id = 'C-1043'", p.at("13:02:00"))
    p.sql("update calls set requested_at = %s, parent_call_id = 'C-1043' where call_id = 'C-1042'", p.at("13:03:30"))
    (found,) = read_ledger(p)
    assert found["first_requested_at"] == p.at("13:02:00") and found["leaves_at"] == START
    store(p)
    plan(p, ask=demand.read)
    assert p.one("select sum(team_count) from planning_targets") == 2
    p.sql("update calls set requested_at = %s where call_id = 'C-1043'", p.at("13:03:01"))
    east, north = read_ledger(p)[0]["grid_point"]
    assert 962_250 <= east < 962_500 and 1_946_000 <= north < 1_946_250
    plan(p, ask=demand.read)
    assert p.one("select sum(team_count) from planning_targets join planning_runs using (plan_id) where is_published") == 1


# 운영자 조회

@pytest.fixture
def client(p, monkeypatch):  # noqa: F811
    monkeypatch.setenv("JWT_SECRET", SECRET)
    for module in (auth, permissions, admin_api):
        monkeypatch.setattr(module, "db", SimpleNamespace(connection=connect_to(p)))
    app = FastAPI()
    http.install(app)
    app.include_router(admin_api.router)
    with TestClient(app, raise_server_exceptions=False) as http_client:
        yield http_client


def test_the_operator_reads_the_counts_the_drivers_were_asked_with(p, client):  # noqa: F811
    token = operator(p)
    assert get(client, token, PATH) is None
    plan(p, ask=forecast((3, 0)))
    respond(p, offers(p)[0][0], "ACCEPTED")
    plan(p, ask=forecast((2, 1)))
    found = get(client, token, PATH)
    assert (found["basis"], found["computed_at"], found["is_expired"], found["unknown_cell_count"]) == ("FORECAST", "2026-12-24T13:04:02Z", False, 0)
    keys = "pickup_zone_id", "team_count", "target_count", "capacity", "secured_count", "pending_count"
    assert sorted(tuple(t[k] for k in keys) for t in found["targets"]) == sorted(p.sql(
        "select zone_id, team_count, target_count, capacity, secured_count, pending_count from planning_targets join planning_runs using (plan_id)"
        " where is_published"))
    assert sum(t["secured_count"] for t in found["targets"]) == 1
    assert all(t["short_count"] == t["target_count"] - t["secured_count"] - t["pending_count"] for t in found["targets"])
    assert not {"driver_id", "vehicle_id", "call_id"} & set(found["targets"][0])


def test_idle_cars_are_those_nobody_was_asked_to_move(p, client):  # noqa: F811
    token = operator(p)
    plan(p, ask=forecast((1, 0)))
    assert get(client, token, PATH)["idle_taxi_count"] == 2
    plan(p, ask=forecast((1, 0)))  # 이어 가는 추천의 차도 빈 차로 세지 않는다
    assert get(client, token, PATH)["idle_taxi_count"] == 2


@pytest.mark.parametrize("seconds, count", [(300, 1), (3000, 0)], ids=["제시간", "늦음"])
def test_only_cars_that_arrive_in_time_are_idle(p, client, seconds, count):  # noqa: F811
    p.sql("update dispatch_presence set position = %s where shift_id = 'S-V3'", BUSAN)
    plan(p, ask=forecast((1, 0)), eta=estimate(seconds))
    assert get(client, operator(p), PATH)["idle_taxi_count"] == count


def test_idle_cars_are_not_counted_when_no_place_was_chosen(p, client):  # noqa: F811
    plan(p, ask=forecast((0, 0)))
    found = get(client, operator(p), PATH)
    assert found["targets"] == [] and found["idle_taxi_count"] is None


def test_a_car_seen_again_while_planning_waits_for_the_next_count(p, client):  # noqa: F811
    lost = "update dispatch_presence set recorded_at = recorded_at {0} interval '5 minutes', received_at = received_at {0} interval '5 minutes' where shift_id = 'S-V3'"
    p.sql(lost.format("-"))

    async def back():
        p.sql(lost.format("+"))
    token = operator(p)
    plan(p, ask=forecast((1, 0), before=back))
    assert get(client, token, PATH)["idle_taxi_count"] == 1  # 이 계획은 돌아온 차의 도착 시간을 재지 않았다
    plan(p, ask=forecast((1, 0)))
    assert get(client, token, PATH)["idle_taxi_count"] == 2


@pytest.mark.parametrize("is_same_car", [True, False], ids=["같은 차", "다른 차"])
def test_nothing_is_offered_while_an_offer_cannot_be_closed(p, is_same_car):  # noqa: F811
    plan(p, ask=forecast((1, 0)))
    if not is_same_car:
        for table in ("vehicles", "registrations"):
            p.sql(f"update {table} set taxi_type = 'LARGE' where vehicle_id = (select vehicle_id from zone_recommendations)")
    with psycopg.connect(p.dsn) as other:
        other.execute("select 1 from zone_recommendations for update")
        with pytest.raises(PlanningError, match="BUSY"):
            plan(p, ask=forecast((0, 1)))
    assert p.count("planning_runs") == 1 and [o[2] for o in offers(p)] == ["OFFERED"]
    plan(p, ask=forecast((0, 1)))
    assert p.one("select count(*) from zone_recommendations where closed_at is null") == 1


def test_a_plan_is_marked_when_it_ends_and_gone_after_its_last_slot(p, client):  # noqa: F811
    token = operator(p)
    plan(p, ask=forecast((0, 0)))
    assert get(client, token, PATH)["targets"] == []
    for clock, is_expired in (("13:06:01", False), ("13:06:02", True), ("13:24:59", True)):
        p.set(clock)
        assert get(client, token, PATH)["is_expired"] is is_expired
    p.set("13:25:00")
    assert get(client, token, PATH) is None


def test_plans_made_only_from_calls_say_so(p, client):  # noqa: F811
    async def nothing(*_):
        return None
    plan(p, ask=nothing)
    found = get(client, operator(p), PATH)
    assert found["basis"] == "CALLS_ONLY" and found["unknown_cell_count"] == 2


def test_only_operators_read_a_known_venue(p, client):  # noqa: F811
    assert client.get("/api/v1/admin" + PATH).status_code == 401
    get(client, operator(p), "/planning/status?event_venue_id=none", 404, "EVENT_VENUE_NOT_FOUND")
    get(client, operator(p, "DRIVER_REVIEWER"), "/planning/status", 400, "INVALID_REQUEST")
