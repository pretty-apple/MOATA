"""택시 수요 인원에서 이미 들어온 호출을 빼고, 앞으로 새로 부를 앱 팀을 만든다.

    새 인원 = 택시 인원 × 앱 비율 - 같은 구간, 같은 격자에서 떠날 실제 일행의 인원

기준 시각까지 요청된 호출만 뺀다. 그 뒤에 온 호출은 전환된 자식이라도 여기서 빼지 않는다.
모르는 칸은 None, 새 팀이 없는 칸은 []이다. 실제 호출의 ID와 내용은 내보내지 않는다.
"""

import math
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from fractions import Fraction

SLOT = timedelta(minutes=5)
LEAD = timedelta(minutes=10)
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
ACTIVE = {"REQUESTED", "PROVISIONAL", "CONFIRMED"}
ENDED = {"BOARDED", "COMPLETED", "CANCELED", "NO_SHOW", "UNMATCHED"}
CALL_FIELDS = {
    "call_id", "parent_call_id", "requested_at", "first_requested_at",
    "leaves_at", "origin", "size", "status",
}  # fmt: skip


def predict(ctx, taxi_people, calls):
    """{(구간 시작, 격자): 새 팀 목록 또는 None}. 쓸 수 없는 입력은 ValueError(사유 코드).

    calls에는 끝난 호출을 포함해 최초 호출까지의 부모가 모두 있어야 한다.
    first_requested_at을 채웠더라도 자식만 넘기면 CALL_CHAIN으로 거부한다.
    """
    _check_context(ctx)
    profile, starts = ctx["profiles"], ctx["starts"]
    cells = {(s, o): i for i, s in enumerate(starts) for o in ctx["origins"]}
    _need(isinstance(taxi_people, dict) and taxi_people.keys() <= cells.keys(), "TAXI_CELL")
    known = _count_known_people(calls, ctx["as_of"], starts)
    result = {}
    for cell, i in cells.items():
        people = taxi_people.get(cell)
        if people is None:
            result[cell] = None
            continue
        _need(type(people) is int and people >= 0, "TAXI_PEOPLE")
        new = max(0, _take_share(people, profile["app_share"]) - known[cell])
        sizes = _split(new, profile["party_weights"])
        pooled = _take_share(len(sizes), profile["pool_rate"])
        result[cell] = [
            {"id": f"{ctx['forecast_id']}:{i}:{cell[1]}:{k}", "size": size, "pool": k < pooled}
            for k, size in enumerate(sizes)
        ]
    return result


def _take_share(count, share):
    """count × share의 반올림(0.5는 올림). 곱셈도 0.5를 더하는 것도 분수로 해 오차가 없다."""
    return math.floor(count * Fraction(str(share)) + Fraction(1, 2))


def _count_known_people(calls, as_of, starts):
    """부모로 이어진 호출은 한 일행이다. 기준 시각까지 온 유효한 마지막 호출로 한 번만 센다."""
    _need(isinstance(calls, (list, tuple)), "CALLS")  # 조회하지 못한 None은 호출 0건이 아니다
    by_id = {}
    for call in calls:
        _check_call(call)
        _need(by_id.setdefault(call["call_id"], call) == call, "CALL_DUPLICATE")
    chains = defaultdict(list)
    for call_id, call in by_id.items():
        root, depth = _find_root(call, by_id)
        _need(call["first_requested_at"] == root["first_requested_at"], "CALL_TIME")
        if call["status"] in ACTIVE and call["requested_at"] <= as_of:  # 최초 요청은 이보다 늦을 수 없다
            chains[root["call_id"]].append((call["requested_at"], depth, call_id))
    known = Counter()
    for chain in chains.values():
        call = by_id[max(chain)[2]]
        i = (call["leaves_at"] - starts[0]) // SLOT
        if 0 <= i < len(starts):
            known[starts[i], call["origin"]] += call["size"]
    return known


