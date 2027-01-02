"""행사가 끝날 때 나올 사람 예측(9.2)과 지난 행사 시각 옮기기(9.1)."""

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from prediction.__main__ import main
from prediction.egress import (
    ASSUMED,
    HourlyRides,
    Session,
    calculate_left_share,
    calculate_rides,
    forecast_egress,
    list_reasons,
    split_people,
)
from prediction.scenarios import JAMSIL_2024_08_03 as JAMSIL
from prediction.scenarios import shift_scenario

EXAMPLE = Path(__file__).parents[2] / "docs/contracts/examples/egress-forecast.json"
NOW = datetime(2027, 1, 5, 5, 0, tzinfo=timezone.utc)
GAME = Session("evs_1", "야구", "BASEBALL", 15527, NOW + timedelta(minutes=40), 10, 9)
HOURS = [HourlyRides(NOW, 60), HourlyRides(NOW + timedelta(hours=1), 30)]
SHARES = {"evs_1": {"a": 1, "b": 1, "c": 1}}


def total(result, key="leaving_people"):
    return sum(b[key] for s in result["sessions"] for b in s["buckets"])


def test_forecast_covers_next_hour_in_ten_minute_buckets():
    result = forecast_egress([GAME], HOURS, SHARES, NOW + timedelta(minutes=7), True)
    starts = [b["from"] for b in result["sessions"][0]["buckets"]]
    assert starts == [f"2027-01-05T05:{m}0:00Z" for m in range(6)]
    assert result["computed_at"] == "2027-01-05T05:07:00Z"
    assert result["is_replay"] is True
    assert [b["from"] for b in result["zones"][0]["buckets"]] == starts


def test_everyone_leaves_exactly_once():
    people = sum(
        total(forecast_egress([GAME], HOURS, SHARES, NOW + timedelta(hours=h), True))
        for h in range(-1, 3)
    )
    assert people == GAME.attendance


@pytest.mark.parametrize("kind", ["BASEBALL", "CONCERT", "FAN_MEETING"])
def test_left_share_never_goes_back(kind):
    session = replace(GAME, kind=kind)
    shares = [
        calculate_left_share(session, NOW + timedelta(minutes=m))
        for m in range(-120, 240)
    ]
    assert shares == sorted(shares)
    assert (shares[0], shares[-1]) == (0, 1)


def test_big_gap_lets_people_leave_earlier():
    end = GAME.expected_end_at
    shares = [
        calculate_left_share(replace(GAME, score_gap=gap), end)
        for gap in (10, 7, 5, None, 2, 0)
    ]
    assert shares == pytest.approx([0.085, 0.085, 0.076, 0.076, 0.067, 0.067])


def test_zones_add_up_to_sessions():
    result = forecast_egress(
        list(JAMSIL.sessions),
        list(JAMSIL.hours),
        JAMSIL.zone_shares,
        JAMSIL.story_started_at,
        True,
    )
    for n in range(6):
        by_session = sum(s["buckets"][n]["taxi_people"] for s in result["sessions"])
        by_zone = sum(z["buckets"][n]["taxi_people"] for z in result["zones"])
        assert by_session == by_zone


def test_split_people_keeps_total_and_follows_shares():
    assert split_people(10, {"a": 1, "b": 1, "c": 1}) == {"a": 4, "b": 3, "c": 3}
    assert split_people(9, {"a": 2, "b": 1, "c": 0}) == {"a": 6, "b": 3, "c": 0}
    for wrong in ({"a": 0}, {"a": 2, "b": -1}):
        with pytest.raises(ValueError):
            split_people(3, wrong)


def test_reasons_leave_out_unknown_values():
    def reasons(session, now=NOW):
        result = forecast_egress([session], HOURS, SHARES, now, True)
        return result["sessions"][0]["reasons"]

    assert reasons(GAME) == ["10점 차", "9회 진행 중", "약 40분 뒤 종료 예상"]
    unknown = replace(GAME, score_gap=None, inning=None)
    assert reasons(unknown) == ["약 40분 뒤 종료 예상"]
    assert reasons(unknown, NOW + timedelta(hours=1)) == ["행사가 끝남"]
    assert reasons(GAME, NOW + timedelta(hours=1)) == ["10점 차", "행사가 끝남"]


@pytest.mark.parametrize("seconds", [1, 20, 30, 59])
def test_event_is_not_over_until_it_ends(seconds):
    now = GAME.expected_end_at - timedelta(seconds=seconds)
    assert list_reasons(GAME, now) == ["10점 차", "9회 진행 중", "약 1분 뒤 종료 예상"]
    assert list_reasons(GAME, GAME.expected_end_at) == ["10점 차", "행사가 끝남"]


def test_ten_minute_rides_add_up_to_hourly_model():
    sessions, hours = list(JAMSIL.sessions), list(JAMSIL.hours)
    for hour in hours:
        edges = hour.start_at, hour.start_at + timedelta(hours=1)
        before, after = (
            sum(calculate_rides(s, sessions, hours, at) for s in sessions)
            for at in edges
        )
        assert after - before == pytest.approx(hour.rides)


def test_rides_follow_people_leaving_within_the_hour():
    # 5:40에 끝나므로 첫 시간의 승차는 끝난 뒤 20분에 몰린다
    before = calculate_rides(GAME, [GAME], HOURS, GAME.expected_end_at)
    assert before < 60 * 0.2
    # 모두 끝난 뒤의 시간은 고르게 나눈다
    half = calculate_rides(GAME, [GAME], HOURS, NOW + timedelta(minutes=90))
    assert half == pytest.approx(60 + 15)


def test_people_per_ride_is_changed_in_one_place():
    doubled = replace(ASSUMED, people_per_ride=ASSUMED.people_per_ride * 2)
    once = forecast_egress([GAME], HOURS, SHARES, NOW, True)
    twice = forecast_egress([GAME], HOURS, SHARES, NOW, True, doubled)
    assert total(once) == total(twice)
    assert total(once, "taxi_people") == 90
    assert total(twice, "taxi_people") == 180


def test_shift_moves_story_time_to_now():
    # 이야기 21:01(한국)로 넘기면 야구는 24분 뒤에 끝나고 21시대는 1분 전에 시작했다
    story_at = JAMSIL.story_started_at + timedelta(minutes=16)
    moved = shift_scenario(JAMSIL, story_at, NOW)
    assert moved.sessions[0].expected_end_at == NOW + timedelta(minutes=24)
    assert moved.hours[0].start_at == NOW - timedelta(minutes=1)


def test_example_response_is_current(tmp_path):
    """문서의 예시가 지금 계산과 같다. 다르면 egress 명령으로 다시 만든다."""
    made = tmp_path / "result.json"
    args = ["egress", "--started-at", "2027-01-05T05:00:00Z", "--output", str(made)]
    assert main(args) == 0
    made, saved = (json.loads(p.read_text(encoding="utf-8")) for p in (made, EXAMPLE))
    assert made == saved


def test_unknown_scenario_is_refused(tmp_path, capsys):
    out = tmp_path / "result.json"
    args = ["egress", "--scenario", "none", "--started-at", "2027-01-05T05:00:00Z"]
    assert main([*args, "--output", str(out)]) == 1
    assert "없는 시나리오" in capsys.readouterr().err
    assert not out.exists()
