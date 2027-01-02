"""즉시 단독 후보와 승차 칸 선택 (#274). 입력은 #272 READY 예시의 모양이다.

마지막의 hold_single 연계 한 건만 실제 Postgres가 있어야 돈다 (DATABASE_URL). 나머지는 DB 없이 돈다.
"""
import asyncio
import copy
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import pytest
from test_dispatch_store import dsn, run, w  # noqa: F401

from dispatch import quoting, service, solo_candidate
from dispatch import repository as repo
from dispatch.basis import JobBasis
from dispatch.solo_candidate import InvalidInput, builder, choose


def t(clock):
    return f"2026-12-24T{clock}Z"


NOW = datetime.fromisoformat("2026-12-24T13:04:02+00:00")


def span(start, end):
    return {"from": t(start), "until": end and t(end)}


def bay(bay_id="B-3", free=("13:04:02", "13:30:00"), boarding=("13:04:03", "13:29:01"), pending=()):
    return {"bay_id": bay_id, "free": [span(*free)], "boarding_windows": [span(*boarding)], "cleanup_pending": [span(*p) for p in pending]}


def pickup(point="POINT-01", zone="B", walk=0, bays=None, **changes):
    return {"zone_id": zone, "pickup_point_id": point, "revision": 1, "stop_seconds": 60, "cutoff_lead_seconds": 0, "walk_seconds": walk,
            "walk_source": "ROUTE", "blocked": [], "bays": bays or [bay()], **changes}


def leg(point="POINT-01", duration=900, distance=5200, status="OK", version="MAP-2", until="13:10:00"):
    return {"from": point, "to": "STOP-1", "status": status, "duration_seconds": duration if status == "OK" else None,
            "distance_m": distance if status == "OK" else None, "route_cost_version": version, "valid_until": t(until)}


def ready(*pickups, legs=None, headcount=1, **changes):
    pickups = list(pickups) or [pickup()]
    legs = legs or [leg(p["pickup_point_id"]) for p in pickups]
    return {"outcome": "READY", "reason": None, "call_id": "C-S1", "expected": [1, 1, 0], "now": t("13:04:02"), "requested_at": t("13:04:00"),
            "ready_at": t("13:04:00"), "wait_limit_at": t("13:19:00"), "party_id": "PA-S1", "rep_id": "P1", "headcount": headcount,
            "taxi_type": "MEDIUM", "preferred_zone_id": None, "pickups": pickups, "dropoff_ids": {"P1": "STOP-1"},
            "route_costs": [{k: x[k] for k in ("from", "to", "duration_seconds", "distance_m")} for x in legs if x["status"] == "OK"],
            "route_cost_version": "MAP-2", "valid_until": t("13:10:00"), "route_legs": legs, **changes}


def request_for(found):
    return {"job_id": "J-S1", "deadline": t("13:05:00"), "route_cost_version": "MAP-2",
            "calls": [{"call_id": "C-S1", "version": 1, "party_route_version": 1, "policy_id": "FARE-12", "wait_limit_at": t("13:19:00"),
                       "pickup_candidates": [{k: p[k] for k in ("zone_id", "pickup_point_id", "walk_seconds")} for p in found["pickups"]]}],
            "route_costs": copy.deepcopy(found["route_costs"]),
            "party_snapshots": [{"party_id": "PA-S1", "rep_id": "P1", "mode": "SOLO", "taxi_type": "MEDIUM", "headcount": found["headcount"],
                                 "participants": [{"participant_id": "P1", "dropoff_id": "STOP-1"}]}]}


def pick(found, request=None, generation=1, now=NOW):
    return choose(found, request or request_for(found), generation, now)


def at(found, **kw):
    """(승차 시각, 지점, 칸). 후보가 없으면 None."""
    built = pick(found, **kw)
    return built and (built[0]["route_plan"]["pickup_at"][11:19], built[0]["pickup_point_id"], built[1])


def test_agreed_example_becomes_one_candidate():
    candidate, bay_id = pick(ready())
    assert bay_id == "B-3" and candidate["candidate_id"] and candidate["route_plan_id"]
    assert {k: v for k, v in candidate.items() if k not in ("candidate_id", "route_plan_id")} == {
        "route_plan_version": 1, "calls": [{"call_id": "C-S1", "version": 1, "party_route_version": 1}], "zone_id": "B",
        "pickup_point_id": "POINT-01", "boarding_window": {"from": t("13:05:32"), "until": t("13:19:00")}, "seat_count": 1,
        "route_plan": {"pickup_at": t("13:05:32"),
                       "stops": [{"sequence": 1, "stop_id": "STOP-1", "alight": ["P1"], "eta": t("13:20:32")}],
                       "passenger_times": [{"participant_id": "P1", "solo_seconds": 900, "pooled_seconds": 900, "detour_seconds": 0}],
                       "legs": [{"from": "POINT-01", "to": "STOP-1", "duration_seconds": 900, "distance_m": 5200, "on_board": ["P1"]}]}}


