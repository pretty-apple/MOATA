"""기준 시각까지 알 수 있는 정보만으로 회차별 종료 시각 분포를 만든다."""

import json
import logging
import math
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

log = logging.getLogger(__name__)
KST = timezone(timedelta(hours=9))
KINDS = {"BASEBALL", "CONCERT", "FAN_MEETING", "OTHER"}
NOT_HELD = {"CANCELLED", "CANCELED", "POSTPONED"}
STATE = ("inning", "bottom", "outs", "bases", "home", "away", "balls", "strikes", "pitch_no")
PACE_WINDOW = 20
PACE_MIN = 10
FEATURES = 18  # features()가 내는 값의 수
BANDS = {str(i) for i in range(1, 10)}
LIMIT = 1000  # 계수·평균·오차(분)의 절댓값 상한. 유한해도 날짜 계산이 넘치는 값을 막는다


def _numbers(values):
    # NaN과 무한대는 비교가 거짓이라 함께 걸러진다
    return isinstance(values, list) and all(type(v) in (int, float) and abs(v) <= LIMIT for v in values)


def _linear_ok(part, size):
    return (
        isinstance(part, dict) and _numbers([part.get("bias")])
        and all(_numbers(part.get(k)) and len(part[k]) == size for k in ("mean", "coef"))
        and isinstance(part.get("errors"), dict) and part["errors"].keys() <= BANDS
        and all(_numbers(e) and e for e in part["errors"].values())
    )


def _date_ok(text):
    try:
        return date.fromisoformat(text).isoformat() == text  # 문자열로 비교하므로 YYYY-MM-DD만 받는다
    except (TypeError, ValueError):
        return False


def checked(pack):
    """예측에 필요한 구조·개수·유한성을 갖춘 계수만 그대로 돌려준다."""
    if not (
        _linear_ok(pack, FEATURES) and pack["errors"].keys() == BANDS and _date_ok(pack.get("trained_through"))
        and (pack.get("pace") is None or _linear_ok(pack["pace"], 1))
    ):
        raise ValueError("MODEL_PACK")
    return pack


@lru_cache
def model():
    text = Path(__file__).with_name("event_pitch.json").read_text(encoding="utf-8")
    try:
        pack = json.loads(text)
    except RecursionError as e:  # 지나치게 중첩된 JSON. 해석 밖의 재귀 오류는 숨기지 않는다
        raise ValueError("MODEL_PACK") from e
    return checked(pack)


def features(state, park):
    values = [state.get(k) for k in STATE]
    if any(type(v) is not int or v < 0 for v in values):
        raise ValueError("PITCH_STATE")
    inning, bottom, outs, bases, h, a, balls, strikes, n = values
    if not inning or not n or bottom > 1 or outs > 2 or bases > 7 or balls > 3 or strikes > 2:
        raise ValueError("PITCH_STATE")
    progress = (inning - 1) * 6 + bottom * 3 + outs
    late = min(progress / 54, 1)
    gap = h - a
    return [
        n,
        progress,
        bottom,
        outs,
        bases.bit_count(),
        int(bool(bases & 4)),
        balls,
        strikes,
        h + a,
        gap,
        abs(gap),
        int(park == "잠실"),
        max(0, progress - 54),
        int(gap > 0) * late**3,
        int(gap == 0) * late**4,
        int(abs(gap) == 1) * late**3,
        late * (n - 6 * progress),
        max(0, progress - 48),
    ]


def linear(pack, x):
    return pack["bias"] + sum(
        (v - m) * w for v, m, w in zip(x, pack["mean"], pack["coef"], strict=True)
    )


def band(state):
    return str(min(state["inning"], 9))


def pace(history, state):
    """현재 투구까지 최근 20구의 투구당 초. 관측 시각이 있는 기록이 10구 미만이면 None."""
    n, now = state["pitch_no"], state.get("observed_at")
    if now is None:
        return None
    seen = {
        p["pitch_no"]: p["observed_at"]
        for p in [*history, state]
        if p.get("observed_at") and not p.get("cancelled")
        and p["observed_at"] <= now and n - PACE_WINDOW < p["pitch_no"] <= n
    }
    times = [seen[k] for k in sorted(seen)]
    if len(times) < PACE_MIN or any(b <= a for a, b in zip(times, times[1:])):
        return None
    return (times[-1] - times[0]).total_seconds() / (max(seen) - min(seen))


