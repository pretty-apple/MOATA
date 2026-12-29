"""전원 확인이 끝난 일행 경로를 저장된 순서 그대로 읽는다. 아무것도 쓰지 않는다."""
import json
import os

import pytest
from psycopg.types.json import Jsonb
from test_dispatch_store import dsn, run, w  # noqa: F401

from dispatch import party_inputs

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
PARTY = "PA-R"
PEOPLE = ["P1R-1", "P2R-2", "P3R-3"]
CALL = "C-R"
TABLES = ("parties", "party_members", "route_plans", "calls", "call_conditions")


def add_route(w, stops=(["P2R-2"], ["P1R-1"], ["P3R-3"]), mode="PARTY_ONLY", status="CONFIRMED", confirmed=2, version=2):
    """P06이 저장하는 모양. stops는 저장한 하차 순서대로의 참여자 묶음이다."""
    w.add("parties", party_id=PARTY, party_status="ACTIVE", mode=mode, route_version=2, origin="SRID=4326;POINT(127.0731 37.5154)")
    for seq, participant in enumerate(PEOPLE):
        w.person(participant, PARTY, seq)
    w.sql("update party_members set confirmed_route_version = %s where party_id = %s", confirmed, PARTY)
    saved = [{"sequence": i, "participant_ids": list(ids), "name": f"정차 {i}"} for i, ids in enumerate(stops, 1)]
    w.add("route_plans", route_plan_id="RP-1", party_id=PARTY, status=status, route_version=version, taxi_type="MEDIUM", detour_limit=10,
          duration_seconds=900, total_fare_est=9000, stops=Jsonb(saved))


def read(w, plan="RP-1", version=2, party=PARTY):
    return run(w, lambda conn: party_inputs.read(conn, party, plan, version))


def add_call(w, **route):
    """P07이 저장하는 모양. 호출에는 경로 ID만 있고 버전은 없다."""
    add_route(w, **route)
    w.add("calls", call_id=CALL, party_id=PARTY, route_plan_id="RP-1", policy_id="FARE-12", origin="SRID=4326;POINT(127.0731 37.5154)", origin_name="잠실",
          mode="PARTY_ONLY", requested_at=w.at("13:04:00"), wait_limit_at=w.at("13:19:00"), payment_type="CARD", request_key=CALL)
    w.add("call_conditions", call_id=CALL, ready_at=w.at("13:04:00"), headcount=len(PEOPLE), taxi_type="MEDIUM", wait_limit=15, detour_limit=10)


def read_call(w, call=CALL):
    return run(w, lambda conn: party_inputs.read_for_call(conn, call))


def same(w, found):
    return run(w, lambda conn: party_inputs.is_unchanged(conn, found))


def said(found):
    return found["outcome"], found["reason"]


def snapshot(w):
    return [w.sql(f"select t::text from {table} t order by 1") for table in TABLES]


def test_confirmed_route_keeps_the_saved_order(w):
    add_route(w)
    before = snapshot(w)
    found = read(w)

    assert said(found) == ("READY", None)
    assert (found["party_id"], found["route_plan_id"], found["route_version"], found["rep_id"]) == (PARTY, "RP-1", 2, "P1R-1")
    assert [(s["sequence"], s["participant_ids"]) for s in found["stops"]] == [(1, ["P2R-2"]), (2, ["P1R-1"]), (3, ["P3R-3"])]
    assert found["dropoff_ids"] == {"P2R-2": "STOP-1", "P1R-1": "STOP-2", "P3R-3": "STOP-3"}
    public = {k: v for k, v in found.items() if k != "basis"}
    assert "127." not in json.dumps(public) and "M-P" not in json.dumps(public) and "M-P" not in repr(found)
    assert snapshot(w) == before


def test_riders_who_share_a_dropoff_are_all_kept(w):
    add_route(w, stops=(["P1R-1", "P2R-2"], ["P3R-3"]))
    w.sql("update party_members set dropoff = (select dropoff from party_members where participant_id = 'P1R-1') where participant_id = 'P2R-2'")
    found = read(w)
    assert said(found) == ("READY", None)
    assert found["dropoff_ids"] == {"P1R-1": "STOP-1", "P2R-2": "STOP-1", "P3R-3": "STOP-2"}


