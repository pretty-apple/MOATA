"""배차 후보 선택 시험. DB·Redis 없이 unittest만으로도 돈다."""

import copy
import io
import itertools
import json
import os
import random
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from dispatch import selection
from dispatch.selection import SelectionInputError, evaluate_selection, select
from tools import select_dispatch

SERVICES = Path(__file__).resolve().parents[1]
PICKUP_AT = "2026-12-24T13:15:00Z"
POINT_ZONES = {"POINT-01": "B", "POINT-02": "A"}
# (출발, 도착): (초, m). 방향마다 값이 다르다.
COSTS = {
    ("POINT-01", "STOP-1"): (1080, 4800),
    ("POINT-01", "STOP-2"): (1560, 6900),
    ("POINT-01", "STOP-3"): (1680, 7400),
    ("POINT-02", "STOP-1"): (1020, 4500),
    ("POINT-02", "STOP-2"): (1500, 6600),
    ("POINT-02", "STOP-3"): (1620, 7100),
    ("STOP-1", "STOP-2"): (480, 2100),
    ("STOP-1", "STOP-3"): (600, 2600),
    ("STOP-2", "STOP-1"): (540, 2300),
    ("STOP-2", "STOP-3"): (240, 1000),
    ("STOP-3", "STOP-1"): (720, 3200),
    ("STOP-3", "STOP-2"): (300, 1200),
}


def at(clock):
    return f"2026-12-24T{clock}Z"


