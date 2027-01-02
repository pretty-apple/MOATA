"""행사 관객이 출발 격자를 떠나는 인원. 승차 지점까지의 보행 시간은 추천 쪽에서 더한다.

퇴장 곡선은 행정동 이동량, 기본 격자 비중은 생활인구에서 학습한 대리값이다. 게이트 실측이 아니다.
"""

import json
from datetime import timedelta
from math import isfinite
from pathlib import Path

MODEL = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
PARK = json.loads(
    Path(__file__).with_name("crowd_egress_olympic_park.json").read_text(encoding="utf-8")
)
INTERVAL = timedelta(minutes=5)
BIN = timedelta(minutes=15)
LEAD = timedelta(minutes=60)  # 곡선의 첫 칸은 종료 60분 전에 시작한다


def left_share(bins, end, at):
    """at까지 나간 관객 비율. 종료 전 조기 퇴장을 포함한다."""
    pos = (at - end + LEAD) / BIN
    if pos <= 0:
        return 0.0
    if pos >= len(bins):
        return 1.0
    i = int(pos)
    return (sum(bins[:i]) + bins[i] * (pos - i)) / sum(bins)


def allocate(n, weights):
    """합이 정확히 n이 되도록 비중대로 나눈다."""
    total = sum(weights.values())
    raw = {g: n * w / total for g, w in weights.items()}
    people = {g: int(v) for g, v in raw.items()}
    rest = n - sum(people.values())
    for g in sorted(raw, key=lambda g: (people[g] - raw[g], g))[:rest]:
        people[g] += 1
    return people


def valid(values):
    return all(isinstance(v, (int, float)) and isfinite(v) and v >= 0 for v in values)


def require_timezone(times):
    if any(t.utcoffset() is None for t in times):
        raise ValueError("TIMEZONE_MISSING")


def grid_weights(ctx):
    weights = ctx["profiles"].get("direction")
    if weights is None:
        # 날씨 없이 쓸 수 있는 학습 평균. 잠실 8칸에만 해당한다
        weights = dict(zip(MODEL["grids"], MODEL["spatial"]["post"]["bias"], strict=True))
    if set(weights) != set(ctx["origins"]):
        raise ValueError("GRID_UNOBSERVED")
    if not valid(weights.values()) or not sum(weights.values()) > 0:
        raise ValueError("DIRECTION_INVALID")
    return weights


def hall_weights(event, origins):
    grid = PARK["halls"].get(event.get("kopis_hall_id"))
    if grid is None:
        raise ValueError("GRID_UNOBSERVED")
    return {g: int(g == grid) for g in origins}


def audience(event):
    n = event.get("attendance")
    if n is None:
        raise ValueError("ATTENDANCE_UNKNOWN")
    if type(n) is not int or n < 0:
        raise ValueError("ATTENDANCE_INVALID")
    return n


def predict(ctx, events):
    """{(start_at, origin): 인원}. 계산할 수 없으면 사유 코드를 담은 ValueError."""
    require_timezone([ctx["as_of"], *ctx["starts"]])
    model = PARK if set(ctx["origins"]) == set(PARK["grids"]) else MODEL
    by_hall = model is PARK and ctx["profiles"].get("direction") is None
    weights = None if by_hall else grid_weights(ctx)
    # 선택값: 출구에서 격자까지 관측한 지연(초). 승차장까지의 시간은 넣지 않는다
    delays = ctx["profiles"].get("exit_delay_sec") or {}
    if not valid(delays.values()):
        raise ValueError("EXIT_DELAY_INVALID")
    if len({e["id"] for e in events}) != len(events):
        raise ValueError("EVENT_DUPLICATE")

    exits = {(s, g): 0 for s in ctx["starts"] for g in ctx["origins"]}
    gate = {(s, g): s - timedelta(seconds=delays.get(g, 0)) for s, g in exits}
    edges = {t for start in gate.values() for t in (start, start + INTERVAL)}
    for event in events:
        ends = event.get("end_samples")
        if not ends:
            raise ValueError("EVENT_END_UNKNOWN")
        require_timezone(ends)
        bins = model["flow"].get("per_10k" if event["kind"] == "BASEBALL" else "show")
        if bins is None:
            raise ValueError("EVENT_KIND_UNSUPPORTED")
        left = {t: sum(left_share(bins, end, t) for end in ends) / len(ends) for t in edges}
        if len(set(left.values())) == 1:
            continue  # 이 구간에 나갈 사람이 없으니 관객 수를 몰라도 0명이다
        people = allocate(
            audience(event), hall_weights(event, ctx["origins"]) if by_hall else weights
        )
        # 누적 인원의 차이로 계산해야 구간을 이어 붙여도 관객 수가 보존된다
        for (s, g), start in gate.items():
            exits[s, g] += round(people[g] * left[start + INTERVAL]) - round(people[g] * left[start])
    return exits
