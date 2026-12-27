import io
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from matching.engine import Budget, Job, MatchInput, match, match_contract, needed_legs, parse_utc
from tools import match_medium

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
# 승차 지점 P·Q, 하차 지점 a·b·c
LEGS = {("P", "a"): 600, ("P", "b"): 900, ("P", "c"): 1000, ("a", "b"): 400, ("b", "a"): 500, ("a", "c"): 500, ("c", "a"): 700,
        ("b", "c"): 200, ("c", "b"): 200, ("Q", "a"): 600, ("Q", "b"): 700, ("Q", "c"): 900}


def at(minutes=0, seconds=0):
    return (NOW + timedelta(minutes=minutes, seconds=seconds)).isoformat()


def call(name, drops="a", walks=None, **changes):
    return {"call_id": name, "party_id": f"pty_{name}", "representative_id": f"ptc_{name}", "version": 1, "headcount": len(drops),
            "gender": "FEMALE", "gender_rule": "SAME", "taxi_type": "MEDIUM", "pool_consent": True, "eligible": True, "max_size": 3,
            "member_ids": [f"mem_{name}{i}" for i in range(len(drops))],
            "walk_limit_seconds": 300, "wait_limit_seconds": 1800, "detour_limit_seconds": 600,
            "requested_at": at(-1), "ready_at": at(), "wait_limit_at": at(29),
            "pickups": [{"pickup_point_id": p, "walk_seconds": s} for p, s in (walks or {"P": 60}).items()], "dropoffs": list(drops), **changes}


def source(*calls, legs=LEGS, **changes):
    return {"contract_version": "0.1", "now": at(), "requests": list(calls), "excluded_pairs": [],
            "travel": [{"from": a, "to": b, "seconds": s, "meters": s * 10} for (a, b), s in legs.items()], **changes}


def run(*calls, limit=20, budget=None, first=(), is_complete=True, **changes):
    return match(MatchInput.model_validate(source(*calls, **changes)), limit, budget, first, is_complete)


def stops_after(checks):
    """시간을 checks번 확인한 뒤에 다 쓴 것으로 보는 예산."""
    ticks = iter([0] * checks + [10])
    return Budget(5, lambda: next(ticks))


def pairs(result):
    return [tuple(p.call_id for p in c.parties) for c in result.candidates]


def test_one_plus_one():
    result = run(call("x", "a", {"P": 60}, requested_at=at(-2)), call("y", "b", {"P": 180}))
    assert result.status == "OK" and result.ineligible == ()
    found, = result.model_dump(mode="json")["candidates"]
    assert found.pop("candidate_id").startswith("cand_") and found.pop("route_plan_id").startswith("route_")
    assert found.pop("route_plan_version") == 1
    parties = found.pop("parties")
    assert found == {
        "matching_group": "MEDIUM:FEMALE", "pickup_point_id": "P", "headcount": 2, "pickup_at": "2026-12-27T12:03:00Z",
        "window": {"start_at": "2026-12-27T12:03:00Z", "end_at": "2026-12-27T12:29:00Z"},
        "duration_seconds": 1000, "distance_meters": 10000, "max_detour_seconds": 100, "total_wait_seconds": 540,
        "stops": [{"sequence": 1, "point_id": "a", "arrival_seconds": 600, "call_ids": ["x"]},
                  {"sequence": 2, "point_id": "b", "arrival_seconds": 1000, "call_ids": ["y"]}]}
    assert parties[0] == {"call_id": "x", "party_id": "pty_x", "version": 1, "headcount": 1, "eligible": True, "pool_consent": True,
                          "matching_group": "MEDIUM:FEMALE", "requested_at": "2026-12-27T11:58:00Z", "walk_seconds": 60, "wait_seconds": 300,
                          "detour_seconds": 0}
    assert (parties[1]["wait_seconds"], parties[1]["detour_seconds"]) == (240, 100)


def test_two_plus_one_tries_every_order():
    found, = run(call("x", "ac"), call("y", "b")).candidates
    # a→b→c: a 0, b 100, c 200. a→c→b: a 0, c 100, b 400. b나 c를 먼저 가면 a가 더 돈다
    assert [s.point_id for s in found.stops] == ["a", "b", "c"]
    assert (found.headcount, found.max_detour_seconds, found.duration_seconds) == (3, 200, 1200)
    assert [p.detour_seconds for p in found.parties] == [200, 100]