def durations(pack, state, park, history=()):
    """(경기 소요 분 후보, 방법). 속도 계수와 관측 시각이 모두 있을 때만 속도를 쓴다."""
    total, errors, method = linear(pack, features(state, park)), pack["errors"], "PITCH_RIDGE"
    extra = pack.get("pace")
    if extra and band(state) in extra["errors"]:
        value = pace(history, state)
        if value is not None:
            total += linear(extra, [value])
            errors, method = extra["errors"], "PITCH_PACE"
    return [total + e for e in errors[band(state)]], method


def _aware(t):
    return isinstance(t, datetime) and t.utcoffset() is not None


def _timed(p):
    return (
        _aware(p.get("observed_at")) and _aware(p.get("received_at"))
        and p["observed_at"] <= p["received_at"]
    )


def _extra(session, key):
    value = session.get(key)
    if value is None:  # 보고된 지연이 없으면 일정 그대로 해석한다
        return timedelta()
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("DELAY")
    return timedelta(minutes=value)


def ends_after(start, minutes, observed_at):
    """관측 순간에는 경기가 진행 중이었으므로 그 이전 종료 후보만 버린다. 학습 평가도 같이 쓴다."""
    return [t for m in minutes if (t := start + timedelta(minutes=m)) > observed_at]


def _pack():
    """계수 파일을 읽지 못하거나 손상됐으면 None. 실패는 캐시되지 않아 파일이 복구되면 다시 쓴다."""
    try:
        return model()
    except (OSError, ValueError):  # JSON·인코딩 오류와 MODEL_PACK은 모두 ValueError다
        log.warning("event_pitch.json을 쓸 수 없어 투구 예측을 건너뜁니다", exc_info=True)
        return None


def _pitch_samples(pack, session, pitch, as_of, delay):
    start = session["starts_at"]
    if start.astimezone(KST).date().isoformat() <= pack["trained_through"]:
        raise ValueError("MODEL_AFTER_EVENT")
    history = [
        p for p in pitch.get("recent") or []
        if _timed(p) and p["received_at"] <= as_of and type(p.get("pitch_no")) is int
    ]
    minutes, method = durations(pack, pitch, session.get("park", "잠실"), history)
    ends = ends_after(start + delay, minutes, pitch["observed_at"])
    if not ends:
        raise ValueError("DURATION_OUT_OF_SUPPORT")
    return ends, method


def predict(session, as_of):
    start, kind, pitch = session.get("starts_at"), session.get("kind"), session.get("pitch")
    confirmed, expected = session.get("confirmed_end_at"), session.get("expected_end_at")
    if not _aware(as_of) or not _aware(start) or any(
        t is not None and not _aware(t) for t in (confirmed, expected)
    ):
        raise ValueError("CLOCK")
    if kind not in KINDS:
        raise ValueError("EVENT_KIND")
    if session.get("status") in NOT_HELD:
        raise ValueError("EVENT_NOT_HELD")
    delay, encore = _extra(session, "delay_min"), _extra(session, "encore_min")
    if kind != "BASEBALL" or (pitch and pitch.get("cancelled")):
        pitch = None

    # 기준 시각 뒤의 확정 종료와 투구는 아직 모르는 정보라 없는 것으로 본다
    if confirmed and confirmed > as_of:
        confirmed = None
    if confirmed or (pitch and _aware(pitch.get("received_at")) and pitch["received_at"] > as_of):
        pitch = None
    # 실제로 쓸 투구만 검증한다. 모델보다 먼저 봐서 잘못된 입력이 모델 손상에 가려지지 않게 한다
    if pitch:
        if not _timed(pitch) or pitch["observed_at"] < start:
            raise ValueError("PITCH_CLOCK")
        features(pitch, session.get("park", "잠실"))

    if confirmed:
        ends, method = [confirmed], "CONFIRMED"
    elif pitch and (pack := _pack()):
        ends, method = _pitch_samples(pack, session, pitch, as_of, delay)
    elif expected:
        ends, method = [expected + delay + encore], "SCHEDULE"
    else:
        raise ValueError("END_UNKNOWN")
    if min(ends) < start:
        raise ValueError("END_RANGE")

    def within(minutes):
        return sum(as_of < t <= as_of + timedelta(minutes=minutes) for t in ends) / len(ends)

    return {**session, "end_samples": sorted(ends), "p5": within(5), "p10": within(10), "method": method}