@pytest.mark.parametrize("route, reason", [
    ({"status": "DRAFT"}, "NOT_CONFIRMED"),
    ({"confirmed": 1}, "NOT_CONFIRMED"),
    ({"confirmed": None}, "NOT_CONFIRMED"),
    ({"version": 3}, "ROUTE_VERSION_CHANGED"),
    ({"mode": "SOLO"}, "NOT_PARTY_ONLY"),
    ({"mode": "EXTERNAL_POOL"}, "NOT_PARTY_ONLY"),
    ({"stops": (["P2R-2"], ["P1R-1"])}, "STOPS_MISMATCH"),
    ({"stops": (["P2R-2"], ["P1R-1"], ["P3R-3"], ["P3R-3"])}, "STOPS_MISMATCH"),
    ({"stops": (["P2R-2"], ["P1R-1"], ["P9R-9"])}, "STOPS_MISMATCH"),
    ({"stops": (["P2R-2", "P1R-1"], ["P3R-3"])}, "STOPS_MISMATCH"),
    ({"stops": ()}, "STOPS_MISMATCH"),
    ({"stops": (["P2R-2"], ["P1R-1"], ["P3R-3"], [])}, "STOPS_MISMATCH"),
])
def test_route_that_cannot_be_trusted_is_held(w, route, reason):
    add_route(w, **route)
    found = read(w)
    assert said(found) == ("HELD", reason)
    assert "stops" not in found


@pytest.mark.parametrize("stops", [
    "{}", "[1]", '[{"sequence": 2, "participant_ids": ["P1R-1", "P2R-2", "P3R-3"]}]', '[{"sequence": true, "participant_ids": ["P1R-1"]}]',
    '[{"sequence": 1, "participant_ids": "P1R-1"}]',
    '[{"sequence": 2, "participant_ids": ["P2R-2"]}, {"sequence": 1, "participant_ids": ["P1R-1"]}, {"sequence": 3, "participant_ids": ["P3R-3"]}]',
])
def test_broken_stops_are_held(w, stops):
    add_route(w)
    w.sql("update route_plans set stops = %s::jsonb", stops)
    assert said(read(w)) == ("HELD", "STOPS_MISMATCH")


def test_split_of_one_dropoff_is_not_reordered(w):
    add_route(w)
    w.sql("update party_members set dropoff = (select dropoff from party_members where participant_id = 'P1R-1') where participant_id = 'P3R-3'")
    assert said(read(w)) == ("HELD", "STOPS_MISMATCH")


@pytest.mark.parametrize("change, reason", [
    ("update party_members set dropoff = null where participant_id = 'P2R-2'", "DATA_MISSING"),
    ("update party_members set invite_status = 'CANCELED' where participant_id = 'P1R-1'", "DATA_MISSING"),
    ("update members set status = 'SUSPENDED' where member_id = 'M-P2R-2'", "DATA_MISSING"),
    ("update parties set party_status = 'CANCELED'", "DATA_MISSING"),
    ("update route_plans set status = 'EXPIRED'", "ROUTE_VERSION_CHANGED"),
])
def test_missing_or_ineligible_data_is_held(w, change, reason):
    add_route(w)
    w.sql(change)
    assert said(read(w)) == ("HELD", reason)


@pytest.mark.parametrize("ask", [{"plan": "RP-9"}, {"version": 1}, {"party": "없음"}])
def test_other_reference_is_held(w, ask):
    add_route(w)
    assert read(w, **ask)["outcome"] == "HELD"


def test_unchanged_route_reads_the_same(w):
    add_route(w)
    assert same(w, read(w)) is True


@pytest.mark.parametrize("change", [
    "update parties set route_version = 3",
    "update party_members set confirmed_route_version = 1 where participant_id = 'P3R-3'",
    "update party_members set member_id = 'M-NEW' where participant_id = 'P3R-3'",
    "update party_members set dropoff = 'SRID=4326;POINT(127.2 37.4)' where participant_id = 'P3R-3'",
    "update parties set origin = 'SRID=4326;POINT(127.2 37.4)'",
])
def test_any_change_discards_what_was_read(w, change):
    add_route(w)
    found = read(w)
    w.add("members", member_id="M-NEW", phone="01099999999", name="박새롬", gender="FEMALE", birth_date="2001-03-15", phone_verified=True)
    w.sql(change)
    assert same(w, found) is False


# --- 접수된 호출에서 읽기


def test_call_reads_the_route_it_was_made_with(w):
    add_call(w)
    before = snapshot(w)
    found, direct = read_call(w), read(w)
    assert said(found) == ("READY", None)
    assert {k: v for k, v in found.items() if k != "basis"} == {**{k: v for k, v in direct.items() if k != "basis"}, "call_id": CALL}
    assert "M-P" not in repr(found) and "127." not in repr(found)
    assert same(w, found) is True and snapshot(w) == before