def after(instant, seconds):
    start = datetime.strptime(instant, "%Y-%m-%dT%H:%M:%SZ")
    return (start + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_call(
    call_id,
    dropoffs,
    requested="13:03:03",
    wait_limit="13:18:03",
    points=("POINT-01",),
    detour_limit=600,
    pickup_at=PICKUP_AT,
):
    """호출 하나와 일행 하나. dropoffs의 원소 하나가 참여자 한 명이다."""
    members = [f"{call_id}-P{n}" for n in range(1, len(dropoffs) + 1)]
    call = {
        "call_id": call_id,
        "version": 1,
        "party_id": f"PA-{call_id}",
        "requested_at": at(requested),
        "wait_limit_at": at(wait_limit),
        "policy_id": "FARE-12",
        "party_route_version": 1,
        "pickup_candidates": [
            {
                "zone_id": POINT_ZONES[point],
                "pickup_point_id": point,
                "walk_seconds": 120,
                "boarding_window": {"from": pickup_at, "until": at("13:16:00")},
            }
            for point in points
        ],
    }
    party = {
        "party_id": f"PA-{call_id}",
        "rep_id": members[0],
        "route_version": 1,
        "mode": "EXTERNAL_POOL",
        "taxi_type": "MEDIUM",
        "gender_rule": "SAME",
        "headcount": len(members),
        "max_size": 3,
        "ready_at": at(requested),
        "walk_limit_seconds": 480,
        "wait_limit_seconds": 900,
        "detour_limit_seconds": detour_limit,
        "participants": [
            {
                "participant_id": pid,
                "invite_seq": n,
                "dropoff_id": stop,
                "eligible": True,
                "pool_consent": True,
                "matching_group": "G1",
            }
            for n, (pid, stop) in enumerate(zip(members, dropoffs))
        ],
    }
    return call, party


def make_candidate(calls, candidate_id, pair, point, stop_order, pickup_at=PICKUP_AT):
    """주어진 하차 순서를 그대로 계산한 A의 후보."""
    parties = {call["call_id"]: party for call, party in calls}
    dropoffs = {
        p["participant_id"]: p["dropoff_id"]
        for call_id in pair
        for p in parties[call_id]["participants"]
    }
    riding, origin, elapsed = set(dropoffs), point, 0
    stops, legs, times = [], [], []
    for sequence, stop in enumerate(stop_order, 1):
        seconds, meters = COSTS[origin, stop]
        elapsed += seconds
        alight = sorted(p for p in riding if dropoffs[p] == stop)
        legs.append(
            {
                "from": origin,
                "to": stop,
                "distance_m": meters,
                "duration_seconds": seconds,
                "on_board": sorted(riding),
            }
        )
        stops.append(
            {
                "sequence": sequence,
                "stop_id": stop,
                "alight": alight,
                "eta": after(pickup_at, elapsed),
            }
        )
        solo = COSTS[point, stop][0]
        times += [
            {
                "participant_id": p,
                "solo_seconds": solo,
                "pooled_seconds": elapsed,
                "detour_seconds": max(0, elapsed - solo),
            }
            for p in alight
        ]
        riding -= set(alight)
        origin = stop
    return {
        "candidate_id": candidate_id,
        "route_plan_id": f"R-{candidate_id}",
        "route_plan_version": 1,
        "calls": [{"call_id": c, "version": 1, "party_route_version": 1} for c in pair],
        "zone_id": POINT_ZONES[point],
        "pickup_point_id": point,
        "boarding_window": {"from": pickup_at, "until": at("13:16:00")},
        "seat_count": len(dropoffs),
        "route_plan": {
            "pickup_at": pickup_at,
            "stops": stops,
            "legs": legs,
            "passenger_times": times,
        },
    }


def make_vehicle(vehicle_id, point="POINT-01", seats=3, eta="13:14:40"):
    return {
        "vehicle_id": vehicle_id,
        "pickup_point_id": point,
        "free_seats": seats,
        "taxi_type": "MEDIUM",
        "eligible": True,
        "eta": at(eta),
        "refused_calls": [],
    }


def make_bay(bay_id, point="POINT-01"):
    return {
        "bay_id": bay_id,
        "pickup_point_id": point,
        "available": True,
        "free_from": PICKUP_AT,
        "free_until": at("13:16:00"),
    }


def make_inputs(calls, candidates, vehicles, bays, unevaluated=(), rejected=()):
    shared = {"contract_version": "0.1", "job_id": "J17", "route_cost_version": "MAP-2"}
    request = {
        **shared,
        "as_of": at("13:04:00"),
        "deadline": at("13:04:05"),
        "excluded_combinations": [],
        "max_candidates_per_bucket": 9,
        "calls": [call for call, _ in calls],
        "party_snapshots": [party for _, party in calls],
        "route_costs": [
            {"from": a, "to": b, "duration_seconds": s, "distance_m": m}
            for (a, b), (s, m) in COSTS.items()
        ],
    }
    result = {
        **shared,
        "computed_at": at("13:04:01"),
        "candidates": candidates,
        "rejected": [{"call_ids": list(p), "reason": r} for p, r in rejected],
        "unevaluated": [
            {"call_ids": list(p), "reason": "DEADLINE_EXCEEDED"} for p in unevaluated
        ],
    }
    state = {
        "job_id": "J17",
        "now": at("13:04:02"),
        "route_cost_version": "MAP-2",
        "required_stop_seconds": 60,
        "vehicles": vehicles,
        "bays": bays,
        "latest_calls": [
            {
                **{
                    key: call[key]
                    for key in (
                        "call_id",
                        "version",
                        "party_route_version",
                        "wait_limit_at",
                    )
                },
                "status": "REQUESTED",
            }
            for call, _ in calls
        ],
        "request": request,
    }
    return result, state


def normal():
    """2명 + 1명, 한 지점. V3은 빠르지만 2석이다."""
    calls = [
        make_call("C-1042", ["STOP-1", "STOP-2"]),
        make_call("C-1043", ["STOP-3"], "13:03:21", "13:18:21"),
    ]
    k7 = make_candidate(
        calls, "K7", ("C-1042", "C-1043"), "POINT-01", ["STOP-1", "STOP-2", "STOP-3"]
    )
    return make_inputs(
        calls,
        [k7],
        [
            make_vehicle("V1"),
            make_vehicle("V2", "POINT-02"),
            make_vehicle("V3", seats=2, eta="13:13:50"),
        ],
        [make_bay("B-3"), make_bay("A-2", "POINT-02")],
    )


def overlap():
    """C-1042가 두 후보에 들어간다. K8의 우회가 더 짧다."""
    calls = [
        make_call("C-1042", ["STOP-1", "STOP-2"], points=("POINT-01", "POINT-02")),
        make_call("C-1043", ["STOP-3"], "13:03:21", "13:18:21"),
        make_call("C-1044", ["STOP-1"], "13:03:21", "13:18:21", ("POINT-02",)),
    ]
    candidates = [
        make_candidate(
            calls,
            "K7",
            ("C-1042", "C-1043"),
            "POINT-01",
            ["STOP-1", "STOP-2", "STOP-3"],
        ),
        make_candidate(
            calls, "K8", ("C-1042", "C-1044"), "POINT-02", ["STOP-1", "STOP-2"]
        ),
    ]
    return make_inputs(
        calls,
        candidates,
        [make_vehicle("V1"), make_vehicle("V2", "POINT-02", eta="13:14:50")],
        [make_bay("B-3"), make_bay("A-2", "POINT-02")],
        rejected=[(("C-1043", "C-1044"), "NO_COMMON_POINT")],
    )


def reuse_people(result, state, same_party):
    """C-1042를 C-1045로 복제해 K8만 옮긴다. 두 후보에 같은 사람이 남는다."""
    request = state["request"]
    for rows in (request["calls"], state["latest_calls"]):
        copied = {**copy.deepcopy(by_id(rows, "call_id", "C-1042"))}
        copied["call_id"] = "C-1045"
        if not same_party and "party_id" in copied:
            party = by_id(request["party_snapshots"], "party_id", copied["party_id"])
            copied["party_id"] = "PA-4"
            request["party_snapshots"].append(
                {**copy.deepcopy(party), "party_id": "PA-4"}
            )
        rows.append(copied)
    k8 = by_id(result["candidates"], "candidate_id", "K8")
    by_id(k8["calls"], "call_id", "C-1042")["call_id"] = "C-1045"


def two_points():
    """같은 두 호출이 두 지점에서 모두 가능하다."""
    both = ("POINT-01", "POINT-02")
    calls = [
        make_call("C-1042", ["STOP-1", "STOP-2"], points=both),
        make_call("C-1043", ["STOP-3"], "13:03:21", "13:18:21", both),
    ]
    order = ["STOP-1", "STOP-2", "STOP-3"]
    pair = ("C-1042", "C-1043")
    return make_inputs(
        calls,
        [
            make_candidate(calls, "K7", pair, "POINT-01", order),
            make_candidate(calls, "K9", pair, "POINT-02", order),
        ],
        [make_vehicle("V1"), make_vehicle("V2", "POINT-02")],
        [make_bay("B-3"), make_bay("A-2", "POINT-02")],
    )


def partial():
    """C-1042+C-1043은 완료, C-1042+C-1044는 미평가."""
    result, state = overlap()
    result["candidates"].pop()
    result["unevaluated"] = [
        {"call_ids": ["C-1042", "C-1044"], "reason": "DEADLINE_EXCEEDED"}
    ]
    return result, state


def by_id(rows, key, value):
    return next(row for row in rows if row[key] == value)


def reasons(result, state):
    return [d.reason for d in evaluate_selection(result, state).diagnostics]


class SelectionCase(unittest.TestCase):
    def assert_selected(self, inputs, *rows):
        action = "PREPARE_PROPOSAL"
        self.assertEqual(
            select(*inputs),
            {
                "job_id": "J17",
                "action": action,
                "selected": [
                    dict(zip(("candidate_id", "vehicle_id", "bay_id"), row))
                    for row in rows
                ],
            },
        )

    def assert_empty(self, inputs, action, reason=None):
        self.assertEqual(
            select(*inputs), {"job_id": "J17", "action": action, "selected": []}
        )
        if reason:
            self.assertIn(reason, reasons(*inputs))


class ActionTest(SelectionCase):
    def test_normal_selects_only_seated_vehicle(self):
        inputs = normal()
        self.assert_selected(inputs, ("K7", "V1", "B-3"))
        seats = [
            d
            for d in evaluate_selection(*inputs).diagnostics
            if d.reason == "INSUFFICIENT_SEATS"
        ]
        self.assertEqual(
            [
                (
                    d.target_id,
                    d.details["vehicle_id"],
                    d.details["required"],
                    d.details["actual"],
                )
                for d in seats
            ],
            [("K7", "V3", 3, 2)],
        )

    def test_overlap_prefers_shorter_detour(self):
        inputs = overlap()
        self.assert_selected(inputs, ("K8", "V2", "A-2"))
        self.assertIn("CALL_CONFLICT", reasons(*inputs))

    def test_two_points_uses_the_open_one(self):
        for closed, row in (("A-2", ("K7", "V1", "B-3")), ("B-3", ("K9", "V2", "A-2"))):
            with self.subTest(closed=closed):
                result, state = two_points()
                by_id(state["bays"], "bay_id", closed)["available"] = False
                self.assert_selected((result, state), row)

    def test_two_points_both_open_counts_demand_once(self):
        self.assert_selected(two_points(), ("K7", "V1", "B-3"))

    def test_two_points_both_closed(self):
        result, state = two_points()
        for bay in state["bays"]:
            bay["available"] = False
        self.assert_empty((result, state), "RESELECT_RESOURCE", "NO_FREE_BAY")

    def test_unevaluated_only_retries(self):
        result, state = normal()
        result["candidates"] = []
        result["unevaluated"] = [
            {"call_ids": ["C-1042", "C-1043"], "reason": "DEADLINE_EXCEEDED"}
        ]
        self.assert_empty((result, state), "RETRY_MATCH")

    def test_excluded_unevaluated_pair_waits(self):
        result, state = partial()
        result["candidates"] = []
        state["request"]["excluded_combinations"] = [["C-1044", "C-1042"]]
        self.assert_empty((result, state), "WAIT_NEXT_BATCH", "EXCLUDED_COMBINATION")

    def test_rejected_reason_is_kept(self):
        result, state = normal()
        result["candidates"] = []
        result["rejected"] = [
            {"call_ids": ["C-1042", "C-1043"], "reason": "DETOUR_LIMIT"}
        ]
        self.assert_empty((result, state), "WAIT_NEXT_BATCH", "DETOUR_LIMIT")

    def test_match_result_diagnostics_follow_pair_ids(self):
        """탈락과 미평가를 나누지 않고 호출 쌍의 ID순으로 남긴다."""
        for is_swapped in (False, True):
            with self.subTest(is_swapped=is_swapped):
                result, state = partial()
                if is_swapped:
                    rejected, unevaluated = result["rejected"], result["unevaluated"]
                    result["rejected"], result["unevaluated"] = unevaluated, rejected
                logged = [
                    d.target_id
                    for d in evaluate_selection(result, state).diagnostics
                    if d.stage == "MATCH_RESULT"
                ]
                self.assertEqual(logged, ["C-1042+C-1044", "C-1043+C-1044"])

    def test_empty_result_waits(self):
        result, state = normal()
        result["candidates"] = []
        self.assert_empty((result, state), "WAIT_NEXT_BATCH")

    def test_partial_follow_up_actions(self):
        self.assert_selected(partial(), ("K7", "V1", "B-3"))
        result, state = partial()
        by_id(state["bays"], "bay_id", "B-3")["available"] = False
        self.assert_empty((result, state), "RESELECT_RESOURCE")
        for call_id, action in (
            ("C-1043", "RETRY_MATCH"),
            ("C-1042", "WAIT_NEXT_BATCH"),
        ):
            with self.subTest(canceled=call_id):
                result, state = partial()
                by_id(state["latest_calls"], "call_id", call_id)["status"] = "CANCELED"
                self.assert_empty((result, state), action, "CALL_NOT_REQUESTED")


class WholeResultTest(SelectionCase):
    def test_receive_deadline_is_exclusive(self):
        result, state = normal()
        state["now"] = at("13:04:04")
        self.assert_selected((result, state), ("K7", "V1", "B-3"))
        state["now"] = at("13:04:05")
        self.assert_empty((result, state), "DROP_RESULT", "LATE_RESULT")

    def test_time_order(self):
        for computed in ("13:03:59", "13:04:03"):
            with self.subTest(computed=computed):
                result, state = normal()
                result["computed_at"] = at(computed)
                self.assert_empty((result, state), "DROP_RESULT", "INVALID_TIME")

    def test_missing_request(self):
        for value in ("absent", None):
            result, state = normal()
            del state["request"]
            if value is None:
                state["request"] = None
            self.assert_empty((result, state), "DROP_RESULT", "MISSING_REQUEST")

    def test_mismatched_job_contract_and_cost(self):
        for key, value, reason in (
            ("contract_version", "0.2", "CONTRACT_MISMATCH"),
            ("job_id", "J99", "JOB_MISMATCH"),
            ("route_cost_version", "MAP-1", "STALE_COST"),
        ):
            for target in ("result", "request"):
                with self.subTest(key=key, target=target):
                    result, state = normal()
                    owner = result if target == "result" else state["request"]
                    owner[key] = value
                    self.assert_empty((result, state), "DROP_RESULT", reason)

    def test_current_cost_changed(self):
        result, state = normal()
        state["route_cost_version"] = "MAP-4"
        self.assert_empty((result, state), "DROP_RESULT", "STALE_COST")

    def test_unidentifiable_job_is_an_error(self):
        result, state = normal()
        for broken in (None, [], {}, {**state, "job_id": " "}, {**state, "job_id": 17}):
            with (
                self.subTest(broken=type(broken)),
                self.assertRaises(SelectionInputError),
            ):
                select(result, broken)

    def test_structure_errors_drop_everything(self):
        def edit(path, value):
            def apply(result, state):
                target = {"result": result, "state": state}
                for step in path[:-1]:
                    target = target[step]
                target[path[-1]] = value

            return apply

        def duplicate(*path):
            def apply(result, state):
                target = {"result": result, "state": state}
                for step in path:
                    target = target[step]
                target.append(copy.deepcopy(target[0]))

            return apply

        def duplicate_route(result, state):
            extra = copy.deepcopy(result["candidates"][0])
            extra["candidate_id"] = "K8"
            result["candidates"].append(extra)

        def missing_rejected(result, state):
            del result["rejected"]

        def remove(*path):
            def apply(result, state):
                target = {"result": result, "state": state}
                for step in path[:-1]:
                    target = target[step]
                del target[path[-1]]

            return apply

        k7 = ("result", "candidates", 0)
        party = ("state", "request", "party_snapshots", 0)
        person = (*party, "participants", 0)
        cases = {
            "seat_bool": edit((*k7, "seat_count"), True),
            "seat_zero": edit((*k7, "seat_count"), 0),
            "version_text": edit((*k7, "calls", 0, "version"), "1"),
            "blank_id": edit((*k7, "candidate_id"), " "),
            "list_id": edit((*k7, "pickup_point_id"), []),
            "bad_time": edit(("state", "now"), "2026-12-24T22:04:02+09:00"),
            "no_such_day": edit(("state", "now"), "2026-02-30T13:04:02Z"),
            "stop_zero": edit(("state", "required_stop_seconds"), 0),
            "seats_negative": edit(("state", "vehicles", 0, "free_seats"), -1),
            "eligible_int": edit(("state", "vehicles", 0, "eligible"), 1),
            "bays_object": edit(("state", "bays"), {}),
            "request_list": edit(("state", "request"), []),
            "excluded_single": edit(
                ("state", "request", "excluded_combinations"), [["C-1042"]]
            ),
            "excluded_triple": edit(
                ("state", "request", "excluded_combinations"),
                [["C-1042", "C-1043", "C-1044"]],
            ),
            "missing_rejected": missing_rejected,
            "same_candidate": duplicate("result", "candidates"),
            "same_route": duplicate_route,
            "same_ref": duplicate("result", "candidates", 0, "calls"),
            "same_latest": duplicate("state", "latest_calls"),
            "same_vehicle": duplicate("state", "vehicles"),
            "same_bay": duplicate("state", "bays"),
            "same_call": duplicate("state", "request", "calls"),
            "same_cost": duplicate("state", "request", "route_costs"),
            "wait_limit_text": edit((*party, "wait_limit_seconds"), "900"),
            "wait_limit_bool": edit((*party, "wait_limit_seconds"), True),
            "wait_limit_negative": edit((*party, "wait_limit_seconds"), -1),
            "missing_wait_limit": remove(*party, "wait_limit_seconds"),
            "invite_text": edit((*person, "invite_seq"), "0"),
            "invite_bool": edit((*person, "invite_seq"), False),
            "invite_negative": edit((*person, "invite_seq"), -1),
            "missing_invite": remove(*person, "invite_seq"),
        }
        for name, break_input in cases.items():
            with self.subTest(name):
                result, state = normal()
                break_input(result, state)
                self.assert_empty((result, state), "DROP_RESULT", "INVALID_INPUT")
        self.assert_empty((None, normal()[1]), "DROP_RESULT", "INVALID_INPUT")

    def test_unknown_result_keys_drop_everything(self):
        """A의 응답은 검사기처럼 어느 깊이에서도 추가 필드를 받지 않는다."""
        plan = ("candidates", 0, "route_plan")
        for path, key, value in (
            ((), "vehicle_id", "V3"),
            (("candidates", 0), "vehicle_id", "V3"),
            (("candidates", 0), "bay_id", "A-2"),
            (("candidates", 0, "calls", 0), "party_id", "PA-1"),
            (("candidates", 0, "boarding_window"), "note", ""),
            (plan, "score", 1),
            ((*plan, "stops", 0), "note", ""),
            ((*plan, "legs", 0), "note", ""),
            ((*plan, "passenger_times", 0), "note", ""),
            (("rejected", 0), "note", ""),
        ):
            with self.subTest(path=path, key=key):
                result, state = overlap()
                target = result
                for step in path:
                    target = target[step]
                target[key] = value
                self.assert_empty((result, state), "DROP_RESULT", "INVALID_INPUT")

    def test_file_link_in_state_is_allowed(self):
        result, state = normal()
        state["match_case"] = "normal"
        self.assert_selected((result, state), ("K7", "V1", "B-3"))

    def test_one_party_cannot_have_two_calls(self):
        result, state = overlap()
        reuse_people(result, state, same_party=True)
        self.assert_empty((result, state), "DROP_RESULT", "INVALID_INPUT")

    def test_contradictory_result_references(self):
        def unknown_call(result, state):
            result["candidates"][0]["calls"][1]["call_id"] = "C-9999"

        def other_version(result, state):
            result["candidates"][0]["calls"][1]["version"] = 2

        def other_route_version(result, state):
            result["candidates"][0]["calls"][1]["party_route_version"] = 2

        def one_call(result, state):
            result["candidates"][0]["calls"].pop()

        def missing_party(result, state):
            state["request"]["party_snapshots"].pop()

        def also_rejected(result, state):
            result["rejected"].append(
                {"call_ids": ["C-1043", "C-1042"], "reason": "DETOUR_LIMIT"}
            )

        def also_unevaluated(result, state):
            result["unevaluated"].append(
                {"call_ids": ["C-1043", "C-1042"], "reason": "DEADLINE_EXCEEDED"}
            )

        def unknown_rejected(result, state):
            result["rejected"].append(
                {"call_ids": ["C-1", "C-1042"], "reason": "DETOUR_LIMIT"}
            )

        def same_pair_and_point(result, state):
            extra = copy.deepcopy(result["candidates"][0])
            extra.update(candidate_id="K8", route_plan_id="R8")
            extra["calls"].reverse()
            result["candidates"].append(extra)

        for break_input in (
            unknown_call,
            other_version,
            other_route_version,
            one_call,
            missing_party,
            also_rejected,
            also_unevaluated,
            unknown_rejected,
            same_pair_and_point,
        ):
            with self.subTest(break_input.__name__):
                result, state = normal()
                break_input(result, state)
                self.assert_empty((result, state), "DROP_RESULT", "INVALID_RESULT")

    def test_bucket_limit(self):
        result, state = contest()
        state["request"]["max_candidates_per_bucket"] = 1
        self.assert_empty((result, state), "DROP_RESULT", "INVALID_RESULT")


class CandidateTest(SelectionCase):
    def check(self, change, reason, action="WAIT_NEXT_BATCH"):
        result, state = normal()
        change(result, state)
        self.assert_empty((result, state), action, reason)

    def test_latest_call_changes(self):
        def latest(**values):
            def apply(result, state):
                state["latest_calls"][1].update(values)

            return apply

        for change, reason in (
            (lambda r, s: s["latest_calls"].pop(), "CALL_MISSING"),
            (latest(status="CANCELED", version=2), "CALL_NOT_REQUESTED"),
            (latest(version=2), "CALL_CHANGED"),
            (latest(party_route_version=2), "PARTY_CHANGED"),
            (latest(wait_limit_at=at("13:04:02")), "WAIT_EXPIRED"),
        ):
            with self.subTest(reason):
                self.check(change, reason)

    def test_request_wait_limit_is_not_extended(self):
        def change(result, state):
            state["request"]["calls"][0]["wait_limit_at"] = at("13:04:02")

        self.check(change, "WAIT_EXPIRED")

    def test_wait_limit_may_precede_pickup(self):
        result, state = normal()
        for call in state["latest_calls"]:
            call["wait_limit_at"] = at("13:04:03")
        self.assert_selected((result, state), ("K7", "V1", "B-3"))

    def test_request_snapshot_is_inconsistent(self):
        def change(result, state):
            state["request"]["party_snapshots"][0]["route_version"] = 2

        self.check(change, "PARTY_CHANGED")

    def test_party_not_ready(self):
        def change(result, state):
            state["request"]["party_snapshots"][0]["ready_at"] = at("13:04:01")

        self.check(change, "NOT_READY")

    def test_canceled_call_keeps_other_pair(self):
        for call_id, row in (
            ("C-1043", ("K8", "V2", "A-2")),
            ("C-1044", ("K7", "V1", "B-3")),
        ):
            for values in ({"version": 2, "status": "CANCELED"}, {"version": 2}):
                with self.subTest(call_id=call_id, **values):
                    result, state = overlap()
                    by_id(state["latest_calls"], "call_id", call_id).update(values)
                    self.assert_selected((result, state), row)

    def test_excluded_pair_in_either_order(self):
        for pair in (["C-1042", "C-1043"], ["C-1043", "C-1042"]):
            self.check(
                lambda r, s, p=pair: s["request"].update(excluded_combinations=[p]),
                "EXCLUDED_COMBINATION",
            )

    def test_party_conditions(self):
        for key, value in (
            ("mode", "SOLO"),
            ("taxi_type", "LARGE"),
            ("gender_rule", "ANY"),
            ("eligible", False),
            ("pool_consent", False),
            ("matching_group", "G2"),
        ):
            with self.subTest(key):
                result, state = normal()
                party = state["request"]["party_snapshots"][1]
                owner = party if key in party else party["participants"][0]
                owner[key] = value
                self.assert_empty(
                    (result, state), "WAIT_NEXT_BATCH", "PARTY_INELIGIBLE"
                )

    def test_seat_conditions(self):
        def parties(state):
            return state["request"]["party_snapshots"]

        def same_person(result, state):
            person = parties(state)[0]["participants"][0]
            parties(state)[1]["participants"] = [copy.deepcopy(person)]
            parties(state)[1]["rep_id"] = person["participant_id"]

        for name, change in (
            ("headcount", lambda r, s: parties(s)[0].update(headcount=1)),
            ("max_size", lambda r, s: parties(s)[1].update(max_size=2)),
            ("claimed", lambda r, s: r["candidates"][0].update(seat_count=2)),
            ("rep", lambda r, s: parties(s)[1].update(rep_id="P9")),
            ("same_person", same_person),
        ):
            with self.subTest(name):
                self.check(change, "SEAT_COUNT_INVALID")

    def test_four_people_do_not_fit(self):
        calls = [
            make_call("C-1", ["STOP-1", "STOP-1"]),
            make_call("C-2", ["STOP-1", "STOP-1"]),
        ]
        for _, party in calls:
            party["max_size"] = 4
        candidate = make_candidate(calls, "K1", ("C-1", "C-2"), "POINT-01", ["STOP-1"])
        self.assert_empty(
            make_inputs(
                calls, [candidate], [make_vehicle("V1", seats=4)], [make_bay("B-1")]
            ),
            "WAIT_NEXT_BATCH",
            "SEAT_COUNT_INVALID",
        )

    def test_common_point_and_pickup(self):
        def point(state, call=1):
            return state["request"]["calls"][call]["pickup_candidates"][0]

        def touching(result, state):
            point(state, 0)["boarding_window"] = {
                "from": at("13:14:00"),
                "until": PICKUP_AT,
            }

        def shifted_pickup(result, state):
            result["candidates"][0]["route_plan"]["pickup_at"] = at("13:15:01")

        def shifted_window(result, state):
            result["candidates"][0]["boarding_window"]["until"] = at("13:15:59")

        for name, change, reason in (
            (
                "point",
                lambda r, s: point(s).update(pickup_point_id="POINT-02"),
                "NO_COMMON_POINT",
            ),
            ("zone", lambda r, s: point(s).update(zone_id="A"), "NO_COMMON_POINT"),
            ("walk", lambda r, s: point(s).update(walk_seconds=481), "WALK_LIMIT"),
            ("touching", touching, "NO_COMMON_WINDOW"),
            ("pickup", shifted_pickup, "PICKUP_INVALID"),
            ("window", shifted_window, "PICKUP_INVALID"),
        ):
            with self.subTest(name):
                self.check(change, reason)

    def test_walk_limit_is_inclusive(self):
        result, state = normal()
        point = state["request"]["calls"][0]["pickup_candidates"][0]
        point["walk_seconds"] = 480
        self.assert_selected((result, state), ("K7", "V1", "B-3"))

    def test_pickup_must_be_in_the_future(self):
        result, state = normal()
        state["request"]["deadline"] = at("13:16:00")
        state["now"] = PICKUP_AT
        self.assert_empty((result, state), "WAIT_NEXT_BATCH", "PICKUP_INVALID")

    def test_route_must_match_costs_and_people(self):
        def plan(result):
            return result["candidates"][0]["route_plan"]

        def reverse_cost(result, state):
            leg = plan(result)["legs"][1]
            leg["duration_seconds"], leg["distance_m"] = COSTS["STOP-2", "STOP-1"]

        def no_cost(result, state):
            state["request"]["route_costs"] = [
                row
                for row in state["request"]["route_costs"]
                if (row["from"], row["to"]) != ("STOP-1", "STOP-2")
            ]

        def repeated_time(result, state):
            times = plan(result)["passenger_times"]
            times.append(dict(times[0]))

        for name, change in (
            ("alight", lambda r, s: plan(r)["stops"][2].update(alight=[])),
            ("on_board", lambda r, s: plan(r)["legs"][1]["on_board"].pop()),
            ("sequence", lambda r, s: plan(r)["stops"][1].update(sequence=3)),
            ("eta", lambda r, s: plan(r)["stops"][1].update(eta=at("13:41:01"))),
            (
                "detour",
                lambda r, s: plan(r)["passenger_times"][2].update(detour_seconds=0),
            ),
            ("missing_stop", lambda r, s: plan(r)["stops"].pop()),
            ("no_route", lambda r, s: plan(r).update(stops=[], legs=[])),
            ("missing_time", lambda r, s: plan(r)["passenger_times"].pop()),
            ("repeated_time", repeated_time),
            ("reverse_cost", reverse_cost),
            ("no_cost", no_cost),
        ):
            with self.subTest(name):
                self.check(change, "ROUTE_INVALID")

    def test_uncomputable_arrival_is_an_invalid_route(self):
        # 비용표와 구간이 서로 맞아도 도착 시각을 만들 수 없는 값이다.
        def both(result, state):
            leg = result["candidates"][0]["route_plan"]["legs"][0]
            leg["duration_seconds"] = 10**18
            state["request"]["route_costs"][0]["duration_seconds"] = 10**18

        def cost_only(result, state):
            state["request"]["route_costs"][0]["duration_seconds"] = 10**18

        for change in (both, cost_only):
            with self.subTest(change.__name__):
                self.check(change, "ROUTE_INVALID")

    def test_detour_limit_is_inclusive(self):
        result, state = normal()
        party = state["request"]["party_snapshots"][1]
        party["detour_limit_seconds"] = 120
        self.assert_selected((result, state), ("K7", "V1", "B-3"))
        party["detour_limit_seconds"] = 119
        self.assert_empty((result, state), "WAIT_NEXT_BATCH", "DETOUR_LIMIT")

    def test_invalid_candidate_keeps_valid_one(self):
        result, state = overlap()
        result["candidates"][1]["route_plan"]["stops"][0]["alight"].pop()
        self.assert_selected((result, state), ("K7", "V1", "B-3"))


class ResourceTest(SelectionCase):
    def test_vehicle_boundaries(self):
        for values, reason in (
            ({"eta": PICKUP_AT}, None),
            ({"eta": at("13:15:01")}, "ETA_LATE"),
            ({"free_seats": 2}, "INSUFFICIENT_SEATS"),
            ({"eligible": False}, "VEHICLE_INELIGIBLE"),
            ({"taxi_type": "LARGE"}, "VEHICLE_INELIGIBLE"),
            ({"pickup_point_id": "POINT-02"}, "POINT_MISMATCH"),
            ({"refused_calls": ["C-1042"]}, "DRIVER_REFUSED"),
            ({"refused_calls": ["C-other"]}, None),  # 다른 승객을 거절한 기사는 이 조합을 맡을 수 있다
        ):
            with self.subTest(**values):
                result, state = normal()
                state["vehicles"] = [{**state["vehicles"][0], **values}]
                if reason is None:
                    self.assert_selected((result, state), ("K7", "V1", "B-3"))
                else:
                    self.assert_empty((result, state), "RESELECT_RESOURCE", reason)
                    self.assertIn("NO_ELIGIBLE_VEHICLE", reasons(result, state))

    def test_bay_boundaries(self):
        for values, reason in (
            ({"free_until": at("13:16:00")}, None),
            ({"free_until": at("13:15:59")}, "BAY_WINDOW_SHORT"),
            (
                {"free_from": at("13:15:01"), "free_until": at("13:20:00")},
                "BAY_WINDOW_SHORT",
            ),
            ({"available": False}, "BAY_UNAVAILABLE"),
            ({"pickup_point_id": "POINT-02"}, "POINT_MISMATCH"),
        ):
            with self.subTest(**values):
                result, state = normal()
                state["bays"] = [{**state["bays"][0], **values}]
                if reason is None:
                    self.assert_selected((result, state), ("K7", "V1", "B-3"))
                else:
                    self.assert_empty((result, state), "RESELECT_RESOURCE", reason)
                    self.assertIn("NO_FREE_BAY", reasons(result, state))

    def test_uncomputable_stop_has_no_bay(self):
        for seconds in (10**12, 10**18):
            with self.subTest(seconds=seconds):
                result, state = normal()
                state["required_stop_seconds"] = seconds
                self.assert_empty(
                    (result, state), "RESELECT_RESOURCE", "BAY_WINDOW_SHORT"
                )

    def test_vehicle_and_bay_ties(self):
        result, state = normal()
        state["vehicles"] += [make_vehicle("V0"), make_vehicle("V9", eta="13:14:39")]
        state["bays"].append(make_bay("B-1"))
        self.assert_selected((result, state), ("K7", "V9", "B-1"))
        state["vehicles"].pop()
        self.assert_selected((result, state), ("K7", "V0", "B-1"))


def contest(
    sizes=(1, 1, 1, 1),
    requested=("13:03:10",) * 4,
    wait_limits=("13:18:00",) * 4,
    orders=("23", "23"),
    pickups=(PICKUP_AT, PICKUP_AT),
):
    """겹치지 않는 두 쌍 KA(C-1·C-2), KB(C-3·C-4)가 한 대와 한 칸을 다툰다."""
    stops = ("STOP-2", "STOP-3") * 2
    calls = [
        make_call(
            f"C-{n + 1}",
            [stops[n]] * sizes[n],
            requested[n],
            wait_limits[n],
            pickup_at=pickups[n // 2],
        )
        for n in range(4)
    ]
    candidates = [
        make_candidate(
            calls,
            name,
            pair,
            "POINT-01",
            [f"STOP-{digit}" for digit in order],
            pickup_at,
        )
        for name, pair, order, pickup_at in (
            ("KA", ("C-1", "C-2"), orders[0], pickups[0]),
            ("KB", ("C-3", "C-4"), orders[1], pickups[1]),
        )
    ]
    return make_inputs(calls, candidates, [make_vehicle("V1")], [make_bay("B-1")])


class RankingTest(SelectionCase):
    def test_each_criterion_beats_the_following_ones(self):
        early, late = "13:17:00", "13:18:00"
        cases = {
            "seats": contest(sizes=(1, 1, 2, 1), wait_limits=(early, late, late, late)),
            "deadline": contest(
                wait_limits=(late, late, late, early), orders=("23", "32")
            ),
            "detour": contest(
                requested=("13:03:20",) * 2 + ("13:03:10",) * 2, orders=("32", "23")
            ),
            "total_wait": contest(
                requested=("13:03:00", "13:03:10", "13:03:05", "13:03:06")
            ),
            "requested": contest(
                requested=("13:03:03", "13:03:07", "13:03:08", "13:03:02")
            ),
        }
        for name, inputs in cases.items():
            with self.subTest(name):
                self.assert_selected(inputs, ("KB", "V1", "B-1"))
                self.assertIn("VEHICLE_CONFLICT", reasons(*inputs))

    def test_full_tie_uses_call_ids_not_candidate_ids(self):
        result, state = contest()
        self.assert_selected((result, state), ("KA", "V1", "B-1"))
        result["candidates"][0]["candidate_id"] = "ZZ"
        self.assert_selected((result, state), ("ZZ", "V1", "B-1"))

    def test_latest_wait_limit_is_used_when_earlier(self):
        result, state = contest()
        state["latest_calls"][3]["wait_limit_at"] = at("13:17:00")
        self.assert_selected((result, state), ("KB", "V1", "B-1"))

    def test_bay_shortage_is_reported(self):
        result, state = contest()
        state["vehicles"].append(make_vehicle("V2"))
        self.assert_selected((result, state), ("KA", "V1", "B-1"))
        self.assertIn("BAY_CONFLICT", reasons(result, state))

    def test_output_follows_rank(self):
        result, state = contest(sizes=(1, 1, 2, 1))
        state["vehicles"].append(make_vehicle("V2"))
        state["bays"].append(make_bay("B-2"))
        self.assert_selected((result, state), ("KB", "V1", "B-1"), ("KA", "V2", "B-2"))

    def test_leaves_the_only_resource_for_a_later_pair(self):
        # KA가 마감에서 앞서고 승차는 30초 늦다. KA에는 V1·V2와 B-1·B-2가 모두
        # 맞고 V1과 B-1이 더 앞서지만, KB에는 V1과 B-1만 맞는다.
        early, late = "13:17:00", "13:18:00"
        result, state = contest(
            wait_limits=(early, early, late, late),
            pickups=(at("13:15:30"), PICKUP_AT),
        )
        state["vehicles"] = [
            make_vehicle("V1", eta="13:14:00"),
            make_vehicle("V2", eta="13:15:20"),
        ]
        state["bays"] = [
            {**make_bay("B-1"), "free_until": at("13:17:00")},
            {
                **make_bay("B-2"),
                "free_from": at("13:15:30"),
                "free_until": at("13:17:00"),
            },
        ]
        self.assert_selected((result, state), ("KA", "V2", "B-2"), ("KB", "V1", "B-1"))

    def test_three_pairs_are_selected_together(self):
        calls = [make_call(f"C-{n}", ["STOP-1"]) for n in range(1, 7)]
        candidates = [
            make_candidate(
                calls, f"K{n}", (f"C-{n}", f"C-{n + 1}"), "POINT-01", ["STOP-1"]
            )
            for n in (1, 3, 5)
        ]
        inputs = make_inputs(
            calls,
            candidates,
            [make_vehicle(f"V{n}") for n in (1, 2, 3)],
            [make_bay(f"B-{n}") for n in (1, 2, 3)],
        )
        self.assert_selected(
            inputs, ("K1", "V1", "B-1"), ("K3", "V2", "B-2"), ("K5", "V3", "B-3")
        )

    def test_five_people_beat_the_best_single_pair(self):
        calls = [
            make_call("X", ["STOP-1", "STOP-1"], detour_limit=2000),
            make_call("Y", ["STOP-1"], detour_limit=2000),
            make_call("Z", ["STOP-3"], detour_limit=2000),
            make_call("W", ["STOP-2"], detour_limit=2000),
        ]
        candidates = [
            make_candidate(calls, "XY", ("X", "Y"), "POINT-01", ["STOP-1"]),
            make_candidate(calls, "XZ", ("X", "Z"), "POINT-01", ["STOP-3", "STOP-1"]),
            make_candidate(calls, "YW", ("Y", "W"), "POINT-01", ["STOP-2", "STOP-1"]),
        ]
        # 2석 차량이 더 빨리 온다. 3명인 XZ는 3석 차량을 받아야 한다.
        inputs = make_inputs(
            calls,
            candidates,
            [make_vehicle("V2", seats=2, eta="13:10:00"), make_vehicle("V3")],
            [make_bay("B-1"), make_bay("B-2")],
        )
        self.assert_selected(inputs, ("XZ", "V3", "B-1"), ("YW", "V2", "B-2"))


class ReproducibilityTest(SelectionCase):
    def test_input_is_not_changed_and_repeat_is_equal(self):
        for build in (normal, overlap, two_points, partial, contest):
            with self.subTest(build.__name__):
                inputs = build()
                before = copy.deepcopy(inputs)
                first = evaluate_selection(*inputs)
                self.assertEqual(evaluate_selection(*inputs), first)
                self.assertEqual(inputs, before)

    def test_same_person_is_not_selected_twice(self):
        result, state = overlap()
        reuse_people(result, state, same_party=False)
        self.assert_selected((result, state), ("K8", "V2", "A-2"))
        self.assertIn("PARTICIPANT_CONFLICT", reasons(result, state))
        # K8의 칸이 막히면 남은 후보를 쓴다.
        by_id(state["bays"], "bay_id", "A-2")["available"] = False
        self.assert_selected((result, state), ("K7", "V1", "B-3"))

    def test_shared_person_does_not_block_unrelated_pair(self):
        result, state = overlap()
        reuse_people(result, state, same_party=False)
        others = [make_call(name, ["STOP-1"]) for name in ("C-1", "C-2")]
        request = state["request"]
        for call, party in others:
            request["calls"].append(call)
            request["party_snapshots"].append(party)
            latest = {**state["latest_calls"][0], "call_id": call["call_id"]}
            state["latest_calls"].append(latest)
        result["candidates"].append(
            make_candidate(others, "K1", ("C-1", "C-2"), "POINT-01", ["STOP-1"])
        )
        self.assert_selected((result, state), ("K8", "V2", "A-2"), ("K1", "V1", "B-3"))

    def test_pair_sharing_a_person_is_not_retried(self):
        result, state = overlap()
        reuse_people(result, state, same_party=False)
        result["candidates"] = []
        result["unevaluated"] = [
            {"call_ids": ["C-1045", "C-1042"], "reason": "DEADLINE_EXCEEDED"}
        ]
        self.assert_empty((result, state), "WAIT_NEXT_BATCH", "SEAT_COUNT_INVALID")
        result["unevaluated"].append(
            {"call_ids": ["C-1045", "C-1043"], "reason": "DEADLINE_EXCEEDED"}
        )
        self.assert_empty((result, state), "RETRY_MATCH")

    def test_array_order_does_not_matter(self):
        for build in (normal, overlap, two_points, partial, contest):
            with self.subTest(build.__name__):
                expected = evaluate_selection(*build())
                result, state = build()
                request = state["request"]
                for rows in (
                    result["candidates"],
                    result["rejected"],
                    result["unevaluated"],
                    state["latest_calls"],
                    state["vehicles"],
                    state["bays"],
                    request["calls"],
                    request["party_snapshots"],
                    request["route_costs"],
                    *(c["calls"] for c in result["candidates"]),
                    *(c["pickup_candidates"] for c in request["calls"]),
                ):
                    rows.reverse()
                self.assertEqual(evaluate_selection(result, state), expected)

    def test_swapped_ids_follow_the_same_route(self):
        result, state = overlap()
        first, second = result["candidates"]
        for key in ("candidate_id", "route_plan_id"):
            first[key], second[key] = second[key], first[key]
        self.assert_selected((result, state), ("K7", "V2", "A-2"))

    def assert_both(self, inputs, *rows):
        """운영 함수와 기준 함수가 같은 배정을 고른다."""
        self.assertEqual(selected_rows(select(*inputs)), list(rows))
        self.assertEqual(exhaustive_best(*inputs), list(rows))

    def test_matches_exhaustive_search(self):
        """작은 무작위 입력을 가능한 모든 배정과 비교한다."""
        rng = random.Random(2)
        sizes = Counter()
        for number in range(400):
            inputs = self._random_inputs(rng)
            expected = exhaustive_best(*inputs)
            sizes[len(expected)] += 1
            with self.subTest(number=number):
                selection = select(*inputs)
                self.assertEqual(selected_rows(selection), expected)
                self.assertEqual(
                    selection["action"] == "PREPARE_PROPOSAL", bool(expected)
                )
        # 배정 없음, 한 조, 두 조가 모두 충분히 섞였는지 본다.
        for count in (0, 1, 2):
            self.assertGreater(sizes[count], 40, sizes)

    def test_reference_uses_the_earlier_wait_limit(self):
        for owner in ("latest", "request"):
            with self.subTest(owner):
                result, state = contest()
                rows = {
                    "latest": state["latest_calls"],
                    "request": state["request"]["calls"],
                }[owner]
                rows[3]["wait_limit_at"] = at("13:17:30")
                self.assert_both((result, state), ("KB", "V1", "B-1"))
                rows[3]["wait_limit_at"] = at("13:04:02")
                self.assert_both((result, state), ("KA", "V1", "B-1"))

    def test_reference_joins_latest_calls_by_id(self):
        """최신 상태가 어긋난 호출의 후보만 빠지고 다른 후보는 남는다."""
        ka, kb = ("KA", "V1", "B-1"), ("KB", "V1", "B-1")

        def add_unreferenced(rows):
            rows.append({**rows[0], "call_id": "C-99"})

        for name, change, expected in (
            ("unchanged", lambda rows: None, ka),
            ("missing", lambda rows: rows.pop(0), kb),
            ("unreferenced", add_unreferenced, ka),
            ("canceled", lambda rows: rows[0].update(status="CANCELED"), kb),
            ("version", lambda rows: rows[0].update(version=2), kb),
            ("route", lambda rows: rows[0].update(party_route_version=2), kb),
        ):
            with self.subTest(name):
                result, state = contest()
                change(state["latest_calls"])
                self.assert_both((result, state), expected)

    def test_reference_checks_every_resource_condition(self):
        chosen = ("K7", "V1", "B-3")
        for kind, values, is_usable in (
            ("vehicles", {"eligible": False}, False),
            ("vehicles", {"taxi_type": "LARGE"}, False),
            ("vehicles", {"free_seats": 2}, False),
            ("vehicles", {"pickup_point_id": "POINT-02"}, False),
            ("vehicles", {"eta": PICKUP_AT}, True),
            ("vehicles", {"eta": at("13:15:01")}, False),
            ("bays", {"available": False}, False),
            ("bays", {"pickup_point_id": "POINT-02"}, False),
            ("bays", {"free_from": at("13:15:01")}, False),
            ("bays", {"free_until": at("13:16:00")}, True),
            ("bays", {"free_until": at("13:15:59")}, False),
        ):
            with self.subTest(kind=kind, **values):
                result, state = normal()
                state[kind] = [{**state[kind][0], **values}]
                self.assert_both((result, state), *([chosen] if is_usable else []))

    def test_reference_checks_arrival_for_each_pickup(self):
        # V2는 KB의 승차보다 1초 늦다. KA는 15초 뒤에 타므로 V2를 쓸 수 있다.
        early, late = "13:17:00", "13:18:00"
        result, state = contest(
            wait_limits=(early, early, late, late),
            pickups=(at("13:15:15"), PICKUP_AT),
        )
        state["vehicles"] = [make_vehicle("V1"), make_vehicle("V2", eta="13:15:01")]
        state["bays"] = [
            {**make_bay(bay_id), "free_until": at("13:17:00")}
            for bay_id in ("B-1", "B-2")
        ]
        self.assert_both((result, state), ("KA", "V2", "B-1"), ("KB", "V1", "B-2"))

    def test_call_and_participant_ids_may_be_equal(self):
        """ID는 종류가 다르면 문자열이 같아도 서로 다른 대상이다."""
        inputs = json.loads(json.dumps(normal()).replace('"C-1042-P1"', '"C-1042"'))
        self.assertEqual(inputs[1]["request"]["party_snapshots"][0]["rep_id"], "C-1042")
        self.assert_both(inputs, ("K7", "V1", "B-3"))

    @staticmethod
    def _random_inputs(rng):
        points = tuple(POINT_ZONES)
        calls = [
            make_call(
                f"C-{n}",
                [
                    rng.choice(["STOP-1", "STOP-2", "STOP-3"])
                    for _ in range(rng.choice([1, 1, 2]))
                ],
                f"13:03:{rng.randint(10, 14)}",
                f"13:18:{rng.randint(10, 12)}",
                points,
                5000,
                at(f"13:15:{rng.choice(['00', '00', '15'])}"),
            )
            for n in range(5)
        ]
        pickups = {
            call["call_id"]: call["pickup_candidates"][0]["boarding_window"]["from"]
            for call, _ in calls
        }
        is_shared = rng.random() < 0.5
        if is_shared:  # 서로 다른 일행 C-0과 C-1에 같은 사람이 들어간다.
            first, second = calls[0][1], calls[1][1]
            second["rep_id"] = first["rep_id"]
            second["participants"][0]["participant_id"] = first["rep_id"]
        stops = {
            call["call_id"]: {p["dropoff_id"] for p in party["participants"]}
            for call, party in calls
        }
        size = {call["call_id"]: party["headcount"] for call, party in calls}
        options = [
            (pair, point)
            for pair in itertools.combinations(sorted(size), 2)
            for point in points
            if size[pair[0]] + size[pair[1]] <= 3
            and not (is_shared and pair == ("C-0", "C-1"))
        ]
        chosen = rng.sample(options, min(6, len(options)))
        candidates = [
            make_candidate(
                calls,
                f"K{n}",
                pair,
                point,
                rng.sample(
                    sorted(stops[pair[0]] | stops[pair[1]]),
                    len(stops[pair[0]] | stops[pair[1]]),
                ),
                max(pickups[call_id] for call_id in pair),
            )
            for n, (pair, point) in enumerate(chosen)
        ]
        # 경계의 1초 앞뒤, 부적격, 닫힌 칸을 섞는다.
        vehicles = [
            {
                **make_vehicle(
                    f"V{n}",
                    rng.choice(points),
                    rng.choice([2, 3, 3]),
                    rng.choice(
                        ["13:14:10", "13:14:11", "13:15:00", "13:15:01", "13:15:16"]
                    ),
                ),
                "eligible": rng.random() < 0.9,
                "taxi_type": rng.choice(["MEDIUM"] * 9 + ["LARGE"]),
            }
            for n in range(5)
        ]
        bays = [
            {
                **make_bay(f"B{n}", rng.choice(points)),
                "available": rng.random() < 0.9,
                "free_from": at(rng.choice(["13:14:00", "13:15:00", "13:15:01"])),
                "free_until": at(rng.choice(["13:15:59", "13:16:00", "13:17:00"])),
            }
            for n in range(5)
        ]
        result, state = make_inputs(calls, candidates, vehicles, bays)
        state["required_stop_seconds"] = rng.choice([45, 60])
        for latest in state["latest_calls"]:  # 앞당김, 늦춤, 드물게 만료
            latest["wait_limit_at"] = at(
                rng.choice(
                    ["13:17:30", "13:18:10", "13:18:11", "13:19:00"] * 4 + ["13:04:02"]
                )
            )
        latest = rng.choice(state["latest_calls"])
        change = rng.choice(["none"] * 6 + ["missing", "status", "version", "route"])
        if change == "missing":
            state["latest_calls"].remove(latest)
        elif change == "status":
            latest["status"] = "CANCELED"
        elif change == "version":
            latest["version"] += 1
        elif change == "route":
            latest["party_route_version"] += 1
        if rng.random() < 0.3:  # 원 요청에 없는 호출
            state["latest_calls"].append({**latest, "call_id": "C-99"})
        return result, state


def selected_rows(selection):
    return [
        (row["candidate_id"], row["vehicle_id"], row["bay_id"])
        for row in selection["selected"]
    ]


def exhaustive_best(result, state):
    """설계 3.2절을 그대로 옮긴 느린 기준 구현.

    호출의 최신 상태·버전·마감과 차량·칸 조건은 직접 확인한다.
    나머지는 이미 유효한 입력으로 가정한다. 입력 형식, 작업 ID·명세·비용 버전과
    수신 시각, A 결과의 참조, 일행의 버전·준비 시각·자격·인원, 제외 쌍, 공통 지점과
    승차 시각, 경로와 우회 한도가 여기에 든다. 고른 배정만 돌려주고 동작은 판정하지 않는다.
    """

    def seconds(text):
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S%z").timestamp()

    calls = {c["call_id"]: c for c in state["request"]["calls"]}
    latest_calls = {c["call_id"]: c for c in state["latest_calls"]}
    # 최신 상태가 원 요청과 맞는 호출만 남긴다. 마감은 둘 중 이른 쪽이다.
    wait_limits = {}
    for call_id, call in calls.items():
        latest = latest_calls.get(call_id)
        if (
            latest is not None
            and latest["status"] == "REQUESTED"
            and latest["version"] == call["version"]
            and latest["party_route_version"] == call["party_route_version"]
        ):
            wait_limits[call_id] = min(
                seconds(call["wait_limit_at"]), seconds(latest["wait_limit_at"])
            )

    def is_waiting(candidate):
        return all(
            ref["call_id"] in wait_limits
            and seconds(state["now"]) < wait_limits[ref["call_id"]]
            for ref in candidate["calls"]
        )

    def can_board(candidate, vehicle):
        return (
            vehicle["pickup_point_id"] == candidate["pickup_point_id"]
            and vehicle["eligible"]
            and vehicle["taxi_type"] == "MEDIUM"
            and vehicle["free_seats"] >= candidate["seat_count"]
            and seconds(vehicle["eta"]) <= seconds(candidate["route_plan"]["pickup_at"])
        )

    def can_stop(candidate, bay):
        start = seconds(candidate["route_plan"]["pickup_at"])
        return (
            bay["pickup_point_id"] == candidate["pickup_point_id"]
            and bay["available"]
            and seconds(bay["free_from"]) <= start
            and start + state["required_stop_seconds"] <= seconds(bay["free_until"])
        )

    def rank(candidate):
        pair = sorted(ref["call_id"] for ref in candidate["calls"])
        plan = candidate["route_plan"]
        asked = sorted(seconds(calls[c]["requested_at"]) for c in pair)
        return (
            -candidate["seat_count"],
            min(wait_limits[c] for c in pair),
            max(t["detour_seconds"] for t in plan["passenger_times"]),
            sum(seconds(plan["pickup_at"]) - a for a in asked),
            asked,
            pair,
            candidate["pickup_point_id"],
        )

    ordered = sorted(filter(is_waiting, result["candidates"]), key=rank)
    best = None
    for count in range(1, len(ordered) + 1):
        for group in itertools.combinations(ordered, count):
            used = [("call", ref["call_id"]) for c in group for ref in c["calls"]]
            used += [
                ("participant", row["participant_id"])
                for c in group
                for row in c["route_plan"]["passenger_times"]
            ]
            if len(set(used)) < len(used):
                continue
            for vehicles in itertools.permutations(state["vehicles"], count):
                if not all(map(can_board, group, vehicles)):
                    continue
                for bays in itertools.permutations(state["bays"], count):
                    if not all(map(can_stop, group, bays)):
                        continue
                    key = (
                        -sum(c["seat_count"] for c in group),
                        [rank(c) for c in group],
                        [
                            (v["eta"], v["vehicle_id"], b["bay_id"])
                            for v, b in zip(vehicles, bays)
                        ],
                    )
                    rows = [
                        (c["candidate_id"], v["vehicle_id"], b["bay_id"])
                        for c, v, b in zip(group, vehicles, bays)
                    ]
                    if best is None or key < best[0]:
                        best = key, rows
    return best[1] if best else []


def make_option(name, calls, people, vehicles, bays, rank=None, seats=2):
    """유효성 검사를 마친 후보. 자원과 겹침만 정해 조합 비교를 시험한다."""
    return selection._Option(
        {"candidate_id": name, "seat_count": seats},
        tuple(calls),
        frozenset(people),
        rank or (-seats, name),
        list(vehicles),
        list(bays),
    )


def shared_person_points(points):
    """지점마다 후보 3개가 한 사람을 공유하고 차량과 칸이 2개씩 있다."""
    return [
        make_option(
            f"K{p:02}-{n}",
            (f"C{p}-{n}-1", f"C{p}-{n}-2"),
            (f"P{p}", f"P{p}-{n}"),
            (f"V{p}-1", f"V{p}-2"),
            (f"B{p}-1", f"B{p}-2"),
        )
        for p in range(points)
        for n in range(3)
    ]


def choose(options):
    budget = selection._Budget("J17")
    rows = [
        (option.candidate["candidate_id"], vehicle, bay)
        for option, vehicle, bay in selection._choose_options(options, budget)
    ]
    return rows, budget


def best_of_all(options):
    """모든 조합과 배정을 늘어놓고 비교하는 느린 기준."""
    options = sorted(options, key=lambda o: o.rank)
    best = (0, [], []), []
    for count in range(1, len(options) + 1):
        for group in itertools.combinations(options, count):
            calls = [c for o in group for c in o.pair]
            people = [p for o in group for p in o.people]
            if len(set(calls)) < len(calls) or len(set(people)) < len(people):
                continue
            seats = -sum(o.candidate["seat_count"] for o in group)
            for vehicles in itertools.product(*(o.vehicles for o in group)):
                if len(set(vehicles)) < count:
                    continue
                for bays in itertools.product(*(o.bays for o in group)):
                    if len(set(bays)) < count:
                        continue
                    places = [
                        (o.vehicles.index(v), o.bays.index(b))
                        for o, v, b in zip(group, vehicles, bays)
                    ]
                    key = seats, [o.rank for o in group], places
                    if key < best[0]:
                        names = [o.candidate["candidate_id"] for o in group]
                        best = key, list(zip(names, vehicles, bays))
    return best[1]


class ComponentTest(unittest.TestCase):
    def split(self, *options):
        groups = selection._split_options(list(options), selection._Budget("J17"))
        return [[o.candidate["candidate_id"] for o in group] for group in groups]

    def test_any_shared_id_links_candidates(self):
        first = make_option("A", ("C1", "C2"), ("P1",), ("V1", "V2"), ("B1", "B2"))
        apart = {
            "calls": ("C3", "C4"),
            "people": ("P3",),
            "vehicles": ("V3", "V4"),
            "bays": ("B3", "B4"),
        }
        self.assertEqual(self.split(first, make_option("B", **apart)), [["A"], ["B"]])
        for kind, ids in (
            ("calls", ("C2", "C4")),
            ("people", ("P1",)),
            ("vehicles", ("V3", "V2")),
            ("bays", ("B3", "B2")),
        ):
            with self.subTest(kind):
                other = make_option("B", **{**apart, kind: ids})
                self.assertEqual(self.split(first, other), [["A", "B"]])

    def test_links_are_transitive(self):
        a = make_option("A", ("C1", "C2"), ("P1",), ("V1",), ("B1",))
        b = make_option("B", ("C3", "C4"), ("P2",), ("V2",), ("B2",))
        c = make_option("C", ("C5", "C6"), ("P3",), ("V1",), ("B2",))
        self.assertEqual(self.split(a, b), [["A"], ["B"]])
        self.assertEqual(self.split(a, b, c), [["A", "B", "C"]])

    def test_same_text_of_another_kind_is_not_a_link(self):
        a = make_option("A", ("X", "C2"), ("P1",), ("V1",), ("B1",))
        b = make_option("B", ("C3", "C4"), ("X",), ("V2",), ("B2",))
        c = make_option("C", ("C5", "C6"), ("P3",), ("P1",), ("V2",))
        self.assertEqual(self.split(a, b, c), [["A"], ["B"], ["C"]])

    def test_rows_of_separate_components_follow_the_overall_rank(self):
        options = [
            make_option(name, (f"{name}1", f"{name}2"), (name,), (car,), (car,), rank)
            for name, car, rank in (
                ("A", "V1", (1,)),
                ("B", "V2", (2,)),
                ("C", "V1", (3,)),
                ("D", "V2", (4,)),
            )
        ]
        options[0].vehicles.append("V3")
        options[0].bays.append("B3")
        expected = [("A", "V3", "B3"), ("B", "V2", "V2"), ("C", "V1", "V1")]
        for order in itertools.permutations(options):
            self.assertEqual(choose(order)[0], expected)
        self.assertEqual(best_of_all(options), expected)

    def test_matches_every_combination(self):
        rng = random.Random(53)
        components = Counter()
        for number in range(300):
            options = []
            for n in range(6):
                zone = rng.randrange(number % 3 + 1)  # 구역마다 ID가 다르다.
                ids = [f"{zone}-{i}" for i in range(4)]
                options.append(
                    make_option(
                        f"K{n}",
                        rng.sample(ids, 2),
                        rng.sample(ids, rng.choice([1, 1, 2])),
                        rng.sample(ids[:3], rng.choice([1, 2])),
                        rng.sample(ids[:3], rng.choice([1, 2])),
                        (rng.randrange(3), n),
                        rng.choice([2, 3]),
                    )
                )
            components[len(self.split(*options))] += 1
            with self.subTest(number=number):
                self.assertEqual(choose(options)[0], best_of_all(options))
        for count in (1, 2, 3):
            self.assertGreater(components[count], 20, components)

    def test_separate_points_do_not_multiply_the_search(self):
        for points in (6, 8, 10):
            with self.subTest(points=points):
                rows, budget = choose(shared_person_points(points))
                self.assertEqual(
                    rows,
                    [(f"K{p:02}-0", f"V{p}-1", f"B{p}-1") for p in range(points)],
                )
                self.assertLessEqual(budget.nodes, points * 3)


def expire_at(read, remaining):
    """read번째(0부터) 읽을 때부터 마감이 된 시계와 읽은 횟수를 세는 목록."""
    reads = []

    def elapsed():
        reads.append(None)
        return remaining if len(reads) > read else 0

    return elapsed, reads


def two_components():
    """서로 자원을 나누지 않는 두 묶음. 앞 묶음에는 밀린 후보도 있다."""
    result, state = contest()
    others = [
        make_call(f"D-{n}", ["STOP-1"], points=("POINT-02",)) for n in range(1, 5)
    ]
    more = make_inputs(
        others,
        [
            make_candidate(others, name, pair, "POINT-02", ["STOP-1"])
            for name, pair in (("KC", ("D-1", "D-2")), ("KD", ("D-3", "D-4")))
        ],
        [make_vehicle("V9", "POINT-02")],
        [make_bay("A-9", "POINT-02")],
    )
    result["candidates"] += more[0]["candidates"]
    for key in ("vehicles", "bays", "latest_calls"):
        state[key] += more[1][key]
    for key in ("calls", "party_snapshots"):
        state["request"][key] += more[1]["request"][key]
    return result, state


class StopTest(SelectionCase):
    """끝까지 비교하지 못하면 찾아 둔 답도 내지 않는다."""

    def assert_stopped(self, evaluation, reason):
        self.assertEqual(
            evaluation.selection,
            {"job_id": "J17", "action": "DROP_RESULT", "selected": []},
        )
        self.assertEqual(len(evaluation.diagnostics), 1)
        found = evaluation.diagnostics[0]
        self.assertEqual(
            (found.stage, found.target_id, found.reason), ("SELECTION", "J17", reason)
        )
        return found.details

    def stop_until_enough(self, name, cause):
        """한도를 0부터 올리며 답이 나올 때까지의 중단 기록을 모은다."""
        inputs = two_components()
        expected = evaluate_selection(*inputs)
        self.assertEqual(len(expected.selection["selected"]), 2)
        stops = []
        for limit in range(5000):
            with mock.patch.object(selection, name, limit):
                evaluation = evaluate_selection(*inputs)
            if evaluation == expected:
                break
            details = self.assert_stopped(evaluation, "SELECTION_BUDGET_EXCEEDED")
            self.assertEqual(details["cause"], cause)
            self.assertEqual((details["limit"], details["used"]), (limit, limit))
            stops.append(details.get("component"))
        with mock.patch.object(selection, name, limit + 1):
            self.assertEqual(evaluate_selection(*inputs), expected)
        return stops

    def test_node_budget_is_shared_by_all_components(self):
        stops = self.stop_until_enough("MAX_NODES", "nodes")
        self.assertEqual(sorted(set(stops)), [1, 2])
        self.assertEqual(stops, sorted(stops))

    def test_work_budget_covers_search_assignment_and_diagnostics(self):
        stops = self.stop_until_enough("MAX_WORK", "work")
        self.assertEqual(set(stops), {1, 2, None})
        self.assertIsNone(stops[-1])  # 마지막은 탈락 사유를 적는 도중이다.

    def test_depth_limit(self):
        with mock.patch.object(selection, "MAX_DEPTH", 1):
            evaluation = evaluate_selection(*two_components())
        details = self.assert_stopped(evaluation, "SELECTION_BUDGET_EXCEEDED")
        self.assertEqual(details["cause"], "depth")

    def test_long_chain_stops_before_python_recursion_limit(self):
        # 앞 후보가 자원을 하나씩 밀어내야 마지막 후보가 들어간다.
        for count, is_stopped in ((200, False), (400, True)):
            choices = [[f"V{n}", f"V{n + 1}"] for n in range(count)] + [["V0"]]
            with self.subTest(count=count):
                budget = selection._Budget("J17")
                if is_stopped:
                    with self.assertRaises(selection._DropResultError) as caught:
                        selection._can_match(choices, budget)
                    details = caught.exception.diagnostic.details
                    self.assertEqual(details["cause"], "depth")
                else:
                    self.assertTrue(selection._can_match(choices, budget))

    def test_one_large_component_stops(self):
        # 모든 지점이 차량 한 대를 함께 쓸 수 있어 나눌 수 없다.
        options = shared_person_points(10)
        for option in options:
            option.vehicles.append("V-ANY")
        with self.assertRaises(selection._DropResultError) as caught:
            choose(options)
        self.assertEqual(
            caught.exception.diagnostic.details,
            {
                "cause": "nodes",
                "limit": selection.MAX_NODES,
                "used": selection.MAX_NODES,
                "component": 1,
            },
        )

    def remaining(self, inputs):
        request = inputs[1]["request"]
        times = [
            datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")
            for text in (inputs[1]["now"], request["deadline"])
        ]
        return (times[1] - times[0]).total_seconds()

    def test_deadline_is_exclusive(self):
        inputs = two_components()
        left = self.remaining(inputs)
        self.assertGreater(left, 0)
        expected = evaluate_selection(*inputs)
        self.assertEqual(
            evaluate_selection(*inputs, elapsed=lambda: left - 0.001), expected
        )
        for elapsed in (left, left + 1):
            clock, _ = expire_at(0, elapsed)
            evaluation = evaluate_selection(*inputs, elapsed=clock)
            self.assert_stopped(evaluation, "SELECTION_DEADLINE_EXCEEDED")

    def test_deadline_is_checked_throughout(self):
        """시계를 n번째 읽을 때 마감이 되게 하며 처음부터 끝까지 훑는다."""
        inputs = two_components()
        left, expected = self.remaining(inputs), evaluate_selection(*inputs)
        for read in range(5000):
            clock, reads = expire_at(read, left)
            evaluation = evaluate_selection(*inputs, elapsed=clock)
            if evaluation == expected:
                break
            self.assert_stopped(evaluation, "SELECTION_DEADLINE_EXCEEDED")
        self.assertGreater(read, 20)
        self.assertEqual(len(reads), read)  # 반환 직전에도 확인했다.

    def assert_stops_soon(self, run, count, total):
        """일이 시작되자마자 마감이 되면 전체(total)를 다 보기 전에 멈춘다."""
        with self.assertRaises(selection._DropResultError) as caught:
            run()
        self.assertEqual(
            caught.exception.diagnostic.reason, "SELECTION_DEADLINE_EXCEEDED"
        )
        self.assertGreater(count(), 0)
        self.assertLess(count(), total / 4)

    def test_deadline_stops_the_resource_scan(self):
        calls = [make_call(f"C{n}", ["STOP-1"]) for n in range(55)]
        candidates = [
            make_candidate(calls, f"K{n}", ("C0", f"C{n}"), "POINT-01", ["STOP-1"])
            for n in range(1, 55)
        ]
        inputs = make_inputs(
            calls,
            candidates,
            [make_vehicle(f"V{n}", "POINT-02") for n in range(64)],
            [make_bay(f"B{n}", "POINT-02") for n in range(64)],
        )
        inputs[1]["request"]["max_candidates_per_bucket"] = 54
        left = self.remaining(inputs)
        checked = []

        def count_checks(frame, event, _):
            if event == "call" and frame.f_code.co_name == "find_problem":
                checked.append(None)

        sys.setprofile(count_checks)
        try:
            evaluation = evaluate_selection(
                *inputs, elapsed=lambda: left if checked else 0
            )
        finally:
            sys.setprofile(None)
        self.assert_stopped(evaluation, "SELECTION_DEADLINE_EXCEEDED")
        self.assertGreater(len(checked), 0)
        self.assertLess(len(checked), 54 * 128 / 4)

    def test_deadline_stops_long_id_scans(self):
        used = []

        class CountedId(str):
            """집합에 넣거나 비교한 횟수를 세는 ID."""

            __slots__ = ()

            def __hash__(self):
                used.append(None)
                return super().__hash__()

            def __eq__(self, other):
                used.append(None)
                return super().__eq__(other)

        many = [CountedId(f"V{n}") for n in range(2048)]
        options = [
            make_option(f"K{n}", (f"C{n}-1", f"C{n}-2"), (f"P{n}",), many, (f"B{n}",))
            for n in range(5)
        ]
        budget = selection._Budget("J17", 1, lambda: int(bool(used)))
        for name, run in (
            ("split", lambda: selection._split_options(options[:1], budget)),
            ("limit", lambda: selection._limit_seats(options, [], budget)),
            ("limit_used", lambda: selection._limit_seats([], options, budget)),
            ("match", lambda: selection._match([o.vehicles for o in options], budget)),
        ):
            with self.subTest(name):
                used.clear()
                self.assert_stops_soon(run, lambda: len(used), 2048)

    def test_deadline_stops_long_candidate_scans(self):
        compared = []

        class CountedOption(selection._Option):
            def is_compatible(self, other):
                compared.append(None)
                return super().is_compatible(other)

        options = [
            CountedOption(
                {"candidate_id": f"K{n}", "seat_count": 2},
                ("C0", f"C{n}"),
                frozenset([f"P{n}"]),
                (n,),
                ["V1"],
                ["B1"],
            )
            for n in range(1, 1025)
        ]
        budget = selection._Budget("J17", 1, lambda: int(bool(compared)))
        selected = [(options[0], "V1", "B1")]
        for name, run in (
            ("explore", lambda: selection._choose_in_component(options, budget)),
            (
                "explain",
                lambda: selection._explain_conflicts(options, selected, [], budget),
            ),
        ):
            with self.subTest(name):
                compared.clear()
                self.assert_stops_soon(run, lambda: len(compared), 1024)

    def test_deadline_comes_before_budget(self):
        inputs = two_components()
        left = self.remaining(inputs)
        with mock.patch.object(selection, "MAX_NODES", 0):
            clock, reads = expire_at(5000, left)
            evaluation = evaluate_selection(*inputs, elapsed=clock)
            self.assert_stopped(evaluation, "SELECTION_BUDGET_EXCEEDED")
            # 예산이 끝난 바로 그 자리에서 마감도 되면 마감을 적는다.
            clock, _ = expire_at(len(reads) - 1, left)
            evaluation = evaluate_selection(*inputs, elapsed=clock)
            self.assert_stopped(evaluation, "SELECTION_DEADLINE_EXCEEDED")

    def test_result_received_late_keeps_its_own_reason(self):
        result, state = normal()
        state["now"] = state["request"]["deadline"]
        evaluation = evaluate_selection(result, state, elapsed=lambda: 10**6)
        self.assertEqual(evaluation.diagnostics[0].reason, "LATE_RESULT")

    def test_deadline_applies_without_candidates(self):
        result, state = normal()
        result["candidates"] = []
        evaluation = evaluate_selection(result, state, elapsed=lambda: 10**6)
        self.assert_stopped(evaluation, "SELECTION_DEADLINE_EXCEEDED")


class PartySizeTest(SelectionCase):
    def test_two_or_three_people_from_two_parties(self):
        for sizes in ((1, 1), (1, 2), (2, 1)):
            for seats in (2, 3):
                with self.subTest(sizes=sizes, seats=seats):
                    result, state = contest(sizes=(*sizes, 1, 1))
                    del result["candidates"][1]
                    state["vehicles"] = [make_vehicle("V1", seats=seats)]
                    if sum(sizes) <= seats:
                        self.assert_selected((result, state), ("KA", "V1", "B-1"))
                    else:
                        self.assert_empty(
                            (result, state), "RESELECT_RESOURCE", "INSUFFICIENT_SEATS"
                        )


class CommandTest(unittest.TestCase):
    def run_tool(self, result, state, request, encoding="utf-8"):
        with tempfile.TemporaryDirectory() as folder:
            args = []
            for name, content in (
                ("result", result),
                ("state", state),
                ("request", request),
            ):
                path = Path(folder) / f"{name}.json"
                if content is not None:
                    text = (
                        content
                        if isinstance(content, str)
                        else json.dumps(content, ensure_ascii=False)
                    )
                    path.write_text(text, encoding="utf-8")
                args += [f"--{name}", str(path)]
            return subprocess.run(
                [sys.executable, "-B", "-m", "tools.select_dispatch", *args],
                cwd=SERVICES,
                capture_output=True,
                encoding=encoding,
                check=False,
            )

    def files(self):
        result, state = normal()
        state["match_case"] = "normal"
        return result, state, state.pop("request")

    def test_writes_only_the_selection_to_stdout(self):
        done = self.run_tool(*self.files())
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(
            json.loads(done.stdout),
            {
                "job_id": "J17",
                "action": "PREPARE_PROPOSAL",
                "selected": [
                    {"candidate_id": "K7", "vehicle_id": "V1", "bay_id": "B-3"}
                ],
            },
        )
        logged = [json.loads(line) for line in done.stderr.splitlines()]
        self.assertIn("INSUFFICIENT_SEATS", [row["reason"] for row in logged])

    def test_deadline_counts_from_the_start_of_the_command(self):
        """파일을 읽는 동안 흐른 시간도 남은 시간에서 뺀다."""
        result, state, request = self.files()
        with tempfile.TemporaryDirectory() as folder:
            args = ["select_dispatch"]
            for name, content in (
                ("result", result),
                ("state", state),
                ("request", request),
            ):
                path = Path(folder) / f"{name}.json"
                path.write_text(json.dumps(content), encoding="utf-8")
                args += [f"--{name}", str(path)]
            for seconds, action in ((0, "PREPARE_PROPOSAL"), (3600, "DROP_RESULT")):
                monotonic = mock.Mock(
                    side_effect=itertools.chain(
                        [100.0], itertools.repeat(100.0 + seconds)
                    )
                )
                with (
                    self.subTest(seconds=seconds),
                    mock.patch.object(sys, "argv", args),
                    mock.patch.object(select_dispatch.time, "monotonic", monotonic),
                    mock.patch("sys.stdout", io.StringIO()) as out,
                    mock.patch("sys.stderr", io.StringIO()) as err,
                ):
                    self.assertEqual(select_dispatch.main(), 0)
                self.assertEqual(json.loads(out.getvalue())["action"], action)
                self.assertEqual(
                    "SELECTION_DEADLINE_EXCEEDED" in err.getvalue(), bool(seconds)
                )

    def test_missing_request_file_drops_result(self):
        result, state, _ = self.files()
        done = self.run_tool(result, state, None)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["action"], "DROP_RESULT")
        self.assertIn("MISSING_REQUEST", done.stderr)

    def test_extreme_seconds_do_not_crash(self):
        for target, action in (
            ("state", "RESELECT_RESOURCE"),
            ("request", "WAIT_NEXT_BATCH"),
        ):
            with self.subTest(target):
                result, state, request = self.files()
                if target == "state":
                    state["required_stop_seconds"] = 10**18
                else:
                    request["route_costs"][0]["duration_seconds"] = 10**18
                done = self.run_tool(result, state, request)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(
                    json.loads(done.stdout),
                    {"job_id": "J17", "action": action, "selected": []},
                )
                self.assertNotIn("Traceback", done.stderr)

    def run_with_ids(self, candidate_id, vehicle_id):
        """입력 파일에는 이스케이프로 적는다. 비교는 JSON으로 읽은 값으로 한다."""
        result, state, request = self.files()
        result["candidates"][0]["candidate_id"] = candidate_id
        by_id(state["vehicles"], "vehicle_id", "V3")["vehicle_id"] = vehicle_id
        done = self.run_tool(
            json.dumps(result), json.dumps(state), json.dumps(request), encoding=None
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        selection = json.loads(done.stdout.decode("utf-8"))
        self.assertEqual(
            selected_rows(selection), [(candidate_id, "V1", "B-3")], done.stdout
        )
        logged = [json.loads(line) for line in done.stderr.decode("utf-8").splitlines()]
        seats = by_id(logged, "reason", "INSUFFICIENT_SEATS")
        self.assertEqual(seats["target_id"], candidate_id)
        self.assertEqual(seats["details"]["vehicle_id"], vehicle_id)

    def test_any_json_string_id_survives_output(self):
        for text in ("\udc80", "\ud800", "가-\ud83d", "후보-가", "🚕7", 'K"\\\n7'):
            with self.subTest(ascii(text)):
                self.run_with_ids(text, f"V-{text}")

    def test_output_does_not_depend_on_console_encoding(self):
        with mock.patch.dict(os.environ, {"PYTHONIOENCODING": "ascii"}):
            self.run_with_ids("후보-🚕", "차량-🚕")

    def test_non_standard_numbers_are_input_errors(self):
        for target in range(3):
            for number in (float("nan"), float("inf"), float("-inf")):
                for key in ("note", "job_id"):  # 무시되는 필드와 쓰는 필드
                    with self.subTest(target=target, number=number, key=key):
                        inputs = list(self.files())
                        inputs[target][key] = number
                        done = self.run_tool(*inputs)
                        self.assertEqual(done.returncode, 2, done.stdout)
                        self.assertEqual(done.stdout, "")
                        self.assertIn("입력 오류", done.stderr)
                        self.assertNotIn("Traceback", done.stderr)

    def test_number_words_inside_strings_are_allowed(self):
        result, state, request = self.files()
        state["match_case"] = "NaN Infinity -Infinity"
        done = self.run_tool(result, state, request)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["action"], "PREPARE_PROPOSAL")

    def test_unreadable_input_prints_no_selection(self):
        result, state, request = self.files()
        for inputs in (
            ("{", state, request),
            (result, "[]", request),
            (result, {**state, "job_id": ""}, request),
            (result, None, request),
            (None, state, request),
            (result, state, "{"),
        ):
            done = self.run_tool(*inputs)
            self.assertNotEqual(done.returncode, 0)
            self.assertEqual(done.stdout, "")
            self.assertTrue(done.stderr)
            self.assertNotIn("Traceback", done.stderr)


if __name__ == "__main__":
    unittest.main()
