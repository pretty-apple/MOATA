"""당일 새벽에 하는 시간별 수요 예측: 동마다 차로 떠날 사람 수 → 택시 승차 건수.

김민성이 만든 모델_코드(forecast.py, taxi.py)의 학습·환산 부분을 옮겼다. 원본 자료로
특징을 만드는 부분은
원본이 있는 컴퓨터에서만 돌아가서 옮기지 않았고, 이미 만든 songpa_features.csv를 읽는다.
경기 시작 뒤에만 알 수 있는 live_ 열은 쓰지 않는다.
"""

from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

STADIUM, PARK = "11710670", "11710566"  # 잠실2동, 오륜동
TEST_FROM, KNOWN_UNTIL = date(2025, 7, 1), "2025-07"
GAP = 35  # 이동 자료는 가장 늦을 때 35일 뒤에 공개된다
CORE = [
    "hour",
    "weekday",
    "is_off",
    "is_tomorrow_off",
    "day_type",
    "off_run",
    "typical",
    "quiet",
    "baseball_extra",
    "baseball_extra_crowd",
    "show_extra",
    "park_extra",
    "trend",
    "baseball_count",
    "baseball_min_to_start",
    "show_people",
    "show_people_ending_now",
    "show_people_ended_1h_ago",
    "show_min_to_end",
    "basketball_min_to_start",
    "park_show_people_ending_now",
    "park_show_min_to_end",
    "park_show_people",
    "park_show_people_ended_1h_ago",
]
WIDE = [
    *CORE,
    "dong_no",
    "month",
    "day_of_year",
    "lag1",
    "lag2",
    "lag3",
    "lag4",
    "lag_std",
    "lag_mean",
    "week8",
    "usual_car",
]
HOLIDAYS_2025 = {
    date.fromisoformat(x)
    for x in """
2025-01-01 2025-01-27 2025-01-28 2025-01-29 2025-01-30 2025-03-01 2025-03-03 2025-05-05
    2025-05-06 2025-06-03
2025-06-06 2025-08-15 2025-10-03 2025-10-05 2025-10-06 2025-10-07 2025-10-08 2025-10-09
    2025-12-25
""".split()
}
# 자정을 넘긴 이동이 원본에 빠져 있어 21~23시는 이 비율만 잡혔다 (평일, 금·토,
# 일·공휴일)
CAPTURED = {
    21: (0.949, 0.940, 0.943),
    22: (0.828, 0.763, 0.783),
    23: (0.367, 0.308, 0.343),
}
BASEBALL_HOURS = 2, 8


def read_rides(path):
    return pd.read_csv(path, encoding="utf-8-sig", dtype={"dong": str})


def filter_known_rows(rows):
    """예측하는 날에 이미 공개된 자료만 남긴다."""
    return rows[rows.date < (TEST_FROM - timedelta(GAP)).isoformat()]


def predict_with_trees(train, test):
    from sklearn.ensemble import ExtraTreesRegressor

    model = ExtraTreesRegressor(
        100, min_samples_leaf=5, max_features=1.0, n_jobs=-1, random_state=0
    )
    model.fit(train[CORE], train.car_people - train.start_from)
    return np.maximum(test.start_from + model.predict(test[CORE]), 0)


def predict_with_boosting(train, test):
    import lightgbm as lgb

    model = lgb.LGBMRegressor(
        objective="regression_l1",
        num_leaves=31,
        learning_rate=0.08,
        n_estimators=180,
        max_bin=63,
        min_child_samples=40,
        subsample=0.8,
        subsample_freq=1,
        colsample_bytree=0.7,
        random_state=0,
        verbose=-1,
    )
    model.fit(
        train[WIDE],
        train.car_people - train.start_from,
        categorical_feature=["dong_no"],
    )
    return np.maximum(test.start_from + model.predict(test[WIDE]), 0)


def predict_people(train, test):
    """동별 모델과 전체 모델과 평소 값을 섞는다.

    행사가 몰리는 두 동은 동별 모델만 쓴다.
    """
    single = pd.concat(
        [
            predict_with_trees(train[train.dong == d], test[test.dong == d])
            for d in sorted(test.dong.unique())
        ]
    )
    mixed = (
        0.4 * single.loc[test.index]
        + 0.4 * predict_with_boosting(train, test)
        + 0.2 * test.typical
    )
    return mixed.where(~test.dong.isin([STADIUM, PARK]), single)


def get_weekday_kind(dates):
    days = pd.to_datetime(dates)
    return np.where(days.dt.date.isin(HOLIDAYS_2025), 6, days.dt.weekday)


