"""즉시 단독 호출의 입력 수집. 호출·구역·칸은 실제 DB에서 읽고 도보·도로·비용 버전은 공급 대역이다."""
import asyncio
import json
import math
import os
from datetime import timedelta

import psycopg
import pytest
from psycopg.pq import TransactionStatus
from test_call_create import customer, payments, post, solo  # noqa: F401
from test_dispatch_store import dsn, run, w  # noqa: F401

from dispatch import solo_inputs

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")

POINT = "SRID=4326;POINT(127.0731 37.5154)"
FAR = "SRID=4326;POINT(127.0754 37.5154)"  # POINT에서 동쪽으로 약 200m
CALL = "C-S1"
NOTHING_WRITTEN = ("dispatch_jobs", "dispatch_quotes", "dispatch_context", "reservations", "proposals", "driver_requests", "outbox", "call_events")


def add_solo(w, call=CALL, headcount=1, taxi="MEDIUM", zone=None, ready="13:04:00", limit="13:19:00"):
    """P07이 SOLO를 저장하는 모양. 일행 조건 칸은 비어 있다."""
    party = f"PA-{call}"
    w.add("parties", party_id=party, party_status="ACTIVE", mode="SOLO")
    w.person("P1" + call, party, 0)
    w.add("calls", call_id=call, party_id=party, policy_id="FARE-12", origin=POINT, origin_name="잠실종합운동장", mode="SOLO",
          requested_at=w.at("13:04:00"), wait_limit_at=w.at(limit), payment_type="ON_SITE", request_key=call)
    w.add("call_conditions", call_id=call, zone_id=zone, ready_at=w.at(ready), headcount=headcount, taxi_type=taxi, wait_limit=15)


class Sources:
    """도보·도로·현재 비용 버전 공급 대역. during은 도로 응답을 기다리는 동안 할 일이다."""

    def __init__(self, w, walk=0, version="MAP-2", until="13:10:00", during=None):
        self.w, self.walk, self.version, self.until, self.during = w, walk, version, until, during
        self.asked_walk, self.asked_legs, self.conn = [], [], None
        self.change = lambda answers: answers
        self.walk_change = lambda rows: rows

    def _idle(self):
        if self.conn:
            assert self.conn.info.transaction_status == TransactionStatus.IDLE

    async def walks(self, origin, places):
        self._idle()
        self.asked_walk.append([p["pickup_point_id"] for p in places])
        seconds = self.walk if isinstance(self.walk, dict) else {p["pickup_point_id"]: self.walk for p in places}
        return self.walk_change([{"pickup_point_id": p["pickup_point_id"], "status": "OK", "walk_seconds": seconds[p["pickup_point_id"]],
                                  "source": "ROUTE"} for p in places])

    async def legs(self, queries, depart_at):
        self._idle()
        self.asked_legs.append(queries)
        if self.during:
            self.during()
        return self.change([{"from": q["from"], "to": q["to"], "status": "OK", "duration_seconds": 900, "distance_m": 5200,
                             "route_cost_version": "MAP-2", "valid_until": self.w.at(self.until)} for q in queries])

    async def cost_version(self):
        return self.version


def area(w, *zones, until="13:30:00"):
    return {"zone_ids": list(zones or ("A", "B")), "until": w.at(until)}


def collect(w, sources=None, call=CALL, **kw):
    sources = sources or Sources(w)

    async def step(conn):
        sources.conn = conn
        given = {"area": area(w), "walks": sources.walks, "legs": sources.legs, "cost_version": sources.cost_version} | kw
        return await solo_inputs.collect(conn, call, **given)
    return run(w, step)


def said(found):
    return found["outcome"], found["reason"]


def points(found):
    return [p["pickup_point_id"] for p in found["pickups"]]


def free(found, point="POINT-01"):
    bay, = next(p for p in found["pickups"] if p["pickup_point_id"] == point)["bays"]
    return [(s["from"][11:19], s["until"][11:19]) for s in bay["free"]]


def boarding(found, point="POINT-01"):
    bay, = next(p for p in found["pickups"] if p["pickup_point_id"] == point)["bays"]
    return [(s["from"][11:19], s["until"][11:19]) for s in bay["boarding_windows"]]


def proposal(w, status="CLOSED", call=None):
    found = w.add("proposals", pickup_at=w.at("13:10:00"), expires_at=w.at("13:20:00"), status=status, route_plan="{}", entrance="동문")
    if call:
        w.add("offer_parties", proposal_id=found, call_id=call, solo_est=0, pooled_est=0, detour=0, wait=0)
    return found


