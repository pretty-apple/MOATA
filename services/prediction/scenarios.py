"""다시 재생할 지난 행사. 시각은 그날의 실제 시각(UTC)이다."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from prediction.egress import HourlyRides, Session


@dataclass(frozen=True)
class Scenario:
    scenario_id: str
    story_started_at: datetime
    sessions_started_at: datetime
    sessions: tuple[Session, ...]
    # `python -m prediction event_day`의 event_taxi. 그날을 학습에서 빼고 예측한 값이다
    hours: tuple[HourlyRides, ...]
    zone_shares: dict[str, dict[str, float]]
    # 기록으로 확인하지 못한 값. 화면과 문서에 예시라고 적는다
    examples: tuple[str, ...]


def _utc(hour: int, minute: int) -> datetime:
    return datetime(2024, 8, 3, hour, minute, tzinfo=timezone.utc)


def shift_scenario(scenario: Scenario, story_at: datetime, now: datetime) -> Scenario:
    """지난 행사의 시각을 옮긴다. 이야기 속 story_at이 실제 now가 된다."""
    gap = now - story_at
    return replace(
        scenario,
        sessions=tuple(
            replace(s, expected_end_at=s.expected_end_at + gap)
            for s in scenario.sessions
        ),
        hours=tuple(replace(h, start_at=h.start_at + gap) for h in scenario.hours),
    )


# zone_east 말고는 자리만 잡은 이름이다. 승차장이 등록되면 바꾼다
_EVEN = {"zone_east": 1, "zone_example_2": 1, "zone_example_3": 1}

JAMSIL_2024_08_03 = Scenario(
    scenario_id="jamsil-2024-08-03",
    story_started_at=_utc(11, 45),  # 한국 시각 20:45
    sessions_started_at=_utc(9, 0),
    sessions=(
        Session("evs_1", "야구", "BASEBALL", 15527, _utc(12, 25), 10, 9),
        Session("evs_2", "팬미팅", "FAN_MEETING", 10500, _utc(11, 55)),
        Session("evs_3", "콘서트", "CONCERT", 2880, _utc(12, 0)),
    ),
    hours=tuple(
        HourlyRides(_utc(12, 0) + timedelta(hours=n), rides)  # 한국 시각 21시부터
        for n, rides in enumerate((135.6, 118.3, 24.7, 13.3, 25.1, 17.9))
    ),
    zone_shares={"evs_1": _EVEN, "evs_2": _EVEN, "evs_3": _EVEN},
    examples=(
        "야구: 20:45의 점수 차 10점과 9회 (5:15는 최종 점수)",
        "팬미팅: 끝난 시각 20:55, 관중 10,500명 (이틀 합계의 절반)",
        "콘서트: 끝난 시각 21:00 (기사의 약 3시간에서 계산)",
        "승차장마다 똑같이 나눈 비율, zone_example_2와 zone_example_3",
    ),
)

SCENARIOS = {s.scenario_id: s for s in (JAMSIL_2024_08_03,)}
