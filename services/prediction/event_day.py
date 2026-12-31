"""행사 하루에 늘어나는 택시 승차를 시간별 모델(hourly.py)로 구한다.

그날을 학습에서 빼고 예측한다. 결과는 scenarios.py에 옮겨 적어, 서버가 학습 자료와
학습 라이브러리 없이도 쓸 수 있게 한다.
"""

from pathlib import Path

from prediction import hourly


def predict_event_taxi(data: Path, tables: Path, rides_file: Path, day: str):
    """잠실2동의 시간별 표. event_taxi는 행사 때문에 늘어난 승차 건수다."""
    rows = hourly.read_rides(data / "songpa_features.csv")
    rows = rows[rows.dong == hourly.STADIUM]
    test = rows[rows.date == day].copy()
    if test.empty or not (test.baseball_count > 0).any():
        raise ValueError(f"야구가 있는 날이 아닙니다: {day}")
    train = hourly.filter_known_rows(rows)
    test["predicted"] = hourly.predict_with_trees(train[train.date != day], test)
    rides = hourly.read_rides(rides_file)
    weekday_x = hourly.read_rides(tables / "요일.csv").rides_x.to_numpy()
    rates = hourly.read_rides(tables / "시간대.csv").set_index("hour")
    events = hourly.read_rides(data / "events.csv")
    level, per_game = hourly.calculate_daily_levels(
        rides, weekday_x, set(events.date[events.kind == "baseball"])
    )
    rest = weekday_x, rates.taxi_rides_per_100
    # 야구 날에 더할 건수(per_game)는 음수로도 구해질 수 있어, 뺀 값은 0에서 막는다
    _, everyone = hourly.convert_to_taxi(test, level, per_game, *rest)
    _, usual = hourly.convert_to_taxi(test, level, 0, *rest)
    return test[["hour", "quiet", "car_people", "predicted"]].assign(
        usual_taxi=usual, event_taxi=(everyone - usual).clip(lower=0)
    )