def reserve(w, start, end, status="RESERVED", expires="13:20:00", bay="B-3"):
    w.add("reservations", bay_id=bay, proposal_id=proposal(w), start_at=w.at(start), end_at=w.at(end), seat_count=1, status=status,
          expires_at=w.at(expires))


def control(w, start, end, status="ACTIVE", zone="B"):
    if not w.count("operators"):
        w.add("operators", operator_id="OP-1", auth_subject="op", password_hash="x", display_name="이하늘", role="DRIVER_REVIEWER")
    w.add("zone_controls", zone_id=zone, operator_id="OP-1", starts_at=w.at(start), ends_at=end and w.at(end), reason="공연", status=status)


def test_zone_free_only_after_the_deadline_is_not_asked(w):
    add_solo(w, limit="13:10:00")
    w.sql("update dispatch_pickup_policy set stop_seconds = 120 where zone_id = 'A'")
    for bay, in w.sql("select bay_id from bays where zone_id = 'B'"):
        reserve(w, "13:04:00", "13:10:10", bay=bay)
    sources = Sources(w)
    found = collect(w, sources, area=area(w, until="13:12:00"))
    assert found["outcome"] == "READY" and {p["zone_id"] for p in found["pickups"]} == {"A"}
    assert [len(asked) for asked in sources.asked_walk] == [1]


def test_ready_input_keeps_the_basis_and_every_bay(w):
    add_solo(w, headcount=4)
    before = [w.count(t) for t in NOTHING_WRITTEN]
    found = collect(w)
    rep = w.one("select participant_id from party_members where party_id = %s", f"PA-{CALL}")
    assert said(found) == ("READY", None)
    assert (found["call_id"], found["expected"], found["party_id"], found["rep_id"]) == (CALL, [1, 1, 0], f"PA-{CALL}", rep)
    assert (found["headcount"], found["taxi_type"], found["preferred_zone_id"]) == (4, "MEDIUM", None)
    assert (found["now"], found["ready_at"], found["wait_limit_at"]) == (w.z("13:04:02"), w.z("13:04:00"), w.z("13:19:00"))
    assert (found["dropoff_ids"], found["route_cost_version"], found["valid_until"]) == ({rep: "STOP-1"}, "MAP-2", w.z("13:10:00"))
    assert [(p["zone_id"], p["pickup_point_id"], p["revision"], p["stop_seconds"], p["cutoff_lead_seconds"], p["walk_seconds"], p["walk_source"],
             [b["bay_id"] for b in p["bays"]]) for p in found["pickups"]] == [
        ("A", "POINT-02", 1, 60, 0, 0, "ROUTE", ["A-2"]), ("B", "POINT-01", 1, 60, 0, 0, "ROUTE", ["B-3"])]
    assert free(found) == [("13:04:02", "13:30:00")] and boarding(found) == [("13:05:32", "13:29:01")]
    assert sorted((x["from"], x["to"]) for x in found["route_costs"]) == [("POINT-01", "STOP-1"), ("POINT-02", "STOP-1")]
    assert found["route_legs"][0] == {"from": "POINT-01", "to": "STOP-1", "status": "OK", "duration_seconds": 900, "distance_m": 5200,
                                      "route_cost_version": "MAP-2", "valid_until": w.z("13:10:00")}
    json.dumps(found)
    assert "127.0" not in json.dumps(found) and "M-P1" not in json.dumps(found)
    assert [w.count(t) for t in NOTHING_WRITTEN] == before
    assert w.sql("select status, version, dispatch_generation, dispatch_job_id from calls where call_id = %s", CALL) == [("REQUESTED", 1, 0, None)]