def get_captured_rate(rows):
    kind = get_weekday_kind(rows.date)
    group = np.select([kind == 6, kind >= 4], [2, 1], 0)
    result = np.ones(len(rows))
    for hour, rates in CAPTURED.items():
        at = (rows.hour == hour).to_numpy()
        result[at] = np.array(rates)[group[at]]
    return result


def calculate_daily_levels(rides, weekday_x, game_days):
    """동마다 하루 기본 승차 건수와, 잠실2동 야구 날에 더할 건수.

    2025년 상반기 자료만 쓴다.
    """
    calendar = pd.DataFrame(
        {"date": pd.date_range("2025-01-01", "2025-12-31").strftime("%Y-%m-%d")}
    )
    calendar["month"] = calendar.date.str[:7]
    calendar["x"] = weekday_x[get_weekday_kind(calendar.date)]
    calendar["games"] = calendar.date.isin(game_days).astype(int)
    months = calendar.groupby("month")[["x", "games"]].sum()
    months = months[months.index < KNOWN_UNTIL]
    known = (
        rides[rides.month < KNOWN_UNTIL]
        .pivot(index="month", columns="dong", values="rides")
        .loc[months.index]
    )
    level = known.sum() / months.x.sum()
    level[STADIUM], per_game = np.linalg.lstsq(
        months.to_numpy(float), known[STADIUM].to_numpy(), rcond=None
    )[0]
    return level, per_game


def calculate_part_of_day(values, rows):
    return values / values.groupby([rows.date, rows.dong]).transform("sum")


def convert_to_taxi(rows, level, per_game, weekday_x, hour_rate):
    """rows에는 predicted와 quiet가 있어야 한다.

    하루 합계를 정한 뒤 예측 인원 모양대로 시간에 나눈다.
    """
    game = (rows.dong == STADIUM) & (rows.baseball_count > 0)
    seen = get_captured_rate(rows)
    people, quiet = rows.predicted / seen, rows.quiet / seen
    share = calculate_part_of_day(
        people.where(~game, quiet) * hour_rate.loc[rows.hour % 24].to_numpy(), rows
    )
    after = game & (-rows.baseball_min_to_start / 60).between(*BASEBALL_HOURS)
    more = (people - quiet).clip(lower=1e-6).where(after, 0)
    usual = (
        level.loc[rows.dong].to_numpy() * weekday_x[get_weekday_kind(rows.date)] * share
    )
    return people, usual + per_game * calculate_part_of_day(more, rows).fillna(0)


def calculate_monthly_error(rows, rides):
    """동별 월 합계가 실제 택시 승차와 몇 % 다른지.

    시간별 실제 자료는 없어서 월 합계만 확인한다.
    """
    month = rows.date.str[:7]
    found = rows.taxi_rides.groupby([rows.dong, month]).sum().unstack()
    days = rows.groupby(month).date.nunique()
    length = pd.Series({m: pd.Period(m).days_in_month for m in days.index})
    real = (
        rides.pivot(index="dong", columns="month", values="rides")[days.index]
        * days
        / length
    )
    return float((found - real).abs().to_numpy().sum() / real.to_numpy().sum() * 100)


def run_hourly(data, tables, rides_file, output):
    data, tables = Path(data), Path(tables)
    rows = read_rides(data / "songpa_features.csv")
    test = rows[rows.split == "test"].copy()
    test["predicted"] = predict_people(filter_known_rows(rows), test).round()
    rides = read_rides(rides_file)
    weekday_x = read_rides(tables / "요일.csv").rides_x.to_numpy()
    hour_rate = read_rides(tables / "시간대.csv").set_index("hour").taxi_rides_per_100
    events = read_rides(data / "events.csv")
    level, per_game = calculate_daily_levels(
        rides, weekday_x, set(events.date[events.kind == "baseball"])
    )
    test["people"], test["taxi_rides"] = convert_to_taxi(
        test, level, per_game, weekday_x, hour_rate
    )
    result = test[
        ["date", "hour", "dong", "car_people", "usual_car", "typical", "predicted"]
    ].assign(people=test.people.round(), taxi_rides=test.taxi_rides.round(1))
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    result.to_csv(output, index=False, encoding="utf-8-sig")
    for name, part in (
        ("송파구 전체", result),
        ("잠실2동", result[result.dong == STADIUM]),
    ):
        print(
            name,
            "MAE(명)",
            {
                c: round(float((part[c] - part.car_people).abs().mean()), 1)
                for c in ("usual_car", "typical", "predicted")
            },
        )
    print("택시 월 합계 오차(%)", round(calculate_monthly_error(test, rides), 2))