CALL_CHANGES = [
    ("update calls set route_plan_id = null where call_id = 'C-R'", "DATA_MISSING"),
    ("delete from call_conditions where call_id = 'C-R'", "DATA_MISSING"),
    ("update calls set mode = 'EXTERNAL_POOL' where call_id = 'C-R'", "NOT_PARTY_ONLY"),
    ("update calls set status = 'CANCELED' where call_id = 'C-R'", "NOT_REQUESTED"),
    ("update call_conditions set headcount = 2 where call_id = 'C-R'", "HEADCOUNT_MISMATCH"),
]
ROUTE_CHANGES = [
    ("update party_members set invite_status = 'CANCELED' where participant_id = 'P3R-3'", "HEADCOUNT_MISMATCH"),
    ("update route_plans set route_version = 1", "ROUTE_VERSION_CHANGED"),
    ("update route_plans set status = 'CANCELED'", "ROUTE_VERSION_CHANGED"),
    ("update party_members set confirmed_route_version = null where participant_id = 'P3R-3'", "NOT_CONFIRMED"),
    ("""update route_plans set stops = '[{"sequence": 1, "participant_ids": ["P1R-1", "P2R-2", "P9R-9"]}]'""", "STOPS_MISMATCH"),
]


@pytest.mark.parametrize("change, reason", CALL_CHANGES + ROUTE_CHANGES)
def test_call_that_no_longer_matches_is_held(w, change, reason):
    add_call(w)
    found = read_call(w)
    assert said(found) == ("READY", None)
    w.sql(change)
    held = read_call(w)
    assert said(held) == ("HELD", reason)
    assert "stops" not in held and "basis" not in held
    assert same(w, found) is False


@pytest.mark.parametrize("change", [change for change, _ in CALL_CHANGES])
def test_only_the_result_of_a_call_depends_on_the_call(w, change):
    """호출만 바뀌면 경로에서 바로 읽은 기존 결과는 그대로다."""
    add_call(w)
    direct = read(w)
    w.sql(change)
    assert same(w, direct) is True and said(read(w)) == ("READY", None)


@pytest.mark.parametrize("column", ["version", "dispatch_generation"])
def test_call_that_moved_on_discards_only_the_old_result(w, column):
    """둘 중 하나만 바뀌어도 옛 결과는 못 쓴다. 자격은 그대로라 새로 읽으면 READY다."""
    add_call(w)
    found, direct = read_call(w), read(w)
    w.sql(f"update calls set {column} = {column} + 1 where call_id = 'C-R'")
    assert same(w, found) is False and same(w, direct) is True
    again = read_call(w)
    assert said(again) == ("READY", None) and same(w, again) is True


def test_deadline_is_not_judged_here(w):
    """마감 정책만 범위 밖이다."""
    add_call(w)
    found = read_call(w)
    w.sql("update calls set wait_limit_at = clock_timestamp() where call_id = 'C-R'")
    assert same(w, found) is True and said(read_call(w)) == ("READY", None)


def test_unknown_call_is_held(w):
    assert read_call(w, "없음") == {"outcome": "HELD", "reason": "DATA_MISSING", "call_id": "없음", "party_id": None, "route_plan_id": None}


def test_call_and_route_are_read_at_one_moment(w, monkeypatch):
    """호출을 읽은 직후 다른 연결이 경로를 바꿔도 섞어 읽지 않고, 다시 대조할 때 걸린다."""
    add_call(w)
    real = party_inputs.repo.row

    async def row(conn, query, *values):
        found = await real(conn, query, *values)
        if " from calls " in query:
            w.sql("update parties set route_version = 3 where party_id = %s", PARTY)
        return found
    with monkeypatch.context() as patch:
        patch.setattr(party_inputs.repo, "row", row)
        found = read_call(w)
    assert (said(found), found["route_version"]) == (("READY", None), 2)
    assert w.one("select route_version from parties where party_id = %s", PARTY) == 3
    assert same(w, found) is False


@pytest.mark.parametrize("reader, ids", [
    (read, {"party_id": PARTY, "route_plan_id": "RP-1"}),
    (read_call, {"call_id": CALL, "party_id": PARTY, "route_plan_id": "RP-1"}),
])
def test_basis_that_cannot_be_written_is_held(w, monkeypatch, reader, ids):
    add_call(w)
    found = reader(w)
    assert said(found) == ("READY", None)
    with monkeypatch.context() as patch:
        patch.setattr(party_inputs, "canonical", lambda body: None)
        held = reader(w)
        assert held == {"outcome": "HELD", "reason": "DATA_MISSING", **ids}
        assert same(w, held) is False and same(w, found) is False
    assert same(w, held) is False and same(w, found) is True