def test_same_dropoff_is_one_stop():
    found, = run(call("x", "aa"), call("y", "a")).candidates
    assert len(found.stops) == 1 and found.stops[0].call_ids == ("x", "y") and found.max_detour_seconds == 0


def test_two_points_make_separate_candidates():
    result = run(call("x", "a", {"P": 60, "Q": 120}), call("y", "b", {"P": 60, "Q": 60}))
    assert [(c.pickup_point_id, c.max_detour_seconds, c.total_wait_seconds) for c in result.candidates] == [("P", 100, 240), ("Q", 300, 360)]
    assert len({c.candidate_id for c in result.candidates}) == 2
    assert run(call("x", "a", {"P": 60}), call("y", "b", {"Q": 60})).candidates == ()


@pytest.mark.parametrize("change, reason", [
    ({"taxi_type": "LARGE"}, "NOT_MEDIUM"), ({"pool_consent": False}, "NO_POOL_CONSENT"), ({"gender": "MIXED"}, "MIXED_PARTY"),
    ({"headcount": 3}, "HEADCOUNT"), ({"max_size": 1}, "MAX_SIZE"), ({"dropoffs": []}, "DROPOFF_MISSING"), ({"wait_limit_at": at()}, "WAIT_EXPIRED"),
    ({"gender_rule": "ANY"}, "GENDER_RULE"), ({"ready_at": at(0, 1)}, "NOT_READY"), ({"eligible": False}, "NOT_ELIGIBLE"),
    ({"headcount": 2, "dropoffs": ["a", "b"], "member_ids": ["m", "m"]}, "DUPLICATE_PARTICIPANT")])
def test_ineligible_calls_are_reported(change, reason):
    result = run(call("x"), call("y", "b", **change))
    assert result.candidates == () and [(i.call_id, i.reason) for i in result.ineligible] == [("y", reason)]


def test_who_can_ride_together():
    assert run(call("x"), call("y", "b", gender="MALE")).candidates == ()
    assert pairs(run(call("x", gender="MALE"), call("y", "b", gender="MALE"))) == [("x", "y")]
    assert run(call("x"), call("y", "b", party_id="pty_x")).candidates == ()
    assert run(call("x"), call("y", "b", member_ids=["mem_x0"])).candidates == ()
    assert run(call("x", "ab"), call("y", "bc")).candidates == ()
    assert run(call("x", "ab"), call("y", "c", max_size=2)).candidates == ()
    assert run(call("x"), call("y", "b"), excluded_pairs=[["y", "x"]]).candidates == ()


def test_limits_include_the_edge_and_window_excludes_its_end():
    assert run(call("x", walk_limit_seconds=60), call("y", "b", detour_limit_seconds=100)).candidates
    assert not run(call("x", walk_limit_seconds=59), call("y", "b")).candidates
    # b를 먼저 가면 a가 800초 돈다. 그래서 다른 순서로도 피할 수 없다
    assert not run(call("x"), call("y", "b", detour_limit_seconds=99)).candidates
    assert not run(call("x"), call("y", "b", wait_limit_at=at(1))).candidates
    found, = run(call("x"), call("y", "b", wait_limit_at=at(1, 1))).candidates
    assert found.window.end_at - found.window.start_at == timedelta(seconds=1)


def test_past_ready_time_starts_from_now_and_rounds_up():
    found, = run(call("x", ready_at=at(-5)), call("y", "b", ready_at=at(-9)), now=(NOW + timedelta(milliseconds=300)).isoformat()).candidates
    assert found.window.start_at == NOW + timedelta(seconds=61)


def test_unknown_leg_is_never_guessed():
    without = {pair: s for pair, s in LEGS.items() if pair != ("a", "b")}
    assert run(call("x"), call("y", "b", detour_limit_seconds=600), legs=without).candidates == ()
    found, = run(call("x", detour_limit_seconds=800), call("y", "b"), legs=without).candidates
    assert [s.point_id for s in found.stops] == ["b", "a"]
    assert run(call("x"), call("y", "b"), legs={("P", "a"): 600}).candidates == ()


