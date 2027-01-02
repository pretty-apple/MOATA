"""행사가 끝날 때 10분마다 나올 사람과 택시를 탈 사람을 계산한다.

나올 사람은 관중 수에서, 택시를 탈 사람은 시간별 모델(hourly.py)의 승차 건수에서 구한다.
DB를 쓰지 않는다. 행사 목록과 지금 시각을 받아 9.2 응답 모양의 dict를 돌려준다.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from prediction.contract import format_utc

BUCKET = timedelta(minutes=10)
BUCKET_COUNT = 6
HOUR = timedelta(hours=1)
BIG_GAP, CLOSE_GAP = 7, 2


@dataclass(frozen=True)
class Assumptions:
    """근거가 없거나 약한 값은 모두 여기에 둔다. 바꿀 때는 이곳만 고친다."""

    # 끝나기 전 한 시간에 나오는 비율. 야구 값은 우리 자료에서 그 시간에 지하철을 탄
    # 비율(7점 차 이상 14경기 8.5%, 2점 차 이하 52경기 6.7%)을 그대로 옮긴 것이다
    early_big_gap: float = 0.085
    early_close_gap: float = 0.067
    early_other_game: float = 0.076  # 위 두 값의 가운데
    early_show: float = 0.02  # 공연. 근거 없음
    early_minutes: int = 60
    # 끝난 뒤 모두 나오는 데 걸리는 시간. 근거 없음
    clear_minutes_game: int = 60
    clear_minutes_show: int = 40
    # 택시 승차 한 건에 타는 사람. 시간별 모델은 건수만 알려 준다. 근거 없음
    people_per_ride: float = 1.5


ASSUMED = Assumptions()


@dataclass(frozen=True)
class Session:
    event_session_id: str
    name: str
    kind: str  # BASEBALL · CONCERT · FAN_MEETING
    attendance: int
    expected_end_at: datetime
    score_gap: int | None = None
    inning: int | None = None


@dataclass(frozen=True)
class HourlyRides:
    """한 시간 동안 행사 때문에 늘어날 택시 승차 건수."""

    start_at: datetime
    rides: float


def get_early_share(session: Session, assumed: Assumptions = ASSUMED) -> float:
    if session.kind != "BASEBALL":
        return assumed.early_show
    if session.score_gap is None:
        return assumed.early_other_game
    if session.score_gap >= BIG_GAP:
        return assumed.early_big_gap
    if session.score_gap <= CLOSE_GAP:
        return assumed.early_close_gap
    return assumed.early_other_game


def calculate_left_share(
    session: Session, at: datetime, assumed: Assumptions = ASSUMED
) -> float:
    """그 시각까지 나온 사람의 비율(0~1).

    끝나기 전에는 끝에 가까울수록 많이 나오고, 끝난 직후에 가장 많다가 줄어든다.
    """
    early = get_early_share(session, assumed)
    minutes = (at - session.expected_end_at).total_seconds() / 60
    if minutes < 0:
        passed = max(0.0, 1 + minutes / assumed.early_minutes)
        return early * passed**2
    clear = (
        assumed.clear_minutes_game
        if session.kind == "BASEBALL"
        else assumed.clear_minutes_show
    )
    left = max(0.0, 1 - minutes / clear)
    return early + (1 - early) * (1 - left**2)


def calculate_rides(
    session: Session,
    sessions: list[Session],
    hours: list[HourlyRides],
    at: datetime,
    assumed: Assumptions = ASSUMED,
) -> float:
    """그 시각까지 이 행사 사람이 탈 택시 승차 건수.

    한 시간 값을 그 시간에 나오는 사람의 모양대로 나눈다. 모두 끝난 뒤의 시간은 남아
    있던 사람이 타는 것이라, 시간은 고르게 행사는 관중 수대로 나눈다.
    """
    last_end = max(s.expected_end_at for s in sessions)
    total = 0.0
    for hour in hours:
        until = min(at, hour.start_at + HOUR)
        if until <= hour.start_at:
            continue

        def leaving(one, end, start=hour.start_at):
            return one.attendance * (
                calculate_left_share(one, end, assumed)
                - calculate_left_share(one, start, assumed)
            )

        everyone = sum(leaving(s, hour.start_at + HOUR) for s in sessions)
        if hour.start_at >= last_end or everyone <= 0:
            crowd = sum(s.attendance for s in sessions)
            part = (until - hour.start_at) / HOUR * session.attendance / crowd
        else:
            part = leaving(session, until) / everyone
        total += hour.rides * part
    return total


def split_people(people: int, shares: dict[str, float]) -> dict[str, int]:
    """사람 수를 비율대로 나눈다. 반올림해도 합은 처음 수와 같다."""
    total = sum(shares.values())
    if total <= 0 or min(shares.values()) < 0:
        raise ValueError("나누는 비율은 0 이상이고 합이 0보다 커야 합니다")
    exact = {key: people * share / total for key, share in shares.items()}
    parts = {key: int(value) for key, value in exact.items()}
    by_rest = sorted(exact, key=lambda key: parts[key] - exact[key])
    for key in by_rest[: people - sum(parts.values())]:
        parts[key] += 1
    return parts


def list_reasons(session: Session, now: datetime) -> list[str]:
    """화면에 보여 줄 판단 이유. 모르는 값은 말하지 않는다."""
    reasons = []
    if session.kind == "BASEBALL" and session.score_gap is not None:
        reasons.append(f"{session.score_gap}점 차")
    if now < session.expected_end_at:
        minutes = max(1, round((session.expected_end_at - now).total_seconds() / 60))
        if session.kind == "BASEBALL" and session.inning is not None:
            reasons.append(f"{session.inning}회 진행 중")
        reasons.append(f"약 {minutes}분 뒤 종료 예상")
    else:
        reasons.append("행사가 끝남")
    return reasons


def forecast_egress(
    sessions: list[Session],
    hours: list[HourlyRides],
    zone_shares: dict[str, dict[str, float]],
    now: datetime,
    is_replay: bool,
    assumed: Assumptions = ASSUMED,
) -> dict:
    """앞으로 60분의 예측. 첫 구간은 지금이 들어 있는 10분이다.

    zone_shares는 행사 ID마다 {승차장 ID: 비율}이다.
    """
    first = now.replace(minute=now.minute // 10 * 10, second=0, microsecond=0)
    starts = [first + BUCKET * n for n in range(BUCKET_COUNT)]
    zones: dict[str, list[int]] = {}
    items = []
    for session in sessions:
        # 누적 인원을 반올림한 뒤 빼야 구간을 모두 더했을 때 관중 수를 넘지 않는다
        edges = [*starts, starts[-1] + BUCKET]
        left = [
            round(session.attendance * calculate_left_share(session, at, assumed))
            for at in edges
        ]
        taken = [
            round(
                assumed.people_per_ride
                * calculate_rides(session, sessions, hours, at, assumed)
            )
            for at in edges
        ]
        buckets = []
        for n, start in enumerate(starts):
            taxi = taken[n + 1] - taken[n]
            buckets.append(
                {
                    "from": format_utc(start),
                    "leaving_people": left[n + 1] - left[n],
                    "taxi_people": taxi,
                }
            )
            split = split_people(taxi, zone_shares[session.event_session_id])
            for zone, people in split.items():
                zones.setdefault(zone, [0] * BUCKET_COUNT)[n] += people
        items.append(
            {
                "event_session_id": session.event_session_id,
                "name": session.name,
                "expected_end_at": format_utc(session.expected_end_at),
                "reasons": list_reasons(session, now),
                "buckets": buckets,
            }
        )
    return {
        "computed_at": format_utc(now),
        "is_replay": is_replay,
        "sessions": items,
        "zones": [
            {
                "pickup_zone_id": zone,
                "buckets": [
                    {"from": format_utc(start), "taxi_people": people}
                    for start, people in zip(starts, counts)
                ],
            }
            for zone, counts in zones.items()
        ],
    }