def test_four_riders_keep_one_reference_to_the_representative():
    candidate, _ = pick(ready(headcount=4))
    assert candidate["seat_count"] == 4 and candidate["route_plan"]["stops"][0]["alight"] == ["P1"]
    assert [p["participant_id"] for p in candidate["route_plan"]["passenger_times"]] == ["P1"]


def through(first="OK", last="OK"):
    return ready(headcount=3, via_ids={"POINT-01": "VIA"}, legs=[
        leg(duration=600, distance=3000, status=first) | {"to": "VIA"}, leg("VIA", duration=400, distance=2500, status=last)])


def test_waypoint_splits_the_way_without_a_stop_or_a_seat():
    candidate, _ = pick(through())
    plan = candidate["route_plan"]
    assert plan["legs"] == [
        {"from": "POINT-01", "to": "VIA", "duration_seconds": 600, "distance_m": 3000, "on_board": ["P1"]},
        {"from": "VIA", "to": "STOP-1", "duration_seconds": 400, "distance_m": 2500, "on_board": ["P1"]}]
    assert plan["stops"] == [{"sequence": 1, "stop_id": "STOP-1", "alight": ["P1"], "eta": t("13:22:12")}]
    assert plan["passenger_times"] == [{"participant_id": "P1", "solo_seconds": 1000, "pooled_seconds": 1000, "detour_seconds": 0}]
    assert candidate["seat_count"] == 3


@pytest.mark.parametrize("ways", [{"first": "NO_ROUTE"}, {"last": "NO_ROUTE"}])
def test_waypoint_needs_both_legs(ways):
    assert pick(through(**ways)) is None


def test_waypoint_without_its_legs_is_refused():
    with pytest.raises(InvalidInput) as e:
        pick(ready(via_ids={"POINT-01": "VIA"}))
    assert e.value.reason == "COST_MISSING"


def two(a=None, b=None, legs=None):
    return ready(a or pickup("POINT-02", "A", bays=[bay("A-2")]), b or pickup(), legs=legs)


@pytest.mark.parametrize("found, chosen", [
    (two(), ("13:05:32", "POINT-02", "A-2")),
    (two(a=pickup("POINT-02", "A", walk=10, bays=[bay("A-2")])), ("13:05:32", "POINT-01", "B-3")),
    (two(a=pickup("POINT-02", "A", walk=1, bays=[bay("A-2", boarding=("13:06:00", "13:29:01"))]),
         b=pickup(walk=2, bays=[bay(boarding=("13:06:00", "13:29:01"))])), ("13:06:00", "POINT-02", "A-2")),
    (two(legs=[leg("POINT-02", duration=901), leg()]), ("13:05:32", "POINT-01", "B-3")),
    (two(legs=[leg("POINT-02", distance=5201), leg()]), ("13:05:32", "POINT-01", "B-3")),
    (ready(pickup(bays=[bay("B-4"), bay("B-3")])), ("13:05:32", "POINT-01", "B-3")),
], ids=["구역 ID", "짧은 보행", "이른 승차 다음 보행", "짧은 주행", "짧은 거리", "칸 ID"])
def test_ties_are_broken_in_order_whatever_the_input_order(found, chosen):
    reversed_found = copy.deepcopy(found)
    reversed_found["pickups"].reverse()
    reversed_found["route_legs"].reverse()
    for p in reversed_found["pickups"]:
        p["bays"].reverse()
    assert at(found) == chosen
    assert pick(reversed_found) == pick(found) == pick(copy.deepcopy(found))


def test_identifiers_follow_the_job_versions_route_bay_and_time():
    base = pick(ready())[0]["candidate_id"]
    changed = [pick(ready(), request=request_for(ready()) | {"job_id": "J-S2"}),
               pick(ready(legs=[leg(duration=901)])), pick(ready(pickup(bays=[bay("B-4")]))),
               pick(ready(), now=NOW + timedelta(seconds=5))]
    assert len({base, *(c["candidate_id"] for c, _ in changed)}) == 5