@pytest.mark.parametrize("change, outcome, reason", [
    ("update calls set scheduled_at = requested_at where call_id = 'C-S1'", "EXCLUDED", "RESERVATION"),
    ("update calls set mode = 'EXTERNAL_POOL' where call_id = 'C-S1'", "EXCLUDED", "NOT_SOLO"),
    ("update calls set status = 'CANCELED' where call_id = 'C-S1'", "EXCLUDED", "NOT_REQUESTED"),
    ("insert into dispatch_jobs (job_id, request_body, basis) values ('J9', '{}', '{}');"
     " update calls set dispatch_job_id = 'J9' where call_id = 'C-S1'", "EXCLUDED", "ALREADY_OWNED"),
    ("update call_conditions set ready_at = ready_at + interval '3 seconds' where call_id = 'C-S1'", "EXCLUDED", "NOT_READY"),
    ("update calls set wait_limit_at = '2026-12-24T13:04:02Z' where call_id = 'C-S1'", "EXCLUDED", "WAIT_EXPIRED"),
    ("update call_conditions set taxi_type = 'DELUXE' where call_id = 'C-S1'", "EXCLUDED", "UNSUPPORTED_CALL"),
    ("delete from call_conditions where call_id = 'C-S1'", "HELD", "DATA_MISSING"),
    ("update parties set party_status = 'ENDED' where party_id = 'PA-C-S1'", "HELD", "DATA_MISSING"),
    ("update party_members set dropoff = null where party_id = 'PA-C-S1'", "HELD", "DATA_MISSING"),
    ("update party_members set invite_status = 'DECLINED' where party_id = 'PA-C-S1'", "HELD", "DATA_MISSING"),
    ("update calls set wait_limit_at = null where call_id = 'C-S1'", "HELD", "DATA_MISSING"),
])
def test_calls_outside_the_scope_ask_nothing(w, change, outcome, reason):
    add_solo(w)
    w.conn.execute(change)
    sources = Sources(w)
    assert collect(w, sources) == {"outcome": outcome, "reason": reason, "call_id": CALL}
    assert (sources.asked_walk, sources.asked_legs) == ([], [])


def test_unknown_call_and_a_call_already_in_a_proposal(w):
    assert said(collect(w)) == ("EXCLUDED", "NOT_FOUND")
    add_solo(w)
    proposal(w, "HELD", CALL)
    assert said(collect(w)) == ("EXCLUDED", "ALREADY_OWNED")


def test_ready_at_exactly_now_is_ready(w):
    add_solo(w, ready="13:04:02")
    assert said(collect(w)) == ("READY", None)


@pytest.mark.parametrize("given", [None, {"zone_ids": [], "until": "13:30:00"}, {"zone_ids": ["A", "Z"], "until": "13:30:00"},
                                   {"zone_ids": ["A"], "until": "13:04:02"}, {"zone_ids": ["A"], "until": None}])
def test_unconfirmed_area_is_held(w, given):
    add_solo(w)
    if given and given["until"]:
        given = given | {"until": w.at(given["until"])}
    assert said(collect(w, area=given)) == ("HELD", "AREA_UNKNOWN")


def test_missing_policy_of_an_open_zone_is_held_but_not_of_a_closed_one(w):
    add_solo(w)
    w.add("zones", zone_id="C", event_venue_id="VENUE-1", name="C구역", location=POINT, status="OPEN")
    assert said(collect(w, area=area(w, "A", "C"))) == ("HELD", "POLICY_MISSING")
    w.sql("update zones set status = 'CLOSED' where zone_id = 'C'")
    assert points(collect(w, area=area(w, "A", "C"))) == ["POINT-02"]


@pytest.mark.parametrize("walk, expected", [(300, ["POINT-01"]), (301, [])])
def test_automatic_search_takes_at_most_five_minutes(w, walk, expected):
    add_solo(w)
    found = collect(w, Sources(w, walk=walk), area=area(w, "B"), demo=True)
    assert points(found) == expected
    assert said(found) == (("READY", None) if expected else ("EMPTY", "UNREACHABLE"))


def test_outside_the_demo_a_long_walk_is_not_cut_off(w):
    add_solo(w)
    found = collect(w, Sources(w, walk=301), area=area(w, "B"))
    assert (said(found), points(found)) == (("READY", None), ["POINT-01"])


@pytest.mark.parametrize("demo", [1, "false", "true"])
def test_only_an_explicit_true_is_the_demo(w, demo):
    add_solo(w)
    assert said(collect(w, walks=None, demo=demo)) == ("HELD", "WALK_MISSING")


def test_a_point_id_that_looks_like_a_dropoff_id_keeps_its_own_place(w):
    add_solo(w)
    w.sql("update zones set location = %s where zone_id = 'A'", FAR)
    w.sql("update dispatch_pickup_policy set pickup_point_id = 'STOP-1' where zone_id = 'A'")
    sources = Sources(w)
    found = collect(w, sources)
    stop, = found["dropoff_ids"].values()
    assert stop not in points(found) and said(found) == ("READY", None)
    asked = {q["from"]: q for q in sources.asked_legs[0]}
    assert (asked["STOP-1"]["origin"]["lng"], asked["STOP-1"]["destination"]["lng"], asked["STOP-1"]["to"]) == (127.0754, 127.1144, stop)


