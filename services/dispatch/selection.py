"""A의 동승 후보와 B가 확보한 상태로 제안할 조·차량·칸을 고른다.

파일·DB·Redis·시계를 읽지 않는 동기 순수 함수다. 수신 마감까지 지키려면 호출부가
흐른 시간을 넘긴다. 견적, 임시 확보, 기사 요청은 호출부가 이어서 처리한다.
A↔B 명세 v0.1 기준이며 입력의 시각은 모두 UTC다.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

CONTRACT_VERSION = "0.1"
MAX_SEAT_COUNT = 3

# 작업 하나에서 모든 묶음이 함께 쓰는 계산 한도. 다 쓰면 결과를 버린다.
MAX_NODES = 20_000  # 조합 탐색에 들어간 횟수
MAX_WORK = 1_000_000  # 인원 상한 계산과 자원 검사 횟수
MAX_DEPTH = 256  # 재귀 깊이. Python 기본 한도(1000)보다 먼저 멈춘다.
_ROWS_PER_CLOCK = 64  # 긴 반복에서 이만큼 볼 때마다 마감을 확인한다.

DROP_RESULT = "DROP_RESULT"
PREPARE_PROPOSAL = "PREPARE_PROPOSAL"
RESELECT_RESOURCE = "RESELECT_RESOURCE"
RETRY_MATCH = "RETRY_MATCH"
WAIT_NEXT_BATCH = "WAIT_NEXT_BATCH"


class SelectionInputError(ValueError):
    """B의 작업 ID조차 알 수 없어 선택 결과를 만들 수 없다."""


@dataclass(frozen=True)
class Diagnostic:
    """내부 확인용 탈락 근거. 공개 반환값에는 넣지 않는다."""

    stage: str
    target_id: str
    reason: str
    details: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Evaluation:
    selection: dict
    diagnostics: list[Diagnostic]


class _DropResultError(Exception):
    def __init__(self, stage, target_id, reason, **details):
        super().__init__(reason)
        self.diagnostic = Diagnostic(stage, target_id, reason, details)


class _FormatError(Exception):
    pass


class _Budget:
    """작업 하나의 계산 한도와 수신 마감. 넘으면 그때까지 찾은 답까지 버린다."""

    def __init__(self, job_id, remaining=None, elapsed=None):
        self.job_id = job_id
        self.remaining = remaining
        self.elapsed = elapsed
        self.component = None
        self.nodes = self.work = self.rows = 0

    def check_deadline(self):
        if self.elapsed is not None and self.elapsed() >= self.remaining:
            raise _DropResultError(
                "SELECTION", self.job_id, "SELECTION_DEADLINE_EXCEEDED"
            )

    def watch(self, rows):
        """차례로 보는 동안 마감도 확인한다. 짧은 반복이 이어져도 합쳐서 센다."""
        if self.elapsed is None:
            return rows
        return self._watch(rows)

    def _watch(self, rows):
        for row in rows:
            self.rows += 1
            if self.rows % _ROWS_PER_CLOCK == 0:
                self.check_deadline()
            yield row

    def enter(self, depth):
        self.check_deadline()
        self._check_depth(depth)
        if self.nodes >= MAX_NODES:
            self._stop("nodes", MAX_NODES, self.nodes)
        self.nodes += 1

    def spend(self, depth=0):
        self.check_deadline()
        self._check_depth(depth)
        if self.work >= MAX_WORK:
            self._stop("work", MAX_WORK, self.work)
        self.work += 1

    def _check_depth(self, depth):
        if depth > MAX_DEPTH:
            self._stop("depth", MAX_DEPTH, depth)

    def _stop(self, cause, limit, used):
        details = {"cause": cause, "limit": limit, "used": used}
        if self.component is not None:
            details["component"] = self.component
        raise _DropResultError(
            "SELECTION", self.job_id, "SELECTION_BUDGET_EXCEEDED", **details
        )


def select(result: dict, state: dict) -> dict:
    """제안할 조·차량·칸을 고른다. state["request"]는 A에 보낸 원 요청이다."""
    return evaluate_selection(result, state).selection


def evaluate_selection(
    result: dict, state: dict, *, elapsed: Callable[[], float] | None = None
) -> Evaluation:
    """select와 같은 판정에 탈락 근거를 붙인다.

    elapsed는 결과를 받은 뒤 흐른 초를 돌려준다. 넘기면 계산하는 동안에도
    request.deadline - state.now 안에 끝나는지 보고, 넘기지 않으면 계산 한도만 지킨다.
    """
    job_id = state.get("job_id") if isinstance(state, dict) else None
    if not isinstance(job_id, str) or not job_id.strip():
        raise SelectionInputError("state.job_id가 필요합니다")
    try:
        result, state = _parse_inputs(result, state)
        _check_job(result, state)
        _check_references(result, state["request"])
        remaining = (state["request"]["deadline"] - state["now"]).total_seconds()
        budget = _Budget(job_id, remaining, elapsed)
        budget.check_deadline()
        evaluation = _evaluate(result, state, budget)
        budget.check_deadline()
    except _DropResultError as error:
        return _finish(job_id, DROP_RESULT, [], [error.diagnostic])
    return evaluation


def _evaluate(result, state, budget):
    diagnostics = [
        Diagnostic("MATCH_RESULT", "+".join(_pair(row)), row["reason"])
        for row in sorted(result["rejected"] + result["unevaluated"], key=_pair)
    ]
    calls = _find_live_calls(state, diagnostics)
    options = _find_options(result, state, calls, diagnostics, budget)
    selected = _choose_options([o for o in options if o.vehicles and o.bays], budget)
    if selected:
        _explain_conflicts(options, selected, diagnostics, budget)
        action = PREPARE_PROPOSAL
    elif options:
        action = RESELECT_RESOURCE
    elif _has_retryable_pair(result, state["request"], calls, diagnostics):
        action = RETRY_MATCH
    else:
        action = WAIT_NEXT_BATCH
    return _finish(state["job_id"], action, selected, diagnostics)


def _finish(job_id, action, selected, diagnostics):
    rows = [
        {"candidate_id": o.candidate["candidate_id"], "vehicle_id": v, "bay_id": b}
        for o, v, b in selected
    ]
    selection = {"job_id": job_id, "action": action, "selected": rows}
    return Evaluation(selection, diagnostics)


# ---------- 입력 형식 ----------
# 읽는 함수는 (값, 위치)를 받아 새 값을 돌려준다.
# A의 응답은 검사기처럼 명세의 필드만 받고, B의 상태와 원 요청은 추가 필드를 무시한다.


def _expect(is_valid, path):
    if not is_valid:
        raise _FormatError(path)


def _text(value, path):
    _expect(isinstance(value, str) and value.strip(), path)
    return value


def _flag(value, path):
    _expect(isinstance(value, bool), path)
    return value


def _count(value, path):
    _expect(type(value) is int and value >= 0, path)
    return value


def _positive(value, path):
    _expect(type(value) is int and value > 0, path)
    return value


def _instant(value, path):
    pattern = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
    _expect(isinstance(value, str) and re.fullmatch(pattern, value), path)
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        raise _FormatError(path) from None


def _record(shape, is_exact=False):
    def read(value, path):
        _expect(isinstance(value, dict), path)
        _expect(not is_exact or value.keys() <= shape.keys(), path)
        for key in shape:
            _expect(key in value, f"{path}.{key}")
        return {key: item(value[key], f"{path}.{key}") for key, item in shape.items()}

    return read


def _exact(shape):
    return _record(shape, is_exact=True)


def _rows(item, *unique_keys):
    """배열. unique_keys의 각 묶음은 배열 안에서 겹치면 안 된다."""

    def read(value, path):
        _expect(isinstance(value, list), path)
        rows = [item(row, f"{path}[{n}]") for n, row in enumerate(value)]
        for keys in unique_keys:
            seen = {tuple(row[key] for key in keys) for row in rows}
            _expect(len(seen) == len(rows), f"{path}.{'+'.join(keys)}")
        return rows

    return read


def _call_ids(value, path):
    call_ids = _rows(_text)(value, path)
    _expect(len(set(call_ids)) == len(call_ids), path)
    return call_ids


def _excluded_pair(value, path):
    pair = _call_ids(value, path)
    _expect(len(pair) == 2, path)
    return pair


_WINDOW = {"from": _instant, "until": _instant}
_JOB = {"contract_version": _text, "job_id": _text, "route_cost_version": _text}
_CALL_REF = {"call_id": _text, "version": _positive, "party_route_version": _positive}
_UNSERVED = _rows(_exact({"call_ids": _call_ids, "reason": _text}))
_ROUTE_PLAN = _exact(
    {
        "pickup_at": _instant,
        "stops": _rows(
            _exact(
                {
                    "sequence": _positive,
                    "stop_id": _text,
                    "alight": _rows(_text),
                    "eta": _instant,
                }
            )
        ),
        "legs": _rows(
            _exact(
                {
                    "from": _text,
                    "to": _text,
                    "distance_m": _count,
                    "duration_seconds": _count,
                    "on_board": _rows(_text),
                }
            )
        ),
        "passenger_times": _rows(
            _exact(
                {
                    "participant_id": _text,
                    "solo_seconds": _count,
                    "pooled_seconds": _count,
                    "detour_seconds": _count,
                }
            )
        ),
    }
)
_RESULT = _exact(
    {
        **_JOB,
        "computed_at": _instant,
        "candidates": _rows(
            _exact(
                {
                    "candidate_id": _text,
                    "route_plan_id": _text,
                    "route_plan_version": _positive,
                    "calls": _rows(_exact(_CALL_REF), ["call_id"]),
                    "zone_id": _text,
                    "pickup_point_id": _text,
                    "boarding_window": _exact(_WINDOW),
                    "seat_count": _positive,
                    "route_plan": _ROUTE_PLAN,
                }
            ),
            ["candidate_id"],
            ["route_plan_id"],
        ),
        "rejected": _UNSERVED,
        "unevaluated": _UNSERVED,
    }
)
_REQUEST = _record(
    {
        **_JOB,
        "as_of": _instant,
        "deadline": _instant,
        "max_candidates_per_bucket": _positive,
        "excluded_combinations": _rows(_excluded_pair),
        "calls": _rows(
            _record(
                {
                    **_CALL_REF,
                    "party_id": _text,
                    "requested_at": _instant,
                    "wait_limit_at": _instant,
                    "policy_id": _text,
                    "pickup_candidates": _rows(
                        _record(
                            {
                                "zone_id": _text,
                                "pickup_point_id": _text,
                                "walk_seconds": _count,
                                "boarding_window": _record(_WINDOW),
                            }
                        ),
                        ["pickup_point_id"],
                    ),
                }
            ),
            ["call_id"],
            ["party_id"],  # 일행마다 호출은 한 건이다.
        ),
        "party_snapshots": _rows(
            _record(
                {
                    "party_id": _text,
                    "rep_id": _text,
                    "route_version": _positive,
                    "mode": _text,
                    "taxi_type": _text,
                    "gender_rule": _text,
                    "headcount": _positive,
                    "max_size": _positive,
                    "ready_at": _instant,
                    "walk_limit_seconds": _count,
                    "wait_limit_seconds": _count,
                    "detour_limit_seconds": _count,
                    "participants": _rows(
                        _record(
                            {
                                "participant_id": _text,
                                "invite_seq": _count,
                                "dropoff_id": _text,
                                "eligible": _flag,
                                "pool_consent": _flag,
                                "matching_group": _text,
                            }
                        )
                    ),
                }
            ),
            ["party_id"],
        ),
        "route_costs": _rows(
            _record(
                {
                    "from": _text,
                    "to": _text,
                    "duration_seconds": _count,
                    "distance_m": _count,
                }
            ),
            ["from", "to"],
        ),
    }
)
_STATE = _record(
    {
        "job_id": _text,
        "now": _instant,
        "route_cost_version": _text,
        "required_stop_seconds": _positive,
        "request": _REQUEST,
        "latest_calls": _rows(
            _record({**_CALL_REF, "status": _text, "wait_limit_at": _instant}),
            ["call_id"],
        ),
        "vehicles": _rows(
            _record(
                {
                    "vehicle_id": _text,
                    "pickup_point_id": _text,
                    "eligible": _flag,
                    "taxi_type": _text,
                    "free_seats": _count,
                    "eta": _instant,
                    "refused_calls": _call_ids,
                }
            ),
            ["vehicle_id", "pickup_point_id"],
        ),
        "bays": _rows(
            _record(
                {
                    "bay_id": _text,
                    "pickup_point_id": _text,
                    "available": _flag,
                    "free_from": _instant,
                    "free_until": _instant,
                }
            ),
            ["bay_id", "free_from"],
        ),
    }
)


def _parse_inputs(result, state):
    if state.get("request") is None:
        raise _DropResultError("INPUT", state["job_id"], "MISSING_REQUEST")
    try:
        return _RESULT(result, "result"), _STATE(state, "state")
    except _FormatError as error:
        raise _DropResultError(
            "INPUT", state["job_id"], "INVALID_INPUT", path=str(error)
        ) from None


# ---------- 작업 전체와 A 결과의 참조 ----------


def _check_job(result, state):
    request, job_id = state["request"], state["job_id"]

    def require(is_valid, reason, **details):
        if not is_valid:
            raise _DropResultError("JOB", job_id, reason, **details)

    versions = [request["contract_version"], result["contract_version"]]
    require(set(versions) == {CONTRACT_VERSION}, "CONTRACT_MISMATCH", actual=versions)
    job_ids = [request["job_id"], result["job_id"]]
    require(set(job_ids) == {job_id}, "JOB_MISMATCH", actual=job_ids)
    costs = [request["route_cost_version"], result["route_cost_version"]]
    current = state["route_cost_version"]
    require(set(costs) == {current}, "STALE_COST", required=current, actual=costs)
    times = {
        "as_of": _format_instant(request["as_of"]),
        "computed_at": _format_instant(result["computed_at"]),
        "now": _format_instant(state["now"]),
        "deadline": _format_instant(request["deadline"]),
    }
    is_ordered = request["as_of"] <= result["computed_at"] <= state["now"]
    require(is_ordered, "INVALID_TIME", **times)
    require(state["now"] < request["deadline"], "LATE_RESULT", **times)


def _check_references(result, request):
    def require(is_valid, target_id, problem):
        if not is_valid:
            raise _DropResultError(
                "MATCH_RESULT", target_id, "INVALID_RESULT", problem=problem
            )

    calls = _index(request["calls"], "call_id")
    party_ids = {party["party_id"] for party in request["party_snapshots"]}

    def check_pair(pair, target_id):
        require(len(pair) == 2, target_id, "PAIR_SIZE")
        for call_id in pair:
            is_known = call_id in calls and calls[call_id]["party_id"] in party_ids
            require(is_known, target_id, "UNKNOWN_CALL")

    alternatives, buckets = set(), Counter()
    for candidate in sorted(result["candidates"], key=lambda c: c["candidate_id"]):
        target_id, pair = candidate["candidate_id"], _pair(candidate)
        check_pair(pair, target_id)
        for ref in candidate["calls"]:
            is_same = all(calls[ref["call_id"]][key] == ref[key] for key in _CALL_REF)
            require(is_same, target_id, "REFERENCE_VERSION")
        point = candidate["pickup_point_id"]
        require((pair, point) not in alternatives, target_id, "DUPLICATE_ALTERNATIVE")
        alternatives.add((pair, point))
        bucket = point, candidate["seat_count"]
        buckets[bucket] += 1
        is_within = buckets[bucket] <= request["max_candidates_per_bucket"]
        require(is_within, target_id, "BUCKET_LIMIT")

    classified = {pair for pair, _ in alternatives}
    for row in sorted(result["rejected"] + result["unevaluated"], key=_pair):
        pair = _pair(row)
        target_id = "+".join(pair)
        check_pair(pair, target_id)
        require(pair not in classified, target_id, "DUPLICATE_PAIR")
        classified.add(pair)


# ---------- 호출과 후보의 유효성 ----------


@dataclass(frozen=True)
class _LiveCall:
    call: dict
    party: dict
    wait_limit_at: datetime


def _find_live_calls(state, diagnostics):
    request = state["request"]
    parties = _index(request["party_snapshots"], "party_id")
    latest_calls = _index(state["latest_calls"], "call_id")
    live = {}
    for call in sorted(request["calls"], key=lambda c: c["call_id"]):
        party = parties.get(call["party_id"])
        if party is None:
            continue  # A의 결과가 참조하는 호출은 _check_references에서 확인했다.
        latest = latest_calls.get(call["call_id"])
        limits = [call["wait_limit_at"]] + ([latest["wait_limit_at"]] if latest else [])
        found = _find_call_problem(call, party, latest, min(limits), state)
        if found:
            reason, details = found
            diagnostics.append(Diagnostic("CALL", call["call_id"], reason, details))
        else:
            live[call["call_id"]] = _LiveCall(call, party, min(limits))
    return live


def _find_call_problem(call, party, latest, wait_limit_at, state):
    def differ(reason, required, actual):
        return reason, {"required": required, "actual": actual}

    route_version = call["party_route_version"]
    if party["route_version"] != route_version:
        return differ("PARTY_CHANGED", route_version, party["route_version"])
    if latest is None:
        return "CALL_MISSING", {}
    if latest["status"] != "REQUESTED":
        return differ("CALL_NOT_REQUESTED", "REQUESTED", latest["status"])
    if latest["version"] != call["version"]:
        return differ("CALL_CHANGED", call["version"], latest["version"])
    if latest["party_route_version"] != route_version:
        return differ("PARTY_CHANGED", route_version, latest["party_route_version"])
    as_of = state["request"]["as_of"]
    if party["ready_at"] > as_of:
        return "NOT_READY", {
            "ready_at": _format_instant(party["ready_at"]),
            "as_of": _format_instant(as_of),
        }
    if state["now"] >= wait_limit_at:
        return "WAIT_EXPIRED", {
            "now": _format_instant(state["now"]),
            "wait_limit_at": _format_instant(wait_limit_at),
        }
    return None


@dataclass(frozen=True)
class _Option:
    """호출과 경로가 유효한 후보. 차량과 칸은 우선순위대로 둔다."""

    candidate: dict
    pair: tuple[str, str]
    people: frozenset[str]
    rank: tuple
    vehicles: list[str]
    bays: list[str]

    def is_compatible(self, other):
        """호출이나 참여자가 겹치지 않아 함께 고를 수 있는가."""
        return self.people.isdisjoint(other.people) and set(self.pair).isdisjoint(
            other.pair
        )


def _find_options(result, state, calls, diagnostics, budget):
    request = state["request"]
    excluded = {tuple(sorted(pair)) for pair in request["excluded_combinations"]}
    costs = {(row["from"], row["to"]): row for row in request["route_costs"]}
    options = []
    candidates = sorted(result["candidates"], key=lambda c: c["candidate_id"])
    for candidate in budget.watch(candidates):
        pair = _pair(candidate)
        if any(call_id not in calls for call_id in pair):
            continue  # 호출별 사유를 이미 남겼다.
        members = [calls[call_id] for call_id in pair]
        reason = (
            "EXCLUDED_COMBINATION"
            if pair in excluded
            else _find_party_problem(candidate, members)
            or _find_pickup_problem(candidate, members, state["now"])
            or _find_route_problem(candidate, members, costs)
        )
        if reason:
            diagnostics.append(
                Diagnostic("CANDIDATE", candidate["candidate_id"], reason)
            )
            continue
        options.append(
            _Option(
                candidate,
                pair,
                frozenset(_list_people(members)),
                _rank(candidate, pair, members),
                _find_vehicles(candidate, state, diagnostics, budget),
                _find_bays(candidate, state, diagnostics, budget),
            )
        )
    return options


def _list_people(members):
    return [
        person["participant_id"]
        for member in members
        for person in member.party["participants"]
    ]


def _has_repeated_person(members):
    people = _list_people(members)
    return len(set(people)) < len(people)


def _find_party_problem(candidate, members):
    parties = [member.party for member in members]
    people = [person for party in parties for person in party["participants"]]
    for party in parties:
        terms = party["mode"], party["taxi_type"], party["gender_rule"]
        if terms != ("EXTERNAL_POOL", "MEDIUM", "SAME"):
            return "PARTY_INELIGIBLE"
    if not all(person["eligible"] and person["pool_consent"] for person in people):
        return "PARTY_INELIGIBLE"
    if len({person["matching_group"] for person in people}) > 1:
        return "PARTY_INELIGIBLE"

    for party in parties:
        party_people = {p["participant_id"] for p in party["participants"]}
        if (
            len(party["participants"]) != party["headcount"]
            or party["rep_id"] not in party_people
        ):
            return "SEAT_COUNT_INVALID"
    capacity = min(MAX_SEAT_COUNT, *(party["max_size"] for party in parties))
    if (
        _has_repeated_person(members)
        or not candidate["seat_count"] == len(people) <= capacity
    ):
        return "SEAT_COUNT_INVALID"
    return None


def _find_pickup_problem(candidate, members, now):
    points = []
    for member in members:
        by_id = _index(member.call["pickup_candidates"], "pickup_point_id")
        point = by_id.get(candidate["pickup_point_id"])
        if point is None or point["zone_id"] != candidate["zone_id"]:
            return "NO_COMMON_POINT"
        points.append(point)
    for member, point in zip(members, points):
        if point["walk_seconds"] > member.party["walk_limit_seconds"]:
            return "WALK_LIMIT"
    start = max(point["boarding_window"]["from"] for point in points)
    until = min(point["boarding_window"]["until"] for point in points)
    if start >= until:
        return "NO_COMMON_WINDOW"
    is_same_window = candidate["boarding_window"] == {"from": start, "until": until}
    pickup_at = candidate["route_plan"]["pickup_at"]
    if not is_same_window or pickup_at != start or now >= pickup_at:
        return "PICKUP_INVALID"
    return None


def _find_route_problem(candidate, members, costs):
    """받은 경로를 비용표로 다시 더해 본다. 다른 하차 순서는 찾지 않는다."""
    plan, start = candidate["route_plan"], candidate["pickup_point_id"]
    dropoffs, limits = {}, {}
    for member in members:
        for person in member.party["participants"]:
            dropoffs[person["participant_id"]] = person["dropoff_id"]
            limits[person["participant_id"]] = member.party["detour_limit_seconds"]
    times = {row["participant_id"]: row for row in plan["passenger_times"]}
    if not (
        len(plan["stops"]) == len(plan["legs"]) == len(set(dropoffs.values()))
        and len(plan["passenger_times"]) == len(times)
        and set(times) == set(dropoffs)
    ):
        return "ROUTE_INVALID"

    riding, origin, elapsed, is_over_limit = set(dropoffs), start, 0, False
    for sequence, (stop, leg) in enumerate(zip(plan["stops"], plan["legs"]), 1):
        destination = stop["stop_id"]
        alighting = {pid for pid in riding if dropoffs[pid] == destination}
        cost = costs.get((origin, destination))
        solo_cost = costs.get((start, destination))
        if not alighting or cost is None or solo_cost is None:
            return "ROUTE_INVALID"
        elapsed += cost["duration_seconds"]
        expected_leg = {**cost, "on_board": sorted(riding)}
        expected_stop = {
            "sequence": sequence,
            "stop_id": destination,
            "alight": sorted(alighting),
            "eta": _add_seconds(plan["pickup_at"], elapsed),
        }
        if {**leg, "on_board": sorted(leg["on_board"])} != expected_leg:
            return "ROUTE_INVALID"
        if {**stop, "alight": sorted(stop["alight"])} != expected_stop:
            return "ROUTE_INVALID"
        solo = solo_cost["duration_seconds"]
        detour = max(0, elapsed - solo)
        for pid in alighting:
            row = times[pid]
            stated = row["solo_seconds"], row["pooled_seconds"], row["detour_seconds"]
            if stated != (solo, elapsed, detour):
                return "ROUTE_INVALID"
            is_over_limit = is_over_limit or detour > limits[pid]
        riding -= alighting
        origin = destination
    return "DETOUR_LIMIT" if is_over_limit else None


def _rank(candidate, pair, members):
    """작을수록 먼저다. 작업마다 달라지는 후보 ID는 쓰지 않는다."""
    plan = candidate["route_plan"]
    requested = sorted(member.call["requested_at"] for member in members)
    return (
        -candidate["seat_count"],
        min(member.wait_limit_at for member in members),
        max(row["detour_seconds"] for row in plan["passenger_times"]),
        sum((plan["pickup_at"] - at for at in requested), timedelta()),
        requested,
        pair,
        candidate["pickup_point_id"],
    )


def _has_retryable_pair(result, request, calls, diagnostics):
    excluded = {tuple(sorted(pair)) for pair in request["excluded_combinations"]}
    is_retryable = False
    for row in sorted(result["unevaluated"], key=_pair):
        pair = _pair(row)
        if pair in excluded:
            diagnostics.append(
                Diagnostic("UNEVALUATED", "+".join(pair), "EXCLUDED_COMBINATION")
            )
        elif row["reason"] != "DEADLINE_EXCEEDED" or any(
            call_id not in calls for call_id in pair
        ):
            continue
        elif _has_repeated_person([calls[call_id] for call_id in pair]):
            diagnostics.append(
                Diagnostic("UNEVALUATED", "+".join(pair), "SEAT_COUNT_INVALID")
            )
        else:
            is_retryable = True
    return is_retryable


# ---------- 차량과 칸 ----------


def _find_vehicles(candidate, state, diagnostics, budget):
    pickup_at, seats = candidate["route_plan"]["pickup_at"], candidate["seat_count"]
    calls = {call["call_id"] for call in candidate["calls"]}

    def find_problem(vehicle):
        if vehicle["pickup_point_id"] != candidate["pickup_point_id"]:
            return "POINT_MISMATCH", {
                "required": candidate["pickup_point_id"],
                "actual": vehicle["pickup_point_id"],
            }
        if not vehicle["eligible"] or vehicle["taxi_type"] != "MEDIUM":
            return "VEHICLE_INELIGIBLE", {
                "eligible": vehicle["eligible"],
                "taxi_type": vehicle["taxi_type"],
            }
        if refused := sorted(calls & set(vehicle["refused_calls"])):
            return "DRIVER_REFUSED", {"call_ids": refused}
        if vehicle["free_seats"] < seats:
            return "INSUFFICIENT_SEATS", {
                "required": seats,
                "actual": vehicle["free_seats"],
            }
        if vehicle["eta"] > pickup_at:
            return "ETA_LATE", {
                "required": _format_instant(pickup_at),
                "actual": _format_instant(vehicle["eta"]),
            }
        return None

    usable = _keep_usable(
        candidate, state["vehicles"], "vehicle_id", find_problem, diagnostics, budget
    )
    if not usable:
        diagnostics.append(
            Diagnostic("VEHICLE", candidate["candidate_id"], "NO_ELIGIBLE_VEHICLE")
        )
    usable.sort(key=lambda v: (v["eta"], v["vehicle_id"]))
    return [vehicle["vehicle_id"] for vehicle in usable]


def _find_bays(candidate, state, diagnostics, budget):
    start = candidate["route_plan"]["pickup_at"]
    until = _add_seconds(start, state["required_stop_seconds"])

    def find_problem(bay):
        if bay["pickup_point_id"] != candidate["pickup_point_id"]:
            return "POINT_MISMATCH", {
                "required": candidate["pickup_point_id"],
                "actual": bay["pickup_point_id"],
            }
        if not bay["available"]:
            return "BAY_UNAVAILABLE", {}
        if until is None or bay["free_from"] > start or bay["free_until"] < until:
            return "BAY_WINDOW_SHORT", {
                "required": {
                    "from": _format_instant(start),
                    "seconds": state["required_stop_seconds"],
                },
                "actual": [
                    _format_instant(bay["free_from"]),
                    _format_instant(bay["free_until"]),
                ],
            }
        return None

    usable = _keep_usable(
        candidate, state["bays"], "bay_id", find_problem, diagnostics, budget
    )
    if not usable:
        diagnostics.append(Diagnostic("BAY", candidate["candidate_id"], "NO_FREE_BAY"))
    return [bay["bay_id"] for bay in usable]


def _keep_usable(candidate, resources, id_key, find_problem, diagnostics, budget):
    usable = []
    for resource in budget.watch(sorted(resources, key=lambda r: r[id_key])):
        found = find_problem(resource)
        if found is None:
            usable.append(resource)
            continue
        reason, details = found
        diagnostics.append(
            Diagnostic(
                "VEHICLE" if id_key == "vehicle_id" else "BAY",
                candidate["candidate_id"],
                reason,
                {id_key: resource[id_key], **details},
            )
        )
    return usable


# ---------- 조합 비교 ----------


def _choose_options(options, budget):
    """총인원이 가장 많고, 같으면 순위 목록이 가장 앞선 배정을 고른다.

    호출·참여자·차량·칸을 나누지 않는 묶음끼리는 서로의 선택을 바꾸지 않는다. 따로
    골라 순위대로 합쳐도 전체에서 고른 것과 같다.
    """
    selected = []
    for number, group in enumerate(_split_options(options, budget), 1):
        budget.component = number
        selected += _choose_in_component(group, budget)
    budget.component = None
    return sorted(selected, key=lambda row: row[0].rank)


def _split_options(options, budget):
    """같은 ID를 하나라도 쓰는 후보를 한 묶음으로 잇는다. 묶음도 순위 순이다."""
    options = sorted(options, key=lambda option: option.rank)
    parents = list(range(len(options)))

    def find_root(position):
        while parents[position] != position:
            parents[position] = parents[parents[position]]
            position = parents[position]
        return position

    first_users = {}
    for position, option in enumerate(options):
        budget.check_deadline()
        keys = [("call", i) for i in option.pair]
        keys += [("participant", i) for i in option.people]
        keys += [("vehicle", i) for i in option.vehicles]
        keys += [("bay", i) for i in option.bays]
        for key in budget.watch(keys):
            roots = (
                find_root(first_users.setdefault(key, position)),
                find_root(position),
            )
            parents[max(roots)] = min(roots)
    groups = {}
    for position, option in enumerate(options):
        groups.setdefault(find_root(position), []).append(option)
    return list(groups.values())


def _choose_in_component(options, budget):
    """순위대로 '넣는 쪽'부터 탐색해, 총인원이 같으면 처음 찾은 것이 순위도 앞선다.

    최악의 경우 후보 수에 지수적이라 budget으로 막는다.
    """
    best, best_seats = [], 0

    def explore(rest, chosen, seats):
        nonlocal best, best_seats
        budget.enter(len(chosen))
        if seats > best_seats:
            best, best_seats = chosen, seats
        for position, option in enumerate(rest):
            if seats + _limit_seats(rest[position:], chosen, budget) <= best_seats:
                return
            if _is_assignable([*chosen, option], budget):
                explore(
                    [
                        other
                        for other in budget.watch(rest[position + 1 :])
                        if option.is_compatible(other)
                    ],
                    [*chosen, option],
                    seats + option.candidate["seat_count"],
                )

    explore(options, [], 0)
    vehicles = _match([option.vehicles for option in best], budget)
    bays = _match([option.bays for option in best], budget)
    return list(zip(best, vehicles, bays))


def _limit_seats(rest, chosen, budget):
    """남은 후보로 더 태울 수 있는 인원의 상한. 자원 수와 호출 수로 어림한다."""
    budget.spend()
    calls = {call_id for option in rest for call_id in option.pair}
    slots = len(calls) // 2
    for name in ("vehicles", "bays"):
        used = [getattr(option, name) for option in chosen]
        resources = {r for ids in used for r in budget.watch(ids)}
        resources |= {r for option in rest for r in budget.watch(getattr(option, name))}
        slots = min(slots, len(resources) - len(chosen))
    seats = sorted((o.candidate["seat_count"] for o in rest), reverse=True)
    return sum(seats[:slots])


def _is_assignable(chosen, budget):
    return _can_match([option.vehicles for option in chosen], budget) and _can_match(
        [option.bays for option in chosen], budget
    )


def _match(choices, budget):
    """행마다 서로 다른 ID를 하나씩 준다. 앞 행부터 가장 앞선 ID를 쓴다.

    전부 배정할 수 있는 입력만 받는다.
    """
    chosen = []
    for position, ids in enumerate(choices):
        rest = choices[position + 1 :]
        chosen.append(
            next(
                resource
                for resource in ids
                if resource not in chosen
                and _can_match(
                    [
                        [r for r in budget.watch(row) if r not in (*chosen, resource)]
                        for row in rest
                    ],
                    budget,
                )
            )
        )
    return chosen


def _can_match(choices, budget):
    owner = {}

    def place(row, visited, depth):
        for resource in choices[row]:
            budget.spend(depth)
            if resource in visited:
                continue
            visited.add(resource)
            if resource not in owner or place(owner[resource], visited, depth + 1):
                owner[resource] = row
                return True
        return False

    return all(place(row, set(), 1) for row in range(len(choices)))


def _explain_conflicts(options, selected, diagnostics, budget):
    chosen = [option for option, _, _ in selected]
    chosen_ids = {option.candidate["candidate_id"] for option in chosen}
    for option in budget.watch(options):
        candidate_id = option.candidate["candidate_id"]
        if candidate_id in chosen_ids or not (option.vehicles and option.bays):
            continue
        rivals = [o for o in budget.watch(chosen) if not option.is_compatible(o)]
        if any(not set(o.pair).isdisjoint(option.pair) for o in rivals):
            reason = "CALL_CONFLICT"
        elif rivals:
            reason = "PARTICIPANT_CONFLICT"
        elif not _can_match([o.vehicles for o in [*chosen, option]], budget):
            reason = "VEHICLE_CONFLICT"
        else:
            reason = "BAY_CONFLICT"
        winners = [o.candidate["candidate_id"] for o in rivals or chosen]
        diagnostics.append(
            Diagnostic("SELECTION", candidate_id, reason, {"selected": winners})
        )


# ---------- 공통 ----------


def _pair(row):
    call_ids = row.get("call_ids") or [ref["call_id"] for ref in row.get("calls", [])]
    return tuple(sorted(call_ids))


def _index(rows, key):
    return {row[key]: row for row in rows}


def _add_seconds(start, seconds):
    """날짜로 나타낼 수 없는 값이면 None. 어떤 실제 시각과도 같지 않다."""
    try:
        return start + timedelta(seconds=seconds)
    except OverflowError:
        return None


def _format_instant(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")
