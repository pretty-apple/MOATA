"""행사 하루에 늘어나는 택시 승차(event_day.py)."""

import pytest

pd = pytest.importorskip("pandas")

from prediction import hourly  # noqa: E402
from prediction.event_day import predict_event_taxi  # noqa: E402

DAY = "2024-08-03"


@pytest.fixture
def predict(tmp_path, monkeypatch):
    """야구 하루에 더할 건수를 정해 두고 만든 작은 자료로 예측한다."""
    monkeypatch.setattr(
        hourly, "predict_with_trees", lambda train, test: test.car_people
    )

    def save(name, **columns):
        pd.DataFrame(columns).to_csv(tmp_path / name, index=False)

    def run(per_game):
        games = {4: 3, 5: 10, 6: 6}
        months = pd.period_range("2025-01", "2025-06", freq="M")
        save("요일.csv", rides_x=[1] * 7)
        save("시간대.csv", hour=range(24), taxi_rides_per_100=[5] * 24)
        save(
            "events.csv",
            date=[
                f"2025-{m:02}-{d:02}" for m, n in games.items() for d in range(1, n + 1)
            ],
            kind="baseball",
        )
        save(
            "rides.csv",
            month=months.astype(str),
            dong=hourly.STADIUM,
            rides=[
                100 * m.days_in_month + per_game * games.get(m.month, 0) for m in months
            ],
        )
        save(
            "songpa_features.csv",
            date=DAY,
            dong=hourly.STADIUM,
            hour=range(24),
            quiet=100,
            car_people=[100] * 21 + [400, 200, 100],
            baseball_count=1,
            baseball_min_to_start=[(18 - h) * 60 for h in range(24)],
        )
        return predict_event_taxi(tmp_path, tmp_path, tmp_path / "rides.csv", DAY)

    return run


def test_event_taxi_adds_up_to_rides_per_game(predict):
    assert predict(50).event_taxi.sum() == pytest.approx(50)


def test_event_taxi_is_never_negative(predict):
    # 월 승차 건수가 모두 양수여도 야구 하루에 더할 건수는 음수로 구해질 수 있다
    result = predict(-10)
    assert (result.usual_taxi > 0).all()
    assert (result.event_taxi == 0).all()