@pytest.mark.parametrize("seconds", [(0, False), (1, 1.0), (10**30,), (10**12,)])
def test_malformed_walking_seconds(w, seconds):
    add_solo(w)
    sources = Sources(w)
    sources.walk_change = lambda rows: [r | {"walk_seconds": x} for r in rows for x in seconds]
    assert said(collect(w, sources)) == ("HELD", "WALK_INVALID")


@pytest.mark.parametrize("change", [
    lambda a: [{}] + a,
    lambda a: a + ["x"],
    lambda a: a + [{"from": "POINT-01"}],
    lambda a: (x for x in a),
])
def test_cost_answers_with_a_broken_shape(w, change):
    add_solo(w)
    sources = Sources(w)
    sources.change = change
    assert said(collect(w, sources)) == ("HELD", "COST_INVALID")


def test_an_expiry_inside_the_current_second_is_already_stale(w):
    add_solo(w)
    assert said(collect(w, Sources(w, until="13:04:02.500"))) == ("HELD", "COST_STALE")


def test_chosen_zone_is_used_alone_without_the_search_limit(w):
    add_solo(w, zone="B", limit="13:30:00")
    sources = Sources(w, walk=900)
    found = collect(w, sources)
    assert (points(found), found["preferred_zone_id"], sources.asked_walk) == (["POINT-01"], "B", [["POINT-01"]])
    assert boarding(found) == [("13:20:32", "13:29:01")]


def test_blocked_chosen_zone_is_not_replaced_without_consent(w):
    add_solo(w, zone="B")
    w.sql("update zones set status = 'CLOSED' where zone_id = 'B'")
    sources = Sources(w)
    found = collect(w, sources)
    assert (said(found), found["pickups"], sources.asked_walk, sources.asked_legs) == (("EMPTY", "NO_OPEN_SPACE"), [], [], [])


def test_walking_that_cannot_reach_in_time(w):
    add_solo(w)
    found = collect(w, Sources(w, walk=300), area=area(w, "B", until="13:10:00"))
    assert said(found) == ("EMPTY", "UNREACHABLE")


@pytest.mark.parametrize("change, expected", [
    (lambda rows: [], ("HELD", "WALK_MISSING")),
    (lambda rows: rows[:1], ("HELD", "WALK_MISSING")),
    (lambda rows: [r | {"walk_seconds": -1} for r in rows], ("HELD", "WALK_INVALID")),
    (lambda rows: [r | {"walk_seconds": True} for r in rows], ("HELD", "WALK_INVALID")),
    (lambda rows: rows + [rows[0] | {"walk_seconds": 7}], ("HELD", "WALK_INVALID")),
    (lambda rows: [r | {"status": "TIMEOUT"} for r in rows], ("HELD", "WALK_INVALID")),
    (lambda rows: [r | {"source": "ESTIMATE"} for r in rows], ("HELD", "WALK_ESTIMATE_NOT_ALLOWED")),
    (lambda rows: [r | {"status": "NO_ROUTE", "walk_seconds": None} for r in rows], ("EMPTY", "UNREACHABLE")),
])
def test_walking_answers(w, change, expected):
    add_solo(w)
    sources = Sources(w)
    sources.walk_change = change
    assert said(collect(w, sources)) == expected


def test_without_a_walking_source(w):
    add_solo(w)
    assert said(collect(w, walks=None)) == ("HELD", "WALK_MISSING")

    async def broken(*args):
        raise TimeoutError
    assert said(collect(w, walks=broken)) == ("HELD", "WALK_FAILED")


def test_demo_estimates_only_what_the_route_source_left_out(w):
    add_solo(w)
    w.sql("update zones set location = %s where zone_id = 'A'", FAR)
    meters = w.one("select st_distance(%s::geography, %s::geography)", POINT, FAR)
    found = collect(w, walks=None, demo=True)
    assert {p["pickup_point_id"]: (p["walk_seconds"], p["walk_source"]) for p in found["pickups"]} == {
        "POINT-01": (0, "ESTIMATE"), "POINT-02": (math.ceil(meters / 1.2), "ESTIMATE")}
    sources = Sources(w)
    sources.walk_change = lambda rows: [r | {"status": "NO_ROUTE", "walk_seconds": None} for r in rows if r["pickup_point_id"] == "POINT-01"]
    assert points(collect(w, sources, demo=True)) == ["POINT-02"]


