"""잠실 8격자의 5분 구간별 택시 인원. 앱 밖 수요까지 포함한 참고값이다.

    평시 승차(요일·시각) ─────────────┐
    경기·공연 증가분(종료 전후 시각) ─┴→ × 건당 인원 × 격자 몫 → 격자별 인원

taxi_demand.json은 기존 movement.json에서 필요한 계수만 옮긴 것이다. ml/train_taxi_demand.py로 재현한 값이 아니다.
계수의 단위는 행정동의 시간별 승차 건수이고, 5분 값은 시간별 값을 나눈 추정이다.
격자 몫은 500m 칸의 건수를 그 안의 대상 격자끼리만 나눈 값이다. 대상이 아닌 격자의 몫을 따로 빼지 않는다.
평시 인구는 행사 이탈 인원에 없으므로 행사 증가분만 이탈 인원을 넘지 않게 한다.
"""

import json
from datetime import datetime, timedelta, timezone
from math import inf
from pathlib import Path

PACK = json.loads(Path(__file__).with_name("taxi_demand.json").read_text(encoding="utf-8"))
KST = timezone(timedelta(hours=9))
STEP = timedelta(minutes=5)
BIN = 15
OFFSETS = range(-60, 120, BIN)  # 행사 종료 기준, 학습한 칸의 시작(분)
KERNELS = {"BASEBALL": "per_10k", "CONCERT": "show"}


def exposure(offset, minutes):
    """종료 offset분 뒤부터 minutes분 동안이 학습한 각 칸을 덮는 비율."""
    return [max(0, min(offset + minutes, t + BIN) - max(offset, t)) / BIN for t in OFFSETS]


def regular_rides(start):
    """평시 5분 승차 건수. 구간은 5분 경계라 한 시간 안에 있다."""
    t = start.astimezone(KST)
    return PACK["taxi"]["background"][str(t.weekday())][str(t.hour)] / 12


def event_rides(event, start):
    """한 행사가 평시에 더하는 5분 승차 건수. 종료 후보들의 평균이다."""
    if event["kind"] not in KERNELS:
        raise ValueError("EVENT_KIND_UNSUPPORTED")
    ends = event.get("end_samples")
    if not ends or not all(map(_aware, ends)):
        raise ValueError("END_SAMPLES_MISSING")
    kernel = PACK["taxi"][KERNELS[event["kind"]]]
    rides = sum(
        share * n
        for end in ends
        for share, n in zip(exposure((start - end).total_seconds() / 60, 5), kernel, strict=True)
    ) / len(ends)
    if event["kind"] == "CONCERT" or not rides:  # 공연 계수는 관객 수와 무관하게 학습했다
        return rides
    if not _number(event.get("attendance"), 0):
        raise ValueError("ATTENDANCE_MISSING")
    return rides * event["attendance"] / 10000


def predict(ctx, events, exits):
    """{(구간 시작, 격자): 택시 인원}. 계산할 근거가 없으면 사유 코드를 담은 ValueError.

    이탈 인원이 None인 칸은 그 칸만 None이다. 키가 없거나 값이 잘못되면 EXITS_MISSING이다.
    """
    starts, origins, profiles = ctx["starts"], ctx["origins"], ctx["profiles"]
    share, size = profiles.get("district_share"), profiles.get("people_per_ride")
    if sorted(origins) != sorted(PACK["grids"]):
        raise ValueError("ORIGINS_UNSUPPORTED")
    if (
        len(starts) != 3
        or not all(map(_aware, starts))
        or starts[0].timestamp() % STEP.total_seconds()
        or any(t != starts[0] + i * STEP for i, t in enumerate(starts))
    ):
        raise ValueError("STARTS_INVALID")
    if starts[0].astimezone(KST).date().isoformat() < PACK["taxi"]["apply_from"]:
        raise ValueError("MODEL_AFTER_EVENT")
    if not _number(share, 0) or share > 1:
        raise ValueError("DISTRICT_SHARE")
    if not _number(size, 0) or not size:
        raise ValueError("PEOPLE_PER_RIDE")
    if len({e["id"] for e in events}) != len(events):
        raise ValueError("EVENT_DUPLICATE")

    weights = PACK["spatial_taxi"]
    result = {}
    for start in starts:
        leaving = {g: exits.get((start, g), -1) for g in origins}
        known = {g: n for g, n in leaving.items() if n is not None}
        if not all(type(n) is int and n >= 0 for n in known.values()):
            raise ValueError("EXITS_MISSING")
        regular = regular_rides(start) * size * share
        extra = sum(event_rides(e, start) for e in events) * size * share
        base = _split(round(regular), weights)
        # 미상 칸의 행사 승객은 택시 비중만큼 떼어 두고 다른 칸에 넘기지 않는다
        shares = _split(round(regular + extra) - round(regular), weights)
        riders = _allocate(sum(shares[g] for g in known), known, weights)
        result.update({(start, g): base[g] + riders[g] if g in known else None for g in origins})
    return result


def _aware(t):
    return isinstance(t, datetime) and t.utcoffset() is not None


def _number(value, low):
    return type(value) in (int, float) and low <= value < inf


def _split(n, weights):
    """n명을 비중대로 나눈다. 합은 항상 n이다."""
    total = sum(weights.values())
    raw = {g: n * w / total for g, w in weights.items()}
    result = {g: int(v) for g, v in raw.items()}
    for g in sorted(raw, key=lambda g: result[g] - raw[g])[: n - sum(result.values())]:
        result[g] += 1
    return result


def _allocate(n, leaving, weights):
    """행사 승객을 이탈 인원 × 택시 비중으로 나누고, 이탈 인원을 넘는 몫은 남은 격자로 넘긴다."""
    left = min(n, sum(leaving.values()))
    result = dict.fromkeys(leaving, 0)
    while left:
        free = {g: leaving[g] - result[g] for g in leaving if leaving[g] > result[g]}
        for g, v in _split(left, {g: free[g] * weights[g] for g in free}).items():
            v = min(free[g], v)
            result[g] += v
            left -= v
    return result