@pytest.mark.parametrize("walk, expected", [(58, ("13:06:30", "POINT-01", "B-3")), (59, None)], ids=["구간의 마지막 초", "1초 늦음"])
def test_arrival_must_fit_the_boarding_window(walk, expected):
    assert at(ready(pickup(walk=walk, bays=[bay(boarding=("13:04:03", "13:06:31"))]))) == expected


@pytest.mark.parametrize("free_until, expected", [("13:06:32", "13:05:32"), ("13:06:31", None)], ids=["끝 일치", "1초 부족"])
def test_stop_must_end_within_the_free_span(free_until, expected):
    found = ready(pickup(bays=[bay(free=("13:04:02", free_until))]))
    assert at(found) == (expected and (expected, "POINT-01", "B-3"))


def test_confirmation_lead_and_the_first_wait_limit_bound_the_pickup():
    assert at(ready(pickup(cutoff_lead_seconds=120)))[0] == "13:06:03"
    assert at(ready(pickup(walk=807))) is not None and at(ready(pickup(walk=808))) is None  # 13:19:00 정각은 늦다


@pytest.mark.parametrize("change, chosen", [
    ({"blocked": [span("13:04:30", "13:06:00")]}, "13:06:00"),
    ({"blocked": [span("13:06:32", "13:07:00")]}, "13:05:32"),
    ({"blocked": [span("13:04:00", None)]}, None),
    ({"bays": [bay(pending=[("13:04:02", "13:07:00")])]}, "13:07:00"),
    ({"bays": []}, None),
], ids=["차단 뒤", "정차 끝에서 시작하는 차단", "끝없는 차단", "정리 대기 뒤", "칸 없음"])
def test_blocked_and_pending_spans_are_not_used(change, chosen):
    built = at(ready(pickup() | change))
    assert (built and built[0]) == chosen


@pytest.mark.parametrize("walk, pickup_at", [(0, "13:05:32"), (300, "13:10:32")])
def test_the_rider_can_still_walk_there_until_the_hold_ends(walk, pickup_at):
    assert at(ready(pickup(walk=walk)))[0] == pickup_at


def test_later_free_span_is_used_when_the_first_is_too_short():
    spot = bay()
    spot["free"] = [span("13:04:02", "13:04:30"), span("13:08:00", "13:30:00")]
    assert at(ready(pickup(bays=[spot])))[0] == "13:08:00"


def test_no_route_drops_only_that_direction():
    assert at(two(legs=[leg("POINT-02", status="NO_ROUTE"), leg()])) == ("13:05:32", "POINT-01", "B-3")
    assert pick(ready(legs=[leg(status="NO_ROUTE")])) is None


def test_checked_empty_is_the_only_outcome_without_a_candidate():
    empty = ready() | {"outcome": "EMPTY", "reason": "NO_OPEN_SPACE", "pickups": []}
    assert pick(empty, request=request_for(ready())) is None


@pytest.mark.parametrize("outcome", ["HELD", "CHANGED", "EXCLUDED", "OTHER"])
def test_other_outcomes_stop_the_caller(outcome):
    with pytest.raises(InvalidInput):
        pick({"outcome": outcome, "reason": "X", "call_id": "C-S1"}, request=request_for(ready()))


def edited(path, value):
    found = ready()
    request = request_for(found)
    target = {"found": found, "request": request}
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return found, request


