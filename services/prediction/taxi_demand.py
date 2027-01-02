"""잠실 8격자의 5분 구간별 택시 인원. 앱 밖 수요까지 포함한 참고값이다.

    평시 승차(요일·시각) ─────────────┐
    경기·공연 증가분(잠실 공연은 퇴장 시각 반영) ─┴→ × 건당 인원 × 격자 몫 → 격자별 인원

잠실 평시와 야구 계수는 movement.json에서 옮겼다. 잠실 공연은 ml/train_jamsil_shows.py로 학습한다.
잠실 공연은 5분 퇴장 인원에 차 이동 비율과 한국 시각별 택시 승차율, 총량 보정값을 곱한다.
격자 몫은 500m 칸의 건수를 그 안의 대상 격자끼리만 나눈 값이다. 대상이 아닌 격자의 몫을 따로 빼지 않는다.
평시 인구는 행사 이탈 인원에 없으므로 행사 증가분만 이탈 인원을 넘지 않게 한다.
이탈 인원은 상한으로만 쓴다. 비중에 곱하면 한 격자의 미상 여부가 다른 격자의 몫을 바꾼다.
"""

import json
from datetime import datetime, timedelta, timezone
from math import inf
from pathlib import Path

from prediction import crowd_egress

PACK = json.loads(Path(__file__).with_name("taxi_demand.json").read_text(encoding="utf-8"))
PARK = json.loads(
    Path(__file__).with_name("taxi_demand_olympic_park.json").read_text(encoding="utf-8")
)
KST = timezone(timedelta(hours=9))
STEP = timedelta(minutes=5)
BIN = 15
OFFSETS = range(-60, 120, BIN)  # 행사 종료 기준, 학습한 칸의 시작(분)
KERNELS = {"BASEBALL": ("per_10k",), "CONCERT": ("show_taxi", "show_per_10k", "show")}


def exposure(offset, minutes):
    """종료 offset분 뒤부터 minutes분 동안이 학습한 각 칸을 덮는 비율."""
    return [max(0, min(offset + minutes, t + BIN) - max(offset, t)) / BIN for t in OFFSETS]


def regular_rides(start, pack=PACK):
    """평시 5분 승차 건수. 구간은 5분 경계라 한 시간 안에 있다."""
    t = start.astimezone(KST)
    return pack["taxi"]["background"][str(t.weekday())][str(t.hour)] / 12


def event_rides(event, start, pack=PACK):
    """한 행사가 평시에 더하는 5분 승차 건수. 종료 후보들의 평균이다."""
    name = next((k for k in KERNELS.get(event["kind"], ()) if k in pack["taxi"]), None)
    if name is None:
        raise ValueError("EVENT_KIND_UNSUPPORTED")
    ends = event.get("end_samples")
    if not ends or not all(map(_aware, ends)):
        raise ValueError("END_SAMPLES_MISSING")
    model = pack["taxi"][name]
    kernel = crowd_egress.MODEL["flow"]["show"] if name == "show_taxi" else model
    amount = sum(
        share * n
        for end in ends
        for share, n in zip(exposure((start - end).total_seconds() / 60, 5), kernel, strict=True)
    ) / len(ends)
    if name == "show" or not amount:  # 예전 show 계수는 관객 수와 무관하게 학습했다
        return amount
    if not _number(event.get("attendance"), 0):
        raise ValueError("ATTENDANCE_MISSING")
    if name == "show_taxi":
        leaving = amount * event["attendance"] / sum(kernel)
        rate = model["rides_per_100"][start.astimezone(KST).hour]
        return leaving * model["car_share"] * rate / 100 * model["scale"]
    return amount * event["attendance"] / 10000


def predict(ctx, events, exits):
    """{(구간 시작, 격자): 택시 인원}. 계산할 근거가 없으면 사유 코드를 담은 ValueError.

    이탈 인원이 None인 칸은 그 칸만 None이다. 키가 없거나 값이 잘못되면 EXITS_MISSING이다.
    """
    starts, origins, profiles = ctx["starts"], ctx["origins"], ctx["profiles"]
    share, size = profiles.get("district_share"), profiles.get("people_per_ride")
    pack = next((p for p in (PACK, PARK) if sorted(origins) == sorted(p["grids"])), None)
    if pack is None:
        raise ValueError("ORIGINS_UNSUPPORTED")
    if (
        len(starts) != 3
        or not all(map(_aware, starts))
        or starts[0].timestamp() % STEP.total_seconds()
        or any(t != starts[0] + i * STEP for i, t in enumerate(starts))
    ):
        raise ValueError("STARTS_INVALID")
    if starts[0].astimezone(KST).date().isoformat() < pack["taxi"]["apply_from"]:
        raise ValueError("MODEL_AFTER_EVENT")
    if not _number(share, 0) or share > 1:
        raise ValueError("DISTRICT_SHARE")
    if not _number(size, 0) or not size:
        raise ValueError("PEOPLE_PER_RIDE")
    if len({e["id"] for e in events}) != len(events):
        raise ValueError("EVENT_DUPLICATE")

    weights = pack["spatial_taxi"]
    result = {}
    for start in starts:
        leaving = {g: exits.get((start, g), -1) for g in origins}
        if not all(n is None or (type(n) is int and n >= 0) for n in leaving.values()):
            raise ValueError("EXITS_MISSING")
        regular = regular_rides(start, pack) * size * share
        extra = sum(event_rides(e, start, pack) for e in events) * size * share
        base = _split(round(regular), weights)
        riders = _allocate(round(regular + extra) - round(regular), leaving, weights)
        result.update(
            {(start, g): None if n is None else base[g] + riders[g] for g, n in leaving.items()}
        )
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
    """행사 승객을 택시 비중으로 나누고, 이탈 인원을 넘는 몫은 남은 격자로 넘긴다.

    처음에는 이탈 인원이 0인 격자까지 모두 넣어 나누고, 확정된 상한을 넘은 몫만 다시 나눈다.
    이탈 인원 0과 미상(None)은 다른 정보라 다르게 다룬다.
    - 0이나 작은 값: 그 격자에서 탈 수 없다는 근거가 있으므로 넘는 몫을 남은 격자로 넘긴다.
    - 미상: 넘길 근거가 없으므로 상한 없이 제 몫을 떼어 둔다. 미상 격자에 제 몫만큼의 이탈
      인원이 있을 때와 다른 격자의 값이 같고, 실제 이탈 인원이 더 적으면 그만큼 적게 나온다.
    비중이 0인 격자는 받지 않는다. 받을 격자가 없으면 남은 승객은 배분하지 않는다.
    """
    limit = {g: inf if leaving[g] is None else leaving[g] for g in weights}
    result = {g: min(v, limit[g]) for g, v in _split(n, weights).items()}
    # 한 명씩 넘기면 다른 격자끼리 받는 순서가 미상 격자와 무관해서, 미상이 된다고 늘지 않는다
    for _ in range(n - sum(result.values())):
        free = [g for g in weights if weights[g] and result[g] < limit[g]]
        if not free:
            break
        result[max(free, key=lambda g: weights[g] / (2 * result[g] + 1))] += 1
    return result