def test_keeps_the_best_in_each_bucket():
    calls = [call("late", "a", requested_at=at(-1)), call("early", "a", requested_at=at(-3)), call("far", "b", requested_at=at(-9)),
             call("slow", "a", {"P": 90}, requested_at=at(-9, -1)), call("two", "aa", requested_at=at(-1))]
    result = run(*calls, limit=2)
    # 우회가 0인 짝 가운데 접수한 때부터 기다린 시간의 합이 짧은 순: 360초, 781초, 901초
    assert pairs(result)[:2] == [("early", "late"), ("slow", "late")]
    assert [c.headcount for c in result.candidates] == [2, 2, 3, 3]
    assert pairs(run(*reversed(calls), limit=2)) == pairs(result)


def test_stops_at_the_deadline_with_what_it_has():
    calls = [call("x", requested_at=at(-9)), call("y", "b", requested_at=at(-5)), call("z", "b", requested_at=at(-2))]
    result = run(*calls, budget=stops_after(2))  # 짝에서 한 번, 지점에서 한 번 확인한다
    assert result.status == "PARTIAL" and pairs(result) == [("x", "y")] and result.unevaluated_call_ids == ("z",)
    assert run(*calls).status == "OK" and len(run(*calls).candidates) == 3 and run(*calls).unevaluated_call_ids == ()
    cut = run(call("x", walks={"P": 60, "Q": 60}), call("y", "b", {"P": 60, "Q": 60}), budget=stops_after(2))
    assert cut.status == "PARTIAL" and [c.pickup_point_id for c in cut.candidates] == ["P"]


def test_calls_that_missed_their_turn_go_first():
    calls = [call("x", requested_at=at(-9)), call("y", "b", requested_at=at(-5)), call("z", "b", requested_at=at(-2))]
    result = run(*calls, budget=stops_after(2), first=("z",))
    assert pairs(result) == [("x", "z")] and result.unevaluated_call_ids == ("y",)
    assert run(*calls, first=("z",)).candidates == run(*calls).candidates  # 순위는 그대로다


def test_unfinished_routes_are_not_a_verdict():
    result = run(call("x"), call("y", "b"), legs={}, is_complete=False)
    assert (result.status, result.candidates, result.unevaluated_call_ids) == ("PARTIAL", (), ("x", "y"))


def test_detour_is_not_a_verdict_while_another_order_is_unknown():
    # b를 먼저 가면 a가 800초 돌아 한도를 넘고, a를 먼저 가는 순서는 a→b 비용을 아직 모른다
    calls = [call("x"), call("y", "b")]
    without = {pair: s for pair, s in LEGS.items() if pair != ("a", "b")}
    result = run(*calls, legs=without, is_complete=False)
    assert (result.status, result.candidates, result.unevaluated_call_ids) == ("PARTIAL", (), ("x", "y"))
    # 다음 회차에 먼저 접수한 짝이 있어도 두 호출부터 다시 보고, 이번에는 후보가 된다
    older = [call("v", requested_at=at(-9)), call("w", "b", requested_at=at(-8))]
    again = run(*older, *calls, budget=stops_after(2), first=result.unevaluated_call_ids)
    assert pairs(again) == [("x", "y")] and again.unevaluated_call_ids == ("v", "w")
    # 다 구한 입력에서 빠진 구간은 길이 없는 것이라 판정이 끝난다
    done = run(*calls, legs=without)
    assert (done.status, done.candidates, done.unevaluated_call_ids) == ("OK", (), ())
    assert reasons(solve(job([job_call("x"), job_call("y")], [party("x"), party("y", "b")], without))) == [("x", "y", "DETOUR_LIMIT")]
    # 모든 순서를 계산했으면 일부만 구한 입력이라도 우회 초과로 확정한다
    known = run(call("x"), call("y", "b", detour_limit_seconds=99), is_complete=False)
    assert (known.status, known.candidates, known.unevaluated_call_ids) == ("PARTIAL", (), ())