@pytest.mark.parametrize("path, value", [
    (("found", "expected"), [2, 1, 0]), (("found", "expected"), [1, 2, 0]), (("found", "expected"), [1, 1, 1]),
    (("found", "call_id"), "C-S2"), (("found", "party_id"), "PA-S2"), (("found", "rep_id"), "P9"),
    (("found", "dropoff_ids"), {"P1": "STOP-2"}), (("found", "dropoff_ids"), {"P1": "STOP-1", "P2": "STOP-1"}),
    (("found", "headcount"), 5), (("found", "headcount"), 0), (("found", "headcount"), True), (("found", "taxi_type"), "DELUXE"),
    (("found", "wait_limit_at"), t("13:20:00")), (("found", "route_cost_version"), "MAP-3"), (("found", "valid_until"), t("13:04:02")),
    (("found", "ready_at"), t("13:04:03")), (("found", "ready_at"), "2026-12-24T13:04:00"), (("found", "ready_at"), "2026-12-24T22:04:00+09:00"),
    (("request", "deadline"), t("13:04:02")), (("request", "party_snapshots", 0, "mode"), "PARTY_ONLY"),
    (("request", "calls", 0, "pickup_candidates"), []),
    (("request", "calls", 0, "pickup_candidates", 0, "walk_seconds"), 1),
    (("found", "pickups", 0, "walk_seconds"), -1), (("found", "pickups", 0, "walk_seconds"), True),
    (("found", "pickups", 0, "stop_seconds"), 0), (("found", "pickups", 0, "cutoff_lead_seconds"), -1),
    (("found", "pickups"), [pickup(), pickup()]), (("found", "pickups", 0, "bays"), [bay(), bay()]),
    (("found", "route_legs"), []), (("found", "route_legs"), [leg(), leg(duration=901)]),
    (("found", "route_legs", 0, "route_cost_version"), "MAP-1"), (("found", "route_legs", 0, "valid_until"), t("13:04:02")),
    (("found", "route_legs", 0, "duration_seconds"), -1), (("found", "route_legs", 0, "distance_m"), True),
    (("found", "route_costs", 0, "duration_seconds"), 899),
])
def test_mismatched_or_broken_input_is_an_error_not_an_empty_answer(path, value):
    found, request = edited(path, value)
    with pytest.raises(InvalidInput):
        pick(found, request=request)


def registered(point="POINT-01", zone="B", walk=0):
    return {"zone_id": zone, "pickup_point_id": point, "walk_seconds": walk}


def cost(point="POINT-01", duration=900, distance=5200):
    return {"from": point, "to": "STOP-1", "duration_seconds": duration, "distance_m": distance}


CANDIDATES = ("request", "calls", 0, "pickup_candidates")


@pytest.mark.parametrize("path, value", [
    (CANDIDATES, [registered(zone="A")]),
    (CANDIDATES, [registered(walk=99), registered()]),
    (CANDIDATES, [registered(), registered(walk=99)]),
    (CANDIDATES, [registered(), registered()]),
    (CANDIDATES, [registered(walk=False)]),
    (CANDIDATES, [registered(), registered("POINT-02", "A", walk=-1)]),
    (("found", "route_costs"), []),
    (("found", "route_costs"), [cost(), cost("POINT-09")]),
    (("found", "route_costs"), [cost(), cost(duration=901)]),
    (("found", "route_costs", 0, "distance_m"), 5200.0),
    (("request", "route_costs"), [cost(duration=901)]),
    (("request", "route_costs"), []),
    (("request", "route_costs"), [cost(), cost(duration=901)]),
    (("request", "route_costs", 0, "duration_seconds"), 900.0),
    (("found", "route_legs"), [leg(), leg("POINT-02", status="NO_ROUTE", until="13:04:02")]),
    (("found", "route_legs"), [leg(), leg("POINT-02", status="NO_ROUTE", version=None)]),
    (("found", "route_legs"), [leg(), leg("POINT-02", status="NO_ROUTE", version="MAP-1")]),
    (("found", "route_legs"), [leg(), leg("POINT-02", status="NO_ROUTE", until="13:09:00")]),
    (("found", "valid_until"), t("13:11:00")),
    (("found", "pickups"), []),
    (("request", "job_id"), None),
    (("request", "job_id"), ""),
], ids=["등록 구역 다름", "중복 지점 앞이 다름", "중복 지점 뒤가 다름", "같은 지점 두 번", "등록 보행 False", "안 쓰는 지점의 음수 보행",
        "OK 구간의 비용 없음", "구간 없는 비용", "비용 충돌", "실수 거리", "등록 비용 다름", "등록 비용 없음", "등록 비용 충돌",
        "등록 실수 시간", "지난 NO_ROUTE", "버전 없는 NO_ROUTE", "다른 버전 NO_ROUTE", "NO_ROUTE가 더 이른데 늦은 전체 기한", "어느 구간과도 다른 전체 기한",
        "READY인데 지점 없음", "작업 ID 없음", "작업 ID 빈 값"])
def test_registration_and_costs_must_match_exactly(path, value):
    found, request = edited(path, value)
    with pytest.raises(InvalidInput):
        pick(found, request=request)


def test_false_is_not_a_zero_distance():
    found = ready(legs=[leg(distance=0)])
    found["route_costs"][0]["distance_m"] = False
    with pytest.raises(InvalidInput):
        pick(found, request=request_for(ready(legs=[leg(distance=0)])))