def test_bay_spans_subtract_controls_and_reservations(w):
    add_solo(w)
    control(w, "13:10:00", "13:12:00")
    control(w, "13:20:00", None)
    control(w, "13:05:00", None, "ENDED")
    reserve(w, "13:11:00", "13:14:00")
    reserve(w, "13:16:00", "13:17:00", "HELD")
    reserve(w, "13:04:00", "13:19:00", "RELEASED")
    found = collect(w, area=area(w, "B"))
    assert free(found) == [("13:04:02", "13:10:00"), ("13:14:00", "13:16:00"), ("13:17:00", "13:20:00")]
    assert boarding(found) == [("13:05:32", "13:09:01"), ("13:14:00", "13:15:01"), ("13:17:00", "13:19:01")]
    blocked = next(p for p in found["pickups"])["blocked"]
    assert blocked == [{"from": w.z("13:10:00"), "until": w.z("13:12:00")}, {"from": w.z("13:20:00"), "until": None}]


def test_each_stop_time_and_lead_is_applied_to_its_own_point(w):
    add_solo(w)
    w.sql("update dispatch_pickup_policy set stop_seconds = 120, cutoff_lead_seconds = 100 where zone_id = 'A'")
    w.sql("insert into bays (bay_id, zone_id, bay_no, status) values ('B-4', 'B', '4', 'OPEN')")
    found = collect(w)
    a, b = found["pickups"]
    assert boarding(found, "POINT-02") == [("13:05:43", "13:28:01")]
    assert [x["bay_id"] for x in b["bays"]] == ["B-3", "B-4"] and (a["stop_seconds"], b["stop_seconds"]) == (120, 60)


@pytest.mark.parametrize("end, stop, walk, expected", [
    ("13:06:31", 59, 0, [("13:05:32", "13:05:33")]),
    ("13:05:02", 60, 0, "NO_OPEN_SPACE"),
    ("13:08:00", 60, 88, [("13:07:00", "13:07:01")]),
    ("13:08:00", 60, 89, "UNREACHABLE"),
])
def test_boundaries_of_a_span(w, end, stop, walk, expected):
    add_solo(w)
    reserve(w, end, "13:30:00")
    w.sql("update dispatch_pickup_policy set stop_seconds = %s where zone_id = 'B'", stop)
    found = collect(w, Sources(w, walk=walk), area=area(w, "B"))
    if isinstance(expected, str):
        assert said(found) == ("EMPTY", expected)
    else:
        assert boarding(found) == expected


@pytest.mark.parametrize("block", [
    lambda w: control(w, "13:00:00", "13:05:00"),
    lambda w: w.sql("update bays set status = 'CLOSED' where bay_id = 'B-3'"),
    lambda w: reserve(w, "13:00:00", "13:01:00", "OCCUPIED"),
    lambda w: reserve(w, "13:04:00", "13:30:00"),
])
def test_fully_blocked_is_a_complete_empty_result(w, block):
    add_solo(w)
    block(w)
    sources = Sources(w)
    found = collect(w, sources, area=area(w, "B"))
    assert (said(found), found["pickups"], sources.asked_legs) == (("EMPTY", "NO_OPEN_SPACE"), [], [])


def test_expired_hold_waits_for_cleanup_and_is_not_released(w):
    add_solo(w)
    reserve(w, "13:04:00", "13:30:00", "HELD", expires="13:04:02")
    assert said(collect(w, area=area(w, "B"))) == ("HELD", "CLEANUP_PENDING")
    found = collect(w)
    assert points(found) == ["POINT-02"]
    assert w.one("select status from reservations") == "HELD"


def test_expired_hold_overlap_is_reported_apart(w):
    add_solo(w)
    reserve(w, "13:10:00", "13:12:00", "HELD", expires="13:04:00")
    found = collect(w, area=area(w, "B"))
    bay, = found["pickups"][0]["bays"]
    assert free(found) == [("13:04:02", "13:10:00"), ("13:12:00", "13:30:00")]
    assert bay["cleanup_pending"] == [{"from": w.z("13:10:00"), "until": w.z("13:12:00")}]


def leg(**changes):
    return lambda answers: [a | changes for a in answers]


def test_one_direction_without_a_route_only_drops_that_point(w):
    add_solo(w)
    sources = Sources(w)
    sources.change = lambda answers: [a | ({"status": "NO_ROUTE"} if a["from"] == "POINT-01" else {}) for a in answers]
    found = collect(w, sources)
    assert points(found) == ["POINT-02"] and [x["from"] for x in found["route_costs"]] == ["POINT-02"]
    assert [x["status"] for x in found["route_legs"]] == ["NO_ROUTE", "OK"]
    sources.change = leg(status="NO_ROUTE")
    found = collect(w, sources)
    assert (said(found), found["pickups"], found["route_cost_version"]) == (("EMPTY", "NO_ROUTE"), [], "MAP-2")