def test_pair_is_judged_only_when_every_point_is():
    both = {"P": 60, "Q": 60}
    calls = [call("x", walks=both), call("y", "b", both, detour_limit_seconds=99)]
    without = {pair: s for pair, s in LEGS.items() if pair[0] != "Q"}
    # P는 우회 한도를 넘고 Q는 가능하다. Q를 보지 못했으면 아직 판정한 것이 아니다
    assert [c.pickup_point_id for c in run(*calls).candidates] == ["Q"]
    for cut in (run(*calls, legs=without, is_complete=False), run(*calls, budget=stops_after(2))):
        assert (cut.status, cut.candidates, cut.unevaluated_call_ids) == ("PARTIAL", (), ("x", "y"))
    # 한 지점이라도 가능했으면 나머지를 몰라도 판정한 것이다
    found = run(calls[0], call("y", "b", both), legs=without, is_complete=False)
    assert pairs(found) == [("x", "y")] and found.unevaluated_call_ids == ()
    # x는 z와의 판정이 끝났으므로 y만 남는다
    other = call("z", "b", {"P": 60}, detour_limit_seconds=99)
    mixed = run(*calls, other, legs=without, is_complete=False, excluded_pairs=[["y", "z"]])
    assert (mixed.candidates, mixed.unevaluated_call_ids) == ((), ("y",))


def test_id_changes_only_with_the_plan():
    def only_id(*calls, **changes):
        found, = run(*calls, **changes).candidates
        return found.candidate_id
    first = only_id(call("x"), call("y", "b"))
    assert only_id(call("y", "b"), call("x")) == first
    assert only_id(call("x"), call("y", "b"), now=at(1)) == first
    assert only_id(call("x", version=2), call("y", "b")) != first


def test_needed_legs_cover_every_order():
    data = MatchInput.model_validate(source(call("x", "ac"), call("y", "b"), call("m", "a", gender="MALE")))
    assert set(needed_legs(data.requests, data.excluded_pairs, data.now)) == {
        *(("P", d) for d in "abc"), *((a, b) for a in "abc" for b in "abc" if a != b)}
    assert needed_legs(data.requests, data.excluded_pairs, data.now, stops_after(0)) == []


@pytest.mark.parametrize("change", [{"contract_version": "0.2"}, {"now": "2026-12-27T12:00:00"}, {"unknown": 1}, {"requests": [call("x"), call("x")]}])
def test_wrong_input_is_refused(change):
    with pytest.raises(ValidationError):
        MatchInput.model_validate(source(**change))


# 아래는 B와 주고받는 계약 0.1. B의 normal과 two_points를 옮긴 것이 아니라 전달받은 칸 이름으로 새로 만든 값이다

JOB_NOW = "2026-12-24T13:04:01Z"


def hm(minute, second=0):
    return f"2026-12-24T13:{minute:02}:{second:02}Z"


SPOT_START, SPOT_UNTIL = hm(5), hm(25)


def party(name, drops="a", person=None, **changes):
    people = [{"participant_id": f"{name}{i}", "invite_seq": i, "dropoff_id": drop, "eligible": True, "pool_consent": True, "matching_group": "G1",
               **(person or {})} for i, drop in enumerate(drops, 1)]
    return {"party_id": f"pty_{name}", "rep_id": f"{name}1", "route_version": 1, "mode": "EXTERNAL_POOL", "taxi_type": "MEDIUM", "gender_rule": "SAME",
            "headcount": len(drops), "max_size": 3, "ready_at": hm(0), "walk_limit_seconds": 300, "wait_limit_seconds": 1800,
            "detour_limit_seconds": 600, "participants": people, **changes}


def spot(point="P", start=SPOT_START, until=SPOT_UNTIL, walk=60, zone=None):
    return {"zone_id": zone or f"zone_{point}","pickup_point_id": point, "walk_seconds": walk, "boarding_window": {"from": start, "until": until}}


def job_call(name, *spots, **changes):
    return {"call_id": name, "version": 1, "party_id": f"pty_{name}", "requested_at": hm(0), "wait_limit_at": hm(30), "policy_id": "pol_1",
            "party_route_version": 1, "pickup_candidates": list(spots or [spot()]), **changes}


def job(calls, parties, legs=LEGS, **changes):
    return {"contract_version": "0.1", "job_id": "job_1", "route_cost_version": "cost_1", "as_of": hm(4), "deadline": hm(4, 31),
            "excluded_combinations": [], "max_candidates_per_bucket": 20, "calls": calls, "party_snapshots": parties,
            "route_costs": [{"from": a, "to": b, "duration_seconds": s, "distance_m": s * 10} for (a, b), s in legs.items()], **changes}


def solve(data, budget=None, first=()):
    result = match_contract(Job.model_validate_json(json.dumps(data)), parse_utc(JOB_NOW), budget, first)
    return result.model_dump(mode="json", by_alias=True)


def reasons(result, name="rejected"):
    return [(*pair["call_ids"], pair["reason"]) for pair in result[name]]