def test_extra_registered_points_and_missing_registered_costs_key_are_accepted():
    found = ready()
    request = request_for(found)
    request["calls"][0]["pickup_candidates"].append(registered("POINT-02", "A", walk=30))
    del request["route_costs"]
    assert pick(found, request=request) == pick(found)


def test_job_body_of_another_job_asks_neither_quote_nor_hold(monkeypatch):
    asked = stored(monkeypatch, ready(), body_id="J-OTHER")
    with pytest.raises(InvalidInput):
        hold(ready())
    assert asked == []


def test_stale_generation_is_an_error():
    with pytest.raises(InvalidInput):
        pick(ready(), generation=2)


class Conn:
    @asynccontextmanager
    async def transaction(self):
        yield


def stored(monkeypatch, found, job_id="J-S1", generation=1, owner="J-S1", body_id="J-S1", original=("SOLO", "MEDIUM")):
    """콜백이 읽는 작업·호출·시각을 대신한다. hold_single의 견적과 확보 호출을 센다."""
    asked = []

    async def row(conn, query, *args):
        if "dispatch_jobs" in query:
            return {"request_body": request_for(ready()) | {"job_id": body_id}} if args == (job_id,) else None
        if "call_conditions" in query:
            return original and {"mode": original[0], "taxi_type": original[1]}
        return {"dispatch_job_id": owner, "dispatch_generation": generation}

    async def clock(conn):
        return NOW

    async def nothing(*args):
        return None

    async def quote_for(conn, job, candidate_id, make_quote, alone=None):
        asked.append(("quote", job, candidate_id, alone))
        return service.result("APPLIED", {"quote": {"quote_id": "Q1"}})

    async def hold_alone(conn, job, candidate, bay_id, quote, supply):
        asked.append(("hold", job, candidate, bay_id, quote))
        return service.result("APPLIED", {"proposal_id": "prop_1"})
    monkeypatch.setattr(repo, "row", row)
    monkeypatch.setattr(repo, "clock", clock)
    monkeypatch.setattr(quoting, "_held", nothing)
    monkeypatch.setattr(quoting, "_refuse_alone", nothing)
    monkeypatch.setattr(quoting, "quote_for", quote_for)
    monkeypatch.setattr(service, "hold_alone", hold_alone)
    return asked


def hold(found):
    return asyncio.run(quoting.hold_single(Conn(), "J-S1", builder(found), None, {}))


def test_quote_and_hold_receive_the_same_candidate(monkeypatch):
    asked = stored(monkeypatch, ready())
    assert hold(ready())["outcome"] == "APPLIED"
    [(_, job, candidate_id, alone), (_, held_job, candidate, bay_id, quote)] = asked
    assert (job, held_job, bay_id, quote) == ("J-S1", "J-S1", "B-3", {"quote_id": "Q1"})
    assert alone == candidate == pick(ready())[0] and candidate_id == candidate["candidate_id"]


def test_no_candidate_asks_neither_quote_nor_hold(monkeypatch):
    asked = stored(monkeypatch, ready())
    assert hold(ready(legs=[leg(status="NO_ROUTE")]))["error"] == "NO_CANDIDATE" and asked == []


@pytest.mark.parametrize("found, kw", [
    (ready(), {"generation": 2}), (ready(), {"owner": "J-OTHER"}), (ready(), {"job_id": "J-NONE"}),
    ({"outcome": "HELD", "reason": "COST_STALE", "call_id": "C-S1"}, {}),
], ids=["다른 세대", "다른 작업의 호출", "작업 없음", "입력 보류"])
def test_broken_basis_asks_neither_quote_nor_hold(monkeypatch, found, kw):
    asked = stored(monkeypatch, found, **kw)
    with pytest.raises(InvalidInput):
        hold(found)
    assert asked == []


def of_taxi(found_taxi, party_taxi):
    found = ready(taxi_type=found_taxi)
    request = request_for(found)
    request["party_snapshots"][0]["taxi_type"] = party_taxi
    return found, request


def test_a_deluxe_job_becomes_a_candidate():
    found, request = of_taxi("DELUXE", "DELUXE")
    assert pick(found, request=request)[1] == "B-3"


@pytest.mark.parametrize("found_taxi, party_taxi", [("MEDIUM", "DELUXE"), ("DELUXE", "MEDIUM"), ("LARGE", "LARGE")])
def test_a_vehicle_that_differs_or_is_unsupported_makes_no_candidate(found_taxi, party_taxi):
    found, request = of_taxi(found_taxi, party_taxi)
    with pytest.raises(InvalidInput):
        pick(found, request=request)