@pytest.mark.parametrize("change, reason", [
    (lambda a: [], "COST_MISSING"),
    (lambda a: a[:1], "COST_MISSING"),
    (lambda a: [x | {"from": x["to"], "to": x["from"]} for x in a], "COST_MISSING"),
    (leg(status="TIMEOUT"), "COST_MISSING"),
    (leg(status="ERROR"), "COST_MISSING"),
    (lambda a: a + [a[0] | {"duration_seconds": 1}], "COST_CONFLICT"),
    (lambda a: [a[0], a[1] | {"route_cost_version": "MAP-3"}], "COST_MIXED_VERSION"),
    (leg(route_cost_version=""), "COST_STALE"),
    (leg(valid_until=None), "COST_STALE"),
    (leg(duration_seconds=True), "COST_INVALID"),
    (leg(distance_m=-1), "COST_INVALID"),
    (lambda a: None, "COST_INVALID"),
])
def test_unusable_costs_are_held(w, change, reason):
    add_solo(w)
    sources = Sources(w)
    sources.change = change
    assert collect(w, sources) == {"outcome": "HELD", "reason": reason, "call_id": CALL}


@pytest.mark.parametrize("given, reason", [
    ({"version": None}, "COST_VERSION_UNKNOWN"),
    ({"version": " "}, "COST_VERSION_UNKNOWN"),
    ({"version": "MAP-3"}, "COST_VERSION_MISMATCH"),
    ({"until": "13:04:02"}, "COST_STALE"),
])
def test_current_version_and_expiry(w, given, reason):
    add_solo(w)
    assert said(collect(w, Sources(w, **given))) == ("HELD", reason)


def test_cost_source_missing_or_failing(w):
    add_solo(w)
    assert said(collect(w, legs=None)) == ("HELD", "COST_MISSING")
    assert said(collect(w, cost_version=None)) == ("HELD", "COST_VERSION_UNKNOWN")

    async def broken(*args):
        raise ConnectionError
    assert said(collect(w, legs=broken)) == ("HELD", "COST_FAILED")
    assert said(collect(w, cost_version=broken)) == ("HELD", "COST_FAILED")


def other(w, query):
    """지도 응답을 기다리는 동안 다른 연결이 쓴다. 잠겨 있으면 기다리지 않고 실패한다."""
    def change():
        with psycopg.connect(w.dsn) as conn:
            conn.execute("set lock_timeout = '1s'")
            assert conn.execute("select pg_try_advisory_xact_lock(2, 1)").fetchone()[0]
            conn.execute(query)
    return change


@pytest.mark.parametrize("query, expected", [
    ("update calls set status = 'CANCELED' where call_id = 'C-S1'", ("EXCLUDED", "NOT_REQUESTED")),
    ("update calls set dispatch_generation = 1 where call_id = 'C-S1'", ("CHANGED", "BASIS_CHANGED")),
    ("update calls set version = 2 where call_id = 'C-S1'", ("CHANGED", "BASIS_CHANGED")),
    ("update parties set route_version = 2 where party_id = 'PA-C-S1'", ("CHANGED", "BASIS_CHANGED")),
    ("update party_members set dropoff = 'SRID=4326;POINT(127.2 37.4)' where party_id = 'PA-C-S1'", ("CHANGED", "BASIS_CHANGED")),
    ("update dispatch_pickup_policy set revision = 2 where zone_id = 'B'", ("CHANGED", "BASIS_CHANGED")),
    ("update bays set status = 'CLOSED' where bay_id = 'B-3'", ("CHANGED", "BASIS_CHANGED")),
])
def test_a_change_while_waiting_for_the_map_is_not_mixed_in(w, query, expected):
    add_solo(w)
    assert said(collect(w, Sources(w, during=other(w, query)))) == expected


def test_a_bay_taken_while_waiting(w):
    add_solo(w)
    assert said(collect(w, Sources(w, during=lambda: reserve(w, "13:05:00", "13:06:00")))) == ("CHANGED", "BASIS_CHANGED")


@pytest.mark.parametrize("clock, expected", [("13:19:00", ("EXCLUDED", "WAIT_EXPIRED")), ("13:10:00", ("HELD", "COST_STALE"))])
def test_time_passing_while_waiting(w, clock, expected):
    add_solo(w)
    assert said(collect(w, Sources(w, during=lambda: w.set(clock)))) == expected