def _find_root(call, by_id):
    """(최초 호출, 깊이). 부모가 빠졌으면 같은 일행을 두 번 뺄 수 있어 거부한다."""
    seen = {call["call_id"]}
    while (parent := call["parent_call_id"]) is not None:
        _need(parent in by_id and parent not in seen, "CALL_CHAIN")
        seen.add(parent)
        call = by_id[parent]
    return call, len(seen)


def _split(people, weights):
    """기대 팀 수를 내림한 뒤, 남은 인원을 가장 모자란 크기부터 채운다. 합은 늘 people이다."""
    total = sum(size * Fraction(w) for size, w in enumerate(weights, 1))
    expected = [people * Fraction(w) / total for w in weights]
    counts = [int(e) for e in expected]
    left = people - sum(size * n for size, n in enumerate(counts, 1))
    while left:
        size = max(range(1, min(4, left) + 1), key=lambda s: expected[s - 1] - counts[s - 1])
        counts[size - 1] += 1
        left -= size
    return [size for size, n in enumerate(counts, 1) for _ in range(n)]


# 입력 검사 ------------------------------------------------------------------


def _need(ok, code):
    if not ok:
        raise ValueError(code)


def _is_time(value):
    return isinstance(value, datetime) and value.utcoffset() is not None


def _is_text(value):
    return isinstance(value, str) and value != ""


def _is_number(value, most):
    return type(value) in (int, float) and 0 <= value <= most  # NaN도 여기서 걸린다


def _check_context(ctx):
    _need(isinstance(ctx, dict), "CONTEXT")
    as_of, starts = ctx.get("as_of"), ctx.get("starts")
    origins, profile = ctx.get("origins"), ctx.get("profiles")
    _need(_is_text(ctx.get("forecast_id")), "FORECAST_ID")
    _need(_is_time(as_of), "AS_OF")
    _need(
        isinstance(starts, list) and len(starts) == 3 and all(map(_is_time, starts))
        and starts[1] - starts[0] == starts[2] - starts[1] == SLOT,
        "STARTS",
    )  # fmt: skip
    # 첫 구간은 기준 시각 + 10분을 5분 경계로 올림한 시각이다
    _need(
        LEAD <= starts[0] - as_of < LEAD + SLOT and not (starts[0] - EPOCH) % SLOT,
        "STARTS",
    )
    _need(
        isinstance(origins, list) and origins and all(map(_is_text, origins))
        and len(set(origins)) == len(origins),
        "ORIGINS",
    )  # fmt: skip
    _need(isinstance(profile, dict), "PARTY_PROFILE")
    weights = profile.get("party_weights")
    _need(
        _is_number(profile.get("app_share"), 1) and _is_number(profile.get("pool_rate"), 1)
        and isinstance(weights, list) and len(weights) == 4
        and all(_is_number(w, 1e9) for w in weights) and any(weights),
        "PARTY_PROFILE",
    )  # fmt: skip


def _check_call(call):
    _need(isinstance(call, dict) and CALL_FIELDS <= call.keys(), "CALL_FIELDS")
    parent, status = call["parent_call_id"], call["status"]
    _need(_is_text(call["call_id"]) and (parent is None or _is_text(parent)), "CALL_FIELDS")
    _need(_is_text(status) and status in ACTIVE | ENDED, "CALL_STATUS")
    first, requested = call["first_requested_at"], call["requested_at"]
    _need(_is_time(first) and _is_time(requested) and first <= requested, "CALL_TIME")
    _need(parent is not None or first == requested, "CALL_TIME")  # 최초 호출은 두 시각이 같다
    if call["status"] in ACTIVE:
        _need(_is_time(call["leaves_at"]), "CALL_TIME")
        _need(_is_text(call["origin"]), "CALL_ORIGIN")
        _need(type(call["size"]) is int and 1 <= call["size"] <= 4, "CALL_SIZE")