def normal():
    return job([job_call("x", version=3, party_route_version=7), job_call("y", spot(start=hm(6), until=hm(20), walk=120))],
               [party("x", "ac", route_version=7), party("y", "b")])


def test_contract_two_plus_one():
    result = solve(normal())
    found, = result.pop("candidates")
    assert result == {"contract_version": "0.1", "job_id": "job_1", "route_cost_version": "cost_1", "computed_at": JOB_NOW, "rejected": [], "unevaluated": []}
    assert found.pop("candidate_id").startswith("cand_") and found.pop("route_plan_id").startswith("route_")
    # 걷는 시간 120초를 더하지 않고 늦은 쪽의 from을 그대로 쓴다
    assert found == {
        "route_plan_version": 1, "zone_id": "zone_P", "pickup_point_id": "P", "seat_count": 3, "boarding_window": {"from": hm(6), "until": hm(20)},
        "calls": [{"call_id": "x", "version": 3, "party_route_version": 7}, {"call_id": "y", "version": 1, "party_route_version": 1}],
        "route_plan": {
            "pickup_at": hm(6),
            "stops": [{"sequence": 1, "stop_id": "a", "alight": ["x1"], "eta": hm(16)},
                      {"sequence": 2, "stop_id": "b", "alight": ["y1"], "eta": hm(22, 40)},
                      {"sequence": 3, "stop_id": "c", "alight": ["x2"], "eta": hm(26)}],
            "legs": [{"from": "P", "to": "a", "distance_m": 6000, "duration_seconds": 600, "on_board": ["x1", "x2", "y1"]},
                     {"from": "a", "to": "b", "distance_m": 4000, "duration_seconds": 400, "on_board": ["x2", "y1"]},
                     {"from": "b", "to": "c", "distance_m": 2000, "duration_seconds": 200, "on_board": ["x2"]}],
            "passenger_times": [{"participant_id": "x1", "solo_seconds": 600, "pooled_seconds": 600, "detour_seconds": 0},
                                {"participant_id": "x2", "solo_seconds": 1000, "pooled_seconds": 1200, "detour_seconds": 200},
                                {"participant_id": "y1", "solo_seconds": 900, "pooled_seconds": 1000, "detour_seconds": 100}]}}


def test_contract_two_points():
    calls = [job_call("x", spot("P"), spot("Q")), job_call("y", spot("P"), spot("Q", hm(7)))]
    result = solve(job(calls, [party("x"), party("y", "b")]))
    assert [(c["pickup_point_id"], c["route_plan"]["pickup_at"]) for c in result["candidates"]] == [("P", hm(5)), ("Q", hm(7))]
    assert len({c["candidate_id"] for c in result["candidates"]}) == len({c["route_plan_id"] for c in result["candidates"]}) == 2
    assert result["rejected"] == result["unevaluated"] == []
    # 한 지점만 되는 짝도 거절이 아니다
    result = solve(job([calls[0], job_call("y", spot("P", walk=301), spot("Q"))], [party("x"), party("y", "b")]))
    assert [c["pickup_point_id"] for c in result["candidates"]] == ["Q"] and result["rejected"] == []


def test_contract_same_dropoff_is_one_stop():
    found, = solve(job([job_call("x"), job_call("y")], [party("x", "aa"), party("y")]))["candidates"]
    assert found["route_plan"]["stops"] == [{"sequence": 1, "stop_id": "a", "alight": ["x1", "x2", "y1"], "eta": hm(15)}]
    assert len(found["route_plan"]["legs"]) == 1


def test_faster_with_company_is_not_a_negative_detour():
    found, = solve(job([job_call("x"), job_call("y")], [party("x"), party("y", "b")], {("P", "a"): 100, ("a", "b"): 100, ("P", "b"): 900}))["candidates"]
    assert found["route_plan"]["passenger_times"][1] == {"participant_id": "y1", "solo_seconds": 900, "pooled_seconds": 200, "detour_seconds": 0}