@pytest.mark.parametrize("original", [None, ("SOLO", "DELUXE"), ("SOLO", None), ("PARTY_ONLY", "MEDIUM")],
                         ids=["원본 없음", "차종 다름", "차종 없음", "방식 다름"])
def test_a_call_that_no_longer_matches_asks_neither_quote_nor_hold(monkeypatch, original):
    asked = stored(monkeypatch, ready(), original=original)
    with pytest.raises(InvalidInput):
        hold(ready())
    assert asked == []


def test_an_input_without_an_outcome_is_malformed_not_a_crash(monkeypatch):
    found = {k: v for k, v in ready().items() if k != "outcome"}
    asked = stored(monkeypatch, ready())
    with pytest.raises(InvalidInput) as e:
        hold(found)
    assert e.value.reason == "MALFORMED" and asked == []


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
def test_one_rider_is_quoted_and_held_on_the_chosen_bay(w):  # noqa: F811
    """동승 조건이 빈 단독 작업이 기존 견적·확보를 지나 고른 칸에 잡힌다."""
    call = w.j["request"]["calls"][0]
    party = w.j["request"]["party_snapshots"][0]
    call_id, rep, party_id = call["call_id"], party["rep_id"], party["party_id"]
    w.sql("delete from party_members where party_id = %s and participant_id <> %s", party_id, rep)
    w.sql("update parties set mode = 'SOLO' where party_id = %s", party_id)
    w.sql("update calls set mode = 'SOLO' where call_id = %s", call_id)
    w.sql("update call_conditions set headcount = 1, gender_rule = null, max_size = null, walk_limit = null, detour_limit = null"
          " where call_id = %s", call_id)

    def z(clock):
        return w.z(clock)
    spot = {"bay_id": "B-3", "free": [{"from": z("13:04:02"), "until": z("13:18:00")}],
            "boarding_windows": [{"from": z("13:14:00"), "until": z("13:16:00")}], "cleanup_pending": []}
    cost = {"from": "POINT-01", "to": "STOP-1", "status": "OK", "duration_seconds": 900, "distance_m": 5200, "route_cost_version": "MAP-2",
            "valid_until": z("13:10:00")}
    found = ready(pickup(walk=240, bays=[spot]), legs=[cost]) | {
        "call_id": call_id, "expected": [1, 1, 0], "party_id": party_id, "rep_id": rep, "dropoff_ids": {rep: "STOP-1"},
        "ready_at": call["requested_at"], "wait_limit_at": call["wait_limit_at"], "valid_until": z("13:10:00")}
    request = {**w.j["request"], "job_id": "J-S1", "deadline": z("13:05:00"), "route_costs": found["route_costs"],
               "calls": [{**call, "pickup_candidates": [{"zone_id": "B", "pickup_point_id": "POINT-01", "walk_seconds": 240}]}],
               "party_snapshots": [{**party, "mode": "SOLO", "headcount": 1,
                                    "participants": [{"participant_id": rep, "dropoff_id": "STOP-1"}]}]}

    async def enroll(c):
        async with c.transaction():
            calls = await repo.load_calls(c, [call_id])
        expected = {i: (x["version"], x["route_version"], x["dispatch_generation"]) for i, x in calls.items()}
        return await service.register_job(c, request, expected, basis=JobBasis.of(request, calls))
    assert run(w, enroll)["outcome"] == "APPLIED"

    async def make_quote(conn, basis):
        fare = w.quote()["parties"][0] | {"call_id": call_id, "solo_estimate_krw": 24000, "pooled_estimate_krw": 24000, "saving_krw": 0,
                                          "offered_cap_krw": 24000, "shares": [{"participant_id": rep, "estimate_krw": 24000}]}
        chosen = basis["candidate"]
        return w.quote(candidate_id=chosen["candidate_id"], route_plan_id=chosen["route_plan_id"], route_plan_version=1, parties=[fare],
                       leg_fares_krw=[24000], estimated_income_krw=24000)

    done = run(w, lambda c: quoting.hold_single(c, "J-S1", builder(found), make_quote, w.supply()))
    assert done["outcome"] == "APPLIED", done
    assert w.sql("select bay_id, seat_count, status from reservations") == [("B-3", 1, "HELD")]
    assert w.sql("select call_id, rep_id from offer_parties") == [(call_id, rep)]
    assert w.statuses()[call_id] == "PROVISIONAL"