def test_windows_follow_the_time_of_return(w):
    add_solo(w)
    found = collect(w, Sources(w, during=lambda: w.set("13:05:00")))
    assert (found["now"], boarding(found)) == (w.z("13:05:00"), [("13:06:30", "13:29:01")])


@pytest.mark.parametrize("headcount", [1, 4])
def test_a_card_deluxe_call_keeps_its_vehicle_and_riders(w, headcount):
    add_solo(w, headcount=headcount, taxi="DELUXE")
    w.conn.execute("update calls set payment_type = 'CARD' where call_id = 'C-S1'")
    found = collect(w)
    assert said(found) == ("READY", None)
    assert (found["taxi_type"], found["headcount"]) == ("DELUXE", headcount)


VIA_AT = "update calls set via = 'SRID=4326;POINT(127.09 37.51)', via_name = '잠실역' where call_id = 'C-S1'"


def test_a_medium_call_asks_to_the_waypoint_and_from_it(w):
    add_solo(w, headcount=3)
    w.conn.execute(VIA_AT)
    sources = Sources(w)
    found = collect(w, sources)
    (asked,) = sources.asked_legs
    assert [(q["from"], q["to"]) for q in asked] == [
        ("POINT-01", "VIA@POINT-01"), ("VIA@POINT-01", "STOP-1"), ("POINT-02", "VIA@POINT-02"), ("VIA@POINT-02", "STOP-1")]
    assert asked[0]["destination"] == asked[1]["origin"] == asked[3]["origin"] == {"lat": 37.51, "lng": 127.09}
    assert [q.get("after") for q in asked] == [None, {"point_id": "POINT-01", **asked[0]["origin"]}, None, {"point_id": "POINT-02", **asked[2]["origin"]}]
    assert (said(found), points(found), found["via_ids"], found["headcount"]) == (
        ("READY", None), ["POINT-02", "POINT-01"], {"POINT-01": "VIA@POINT-01", "POINT-02": "VIA@POINT-02"}, 3)
    assert list(found["dropoff_ids"].values()) == ["STOP-1"] and "127.0" not in json.dumps(found)


@pytest.mark.parametrize("blocked, reached", [
    (["POINT-01"], ["POINT-02"]), (["VIA@POINT-02"], ["POINT-01"]), (["VIA@POINT-01", "VIA@POINT-02"], [])], ids=["경유지까지", "한 곳에서 온 경유지부터", "경유지부터"])
def test_a_missing_leg_is_not_replaced_by_the_direct_way(w, blocked, reached):
    add_solo(w)
    w.conn.execute(VIA_AT)
    sources = Sources(w)
    sources.change = lambda answers: [a | ({"status": "NO_ROUTE"} if a["from"] in blocked else {}) for a in answers]
    found = collect(w, sources)
    assert said(found) == (("READY", None) if reached else ("EMPTY", "NO_ROUTE")) and points(found) == reached


def test_a_waypoint_changed_while_collecting_is_not_used(w):
    add_solo(w)
    w.conn.execute(VIA_AT)
    assert said(collect(w, Sources(w, during=lambda: w.conn.execute("update calls set via = null")))) == ("CHANGED", "BASIS_CHANGED")


def test_a_deluxe_call_with_a_waypoint_asks_nothing(w):
    add_solo(w, taxi="DELUXE")
    w.conn.execute("update calls set payment_type = 'CARD', via = origin, via_name = '잠실역' where call_id = 'C-S1'")
    sources = Sources(w)
    assert said(collect(w, sources)) == ("HELD", "VIA_UNSUPPORTED")
    assert (sources.asked_walk, sources.asked_legs) == ([], [])


def test_call_saved_by_the_real_endpoint(api, payments):  # noqa: F811
    api.sql("insert into event_venues (event_venue_id, name) values ('VENUE-S', '잠실')")
    api.sql("insert into zones (zone_id, event_venue_id, name, location, status) values ('Z-S', 'VENUE-S', 'S구역', %s, 'OPEN')", POINT)
    api.sql("insert into bays (bay_id, zone_id, bay_no, status) values ('BAY-S', 'Z-S', '1', 'OPEN')")
    api.sql("insert into dispatch_pickup_policy (zone_id, pickup_point_id, stop_seconds, cutoff_lead_seconds, revision) values ('Z-S', 'P-S', 60, 0, 1)")
    who = customer(api)
    call_id = post(api, who, solo(api, who, headcount=4))["call_id"]
    until = api.sql("select clock_timestamp()")[0][0] + timedelta(minutes=30)

    async def legs(queries, depart_at):
        return [{"from": q["from"], "to": q["to"], "status": "OK", "duration_seconds": 1, "distance_m": 1, "route_cost_version": "T",
                 "valid_until": until} for q in queries]

    async def version():
        return "T"

    async def main():
        from core.db import db
        async with await psycopg.AsyncConnection.connect(db.conninfo) as conn:
            return await solo_inputs.collect(conn, call_id, area={"zone_ids": ["Z-S"], "until": until}, walks=None, legs=legs,
                                             cost_version=version, demo=True)
    found = asyncio.run(main())
    assert said(found) == ("READY", None)
    assert (found["headcount"], found["expected"], points(found)) == (4, [1, 1, 0], ["P-S"])