@pytest.mark.parametrize("in_call, in_party, reason", [
    ({"party_id": "pty_x"}, {}, "SAME_PARTY"), ({"party_route_version": 2}, {}, "ROUTE_VERSION_MISMATCH"),
    ({"wait_limit_at": hm(4)}, {}, "WAIT_EXPIRED"), ({"wait_limit_at": hm(5)}, {}, "WAIT_LIMIT"), ({}, {"wait_limit_seconds": 299}, "WAIT_LIMIT"),
    ({"pickup_candidates": []}, {}, "NO_COMMON_POINT"), ({"pickup_candidates": [spot(start=hm(25), until=hm(28))]}, {}, "WINDOW_CLOSED"),
    ({}, {"walk_limit_seconds": 59}, "WALK_LIMIT"), ({}, {"detour_limit_seconds": 99}, "DETOUR_LIMIT"),
    ({}, {"mode": "SOLO"}, "NOT_POOL"), ({}, {"taxi_type": "LARGE"}, "NOT_MEDIUM"), ({}, {"gender_rule": "ANY"}, "GENDER_RULE"),
    ({}, {"headcount": 2}, "HEADCOUNT"), ({}, {"max_size": 1}, "MAX_SIZE"), ({}, {"ready_at": hm(4, 2)}, "NOT_READY"),
    ({}, {"person": {"eligible": False}}, "NOT_ELIGIBLE"), ({}, {"person": {"pool_consent": False}}, "NO_POOL_CONSENT"),
    ({}, {"person": {"matching_group": None}}, "MIXED_PARTY"), ({}, {"person": {"matching_group": "G2"}}, "GROUP_MISMATCH"),
    ({}, {"person": {"participant_id": "x1"}, "rep_id": "x1"}, "DUPLICATE_PARTICIPANT"), ({}, {"rep_id": "x1"}, "REP_MISSING"),
    # as_of는 13:04:00, 지금은 13:04:01이다. 준비 시각은 as_of와, 대기 한도는 지금과 비교한다
    ({}, {"ready_at": hm(4, 1)}, "NOT_READY"), ({"wait_limit_at": hm(4, 1)}, {}, "WAIT_EXPIRED")])
def test_contract_says_why_a_pair_is_rejected_once(in_call, in_party, reason):
    result = solve(job([job_call("y", **in_call), job_call("x")], [party("x"), party("y", "b", **in_party)]))
    assert (result["candidates"], reasons(result), result["unevaluated"]) == ([], [("x", "y", reason)], [])


def test_contract_rejects_by_pair():
    two = [job_call("x"), job_call("y")]
    assert reasons(solve(job(two, [party("x"), party("y", "b")], excluded_combinations=[["y", "x"]]))) == [("x", "y", "EXCLUDED")]
    assert reasons(solve(job(two, [party("x"), party("y", "b")], {("P", "a"): 600}))) == [("x", "y", "ROUTE_COST_MISSING")]
    assert reasons(solve(job(two, [party("x", "ab"), party("y", "bc")]))) == [("x", "y", "MAX_SIZE")]
    assert reasons(solve(job(two, [party("x", "ab"), party("y", "c", max_size=2)]))) == [("x", "y", "MAX_SIZE")]
    assert reasons(solve(job(two, [party("x", "ab", {"participant_id": "same"}), party("y", "c")]))) == [("x", "y", "DUPLICATE_PARTICIPANT")]


def test_contract_pickup_must_be_in_the_future():
    def two(*spots):
        return solve(job([job_call("x", *spots), job_call("y", *spots)], [party("x"), party("y", "b")]))
    for start in (hm(4), JOB_NOW):
        assert reasons(two(spot(start=start))) == [("x", "y", "WINDOW_CLOSED")]
    assert [c["route_plan"]["pickup_at"] for c in two(spot(start=hm(4, 2)))["candidates"]] == [hm(4, 2)]
    # 지난 지점만 빠지고 나머지 지점은 남는다
    result = two(spot("P", JOB_NOW), spot("Q"))
    assert [c["pickup_point_id"] for c in result["candidates"]] == ["Q"] and result["rejected"] == []
    # x와 y는 대기가 짧아 순위가 앞서지만 승차 시각이 지나 상한 한 자리를 차지하지 않는다
    calls = [job_call("x", spot(start=JOB_NOW)), job_call("y", spot(start=JOB_NOW)), job_call("z")]
    result = solve(job(calls, [party(name) for name in "xyz"], max_candidates_per_bucket=1))
    assert [[c["call_id"] for c in found["calls"]] for found in result["candidates"]] == [["x", "z"]]
    assert reasons(result) == [("x", "y", "WINDOW_CLOSED")] and result["unevaluated"] == []


def test_contract_never_mentions_a_call_without_its_party():
    calls, parties = [job_call("gone"), job_call("x"), job_call("y")], [party("x"), party("y", "b")]
    result = solve(job(calls, parties, max_candidates_per_bucket=1), first=["gone"])
    assert [[c["call_id"] for c in found["calls"]] for found in result["candidates"]] == [["x", "y"]]
    assert result["rejected"] == result["unevaluated"] == []
    # 정상 짝이 거절되거나 시간이 다 돼도 빠진 호출은 적지 않는다
    result = solve(job(calls, parties, excluded_combinations=[["x", "y"], ["gone", "x"]]))
    assert (result["candidates"], reasons(result), result["unevaluated"]) == ([], [("x", "y", "EXCLUDED")], [])
    result = solve(job(calls, parties), stops_after(0))
    assert (result["candidates"], result["rejected"], reasons(result, "unevaluated")) == ([], [], [("x", "y", "DEADLINE_EXCEEDED")])
    result = solve(job(calls[:2], parties[:1]))
    assert result["candidates"] == result["rejected"] == result["unevaluated"] == []


def test_contract_limit_only_logs_a_count(caplog):
    calls = [job_call("z"), job_call("x", requested_at=hm(1)), job_call("y")]
    parties = [party("x"), party("y"), party("z")]
    with caplog.at_level(logging.INFO, logger="matching.engine"):
        result = solve(job(calls, parties, max_candidates_per_bucket=2))
    # 우회가 모두 0이라 합산 대기가 짧은 순, 같으면 접수와 호출 ID 순이다
    assert [[c["call_id"] for c in found["calls"]] for found in result["candidates"]] == [["x", "y"], ["x", "z"]]
    assert result["rejected"] == result["unevaluated"] == []
    message, = [r.getMessage() for r in caplog.records if r.name == "matching.engine"]
    assert "1" in message and not any(name in message for name in "xyz")


@pytest.mark.parametrize("change, reason", [({"rep_id": "none"}, "REP_MISSING"), ({"ready_at": hm(4, 1)}, "NOT_READY")])
def test_contract_unfit_call_does_not_take_the_only_place(change, reason):
    calls = [job_call(name) for name in "xyz"]
    result = solve(job(calls, [party("x"), party("y", **change), party("z")], max_candidates_per_bucket=1))
    assert [[c["call_id"] for c in found["calls"]] for found in result["candidates"]] == [["x", "z"]]
    assert reasons(result) == [("x", "y", reason), ("y", "z", reason)]
    # y가 온전하면 x와 y가 그 자리를 차지한다. as_of에 막 준비된 일행도 온전하다
    result = solve(job(calls, [party("x"), party("y", ready_at=hm(4)), party("z")], max_candidates_per_bucket=1))
    assert [[c["call_id"] for c in found["calls"]] for found in result["candidates"]] == [["x", "y"]]


def test_contract_limit_counts_a_point_once_across_zones():
    a, b = spot(zone="zone_A"), spot(zone="zone_B")
    calls = [job_call("w", b), job_call("x", a), job_call("y", a), job_call("z", b)]
    parties = [party(name) for name in "wxyz"]
    result = solve(job(calls, parties, max_candidates_per_bucket=1))
    assert [(c["zone_id"], [ref["call_id"] for ref in c["calls"]]) for c in result["candidates"]] == [("zone_B", ["w", "z"])]
    assert ("x", "y") not in [pair[:2] for pair in reasons(result) + reasons(result, "unevaluated")]
    # 인원이 다르면 상한을 따로 센다
    parties[1] = party("x", "aa")
    assert [c["seat_count"] for c in solve(job(calls, parties, max_candidates_per_bucket=1))["candidates"]] == [2, 3]
    # 같은 짝이 두 구역에서 순위까지 같으면 받은 순서와 상관없이 같은 구역이 남는다
    for spots in ((a, b), (b, a)):
        found, = solve(job([job_call("x", *spots), job_call("y", *spots)], [party("x"), party("y")], max_candidates_per_bucket=1))["candidates"]
        assert found["zone_id"] == "zone_A"