def test_no_route_elsewhere_does_not_settle_a_point_waiting_for_cleanup(w):
    add_solo(w)
    reserve(w, "13:04:00", "13:30:00", "HELD", expires="13:04:02")
    sources = Sources(w)
    sources.change = leg(status="NO_ROUTE")
    assert said(collect(w, sources)) == ("HELD", "CLEANUP_PENDING")
    assert [q["from"] for q in sources.asked_legs[0]] == ["POINT-02"]


def test_no_route_at_every_asked_point_stays_empty_despite_a_partial_hold(w):
    add_solo(w)
    reserve(w, "13:10:00", "13:12:00", "HELD", expires="13:04:00")
    sources = Sources(w)
    sources.change = leg(status="NO_ROUTE")
    assert said(collect(w, sources)) == ("EMPTY", "NO_ROUTE")


def no_walking(sources):
    sources.walk_change = lambda rows: [r | {"status": "NO_ROUTE", "walk_seconds": None} for r in rows]
    return sources


@pytest.mark.parametrize("sources, demo", [
    (lambda w: no_walking(Sources(w)), False),
    (lambda w: Sources(w, walk=301), True),
])
def test_an_unwalkable_point_stays_empty_before_and_after_cleanup(w, sources, demo):
    add_solo(w)
    reserve(w, "13:10:00", "13:12:00", "HELD", expires="13:04:00")
    before = collect(w, sources(w), area=area(w, "B"), demo=demo)
    w.sql("update reservations set status = 'RELEASED'")
    after = collect(w, sources(w), area=area(w, "B"), demo=demo)
    assert said(before) == said(after) == ("EMPTY", "UNREACHABLE")


def test_walking_and_road_dead_ends_settle_together(w):
    add_solo(w)
    reserve(w, "13:10:00", "13:12:00", "HELD", expires="13:04:00")
    reserve(w, "13:10:00", "13:12:00", "HELD", expires="13:04:00", bay="A-2")
    sources = Sources(w)
    sources.walk_change = lambda rows: [r | ({"status": "NO_ROUTE"} if r["pickup_point_id"] == "POINT-02" else {}) for r in rows]
    sources.change = leg(status="NO_ROUTE")
    assert said(collect(w, sources)) == ("EMPTY", "NO_ROUTE")


def test_a_point_never_asked_still_waits_for_cleanup(w):
    add_solo(w)
    reserve(w, "13:04:00", "13:30:00", "HELD", expires="13:04:02")
    assert said(collect(w, no_walking(Sources(w)))) == ("HELD", "CLEANUP_PENDING")


@pytest.mark.parametrize("given", [
    "A", ["A"], {"zone_ids": "A"}, {"zone_ids": ("A",)}, {"zone_ids": {"A"}}, {"zone_ids": ["A", 1]}, {"zone_ids": ["A", None]},
    {"zone_ids": ["A", ""]}, {"zone_ids": ["A", "  "]}, {"zone_ids": ["A", "\udcff"]}, {"zone_ids": ["A", "B\x00"]}, {"zone_ids": [["A"]]},
    {"zone_ids": 1}, {},
])
@pytest.mark.parametrize("zone", [None, "B"])
def test_a_malformed_area_is_held_before_it_reaches_the_database(w, given, zone):
    add_solo(w, zone=zone)
    if isinstance(given, dict):
        given = given | {"until": w.at("13:30:00")}
    sources = Sources(w)
    assert said(collect(w, sources, area=given)) == ("HELD", "AREA_UNKNOWN")
    assert sources.asked_walk == []


@pytest.mark.parametrize("given", [["A"], [], None])
def test_a_chosen_zone_must_be_inside_the_approved_zones(w, given):
    add_solo(w, zone="B")
    assert said(collect(w, area={"zone_ids": given, "until": w.at("13:30:00")})) == ("HELD", "AREA_UNKNOWN")