def test_contract_partial_result():
    calls, parties = [job_call(name) for name in "xyz"], [party("x"), party("y", "b"), party("z", "b")]
    result = solve(job(calls, parties), stops_after(2))
    assert [[c["call_id"] for c in found["calls"]] for found in result["candidates"]] == [["x", "y"]]
    assert reasons(result, "unevaluated") == [("x", "z", "DEADLINE_EXCEEDED"), ("y", "z", "DEADLINE_EXCEEDED")] and result["rejected"] == []
    result = solve(job(calls, parties), stops_after(2), ["z"])
    assert reasons(result, "unevaluated") == [("x", "y", "DEADLINE_EXCEEDED"), ("y", "z", "DEADLINE_EXCEEDED")]

    # 지점 사이에서 멈추면, 이미 가능했던 짝은 후보로 남고 아직 안 된 짝은 미판정이다
    both = [job_call("x", spot("P"), spot("Q")), job_call("y", spot("P"), spot("Q"))]
    result = solve(job(both, parties[:2]), stops_after(2))
    assert len(result["candidates"]) == 1 and result["rejected"] == result["unevaluated"] == []
    both[1] = job_call("y", spot("P", walk=301), spot("Q"))
    result = solve(job(both, parties[:2]), stops_after(2))
    assert reasons(result, "unevaluated") == [("x", "y", "DEADLINE_EXCEEDED")] and result["candidates"] == result["rejected"] == []


def test_contract_is_the_same_every_time():
    data = normal()
    again = {**data, "calls": data["calls"][::-1], "party_snapshots": data["party_snapshots"][::-1], "route_costs": data["route_costs"][::-1]}
    assert solve(data) == solve(again)
    changed = solve({**data, "job_id": "job_2"})["candidates"][0]
    first = solve(data)["candidates"][0]
    assert changed["candidate_id"] != first["candidate_id"] and changed["route_plan_id"] == first["route_plan_id"]


@pytest.mark.parametrize("change", [
    {"contract_version": "0.2"}, {"unknown": 1}, {"as_of": "2026-12-24T22:04:00+09:00"}, {"as_of": "2026-12-24T13:04:00.5Z"}, {"deadline": 1},
    {"max_candidates_per_bucket": 0}, {"max_candidates_per_bucket": "2"}, {"calls": [job_call("x"), job_call("x")]}, {"party_snapshots": [party("x"), party("x")]},
    {"route_costs": [{"from": "P", "to": "a", "duration_seconds": s, "distance_m": 1} for s in (1, 2)]}])
def test_wrong_contract_input_is_refused(change):
    with pytest.raises(ValidationError):
        Job.model_validate_json(json.dumps({**normal(), **change}))


def test_command_line(tmp_path, capsys, monkeypatch):
    path = tmp_path / "input.json"
    path.write_text(json.dumps(normal()), encoding="utf-8")
    assert match_medium.main([str(path), "--now", JOB_NOW]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == solve(normal()) and len(printed["candidates"]) == 1
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(normal())))
    assert match_medium.main(["-", "--now", JOB_NOW]) == 0
    assert json.loads(capsys.readouterr().out) == printed

    path.write_text(json.dumps({**normal(), "calls": [job_call("x", version=0)]}), encoding="utf-8")
    assert match_medium.main([str(path), "--now", JOB_NOW]) == 2
    failed = capsys.readouterr()
    assert failed.out == "" and "calls.0.version" in failed.err
    assert match_medium.main([str(tmp_path / "none.json")]) == 2
    for wrong in (["--now", "2026-12-24 13:04"], ["--limit", "3"]):
        with pytest.raises(SystemExit) as stopped:
            match_medium.main([str(path), *wrong])
        assert stopped.value.code == 2
    monkeypatch.delenv("NAV_GRAPH_FILE", raising=False)
    assert match_medium.main(["--db"]) == 2


def test_command_line_never_succeeds_after_the_deadline(tmp_path, capsys, monkeypatch):
    path, elapsed = tmp_path / "input.json", [0]
    path.write_text(json.dumps(normal()), encoding="utf-8")
    assert match_medium.main([str(path), "--now", hm(4, 31)]) == 3
    assert match_medium.main([str(path)]) == 3  # --now가 없으면 실제 시각이라 이미 지났다
    assert capsys.readouterr().out == ""

    def slow(*args):
        result = match_contract(*args)
        elapsed[0] = 30
        return result
    monkeypatch.setattr(match_medium, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    monkeypatch.setattr(match_medium, "match_contract", slow)
    assert match_medium.main([str(path), "--now", JOB_NOW]) == 3
    assert capsys.readouterr().out == ""
