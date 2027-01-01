import csv
import json
import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from prediction.taxi_demand import PACK, STEP, event_rides, predict

GRIDS = PACK["grids"]
START = datetime(2026, 9, 4, 12, tzinfo=UTC)  # 금요일 21시(한국). 평시 시간당 88.73건
TRAIN = Path(__file__).parents[2] / "ml/train_taxi_demand.py"


def event(kind="BASEBALL", attendance=20000, ends=(START,), id="E1"):
    return {"id": id, "kind": kind, "attendance": attendance, "end_samples": list(ends)}


def run(events=(), leaving=1000, start=START, exits=None, **profiles):
    starts = [start + i * STEP for i in range(3)]
    ctx = {
        "starts": starts,
        "origins": GRIDS,
        "profiles": {"district_share": 1, "people_per_ride": 1, **profiles},
    }
    if exits is None:
        exits = {(t, g): leaving for t in starts for g in GRIDS}
    return predict(ctx, list(events), exits)


def totals(result):
    return [sum(n for (t, _), n in result.items() if t == s) for s in sorted({t for t, _ in result})]


def test_regular_uses_korean_weekday_and_hour():
    result = run(start=datetime(2026, 9, 4, 14, 55, tzinfo=UTC), leaving=0)
    assert len(result) == 24
    assert totals(result) == [5, 7, 7]  # 금 23시 63.12 / 12, 토 0시 86.12 / 12


def test_rides_become_people_once():
    assert totals(run()) == [7] * 3  # 7.39건
    assert totals(run(people_per_ride=3)) == [22] * 3
    assert totals(run(people_per_ride=3, district_share=0.5)) == [11] * 3
    assert totals(run([event()], district_share=0)) == [0] * 3


def test_overlapping_events_add_to_one_baseline():
    game, show = event(), event("CONCERT", None, id="E2")
    assert totals(run([game])) == [31] * 3  # 7.39 + 23.51
    assert totals(run([show])) == [10] * 3  # 7.39 + 2.74
    assert totals(run([game, show])) == [34] * 3


def test_end_samples_are_averaged():
    assert totals(run([event(ends=[START, START + timedelta(days=1)])])) == [19] * 3


def test_five_minute_parts_keep_the_learned_total():
    parts = [event_rides(event(), START + i * STEP) for i in range(-12, 24)]
    assert sum(parts) == pytest.approx(2 * sum(PACK["taxi"]["per_10k"]))


def test_event_riders_stay_within_exits_but_regular_does_not():
    regular = run()
    assert run([event()], leaving=0) == regular
    only = GRIDS[0]
    exits = {(t, g): 5 * (g == only) for t, g in regular}
    result = run([event()], exits=exits)
    assert {k: result[k] - n for k, n in regular.items()} == exits
    tight = run([event()], leaving=2)  # 이탈 16명 < 행사 승객 24명
    assert all(tight[k] - n == 2 for k, n in regular.items())


def test_grids_follow_taxi_share():
    result = run([event()], people_per_ride=100)
    weights = PACK["spatial_taxi"]
    total = totals(result)[0]
    for g in GRIDS:
        # 평시와 행사분을 따로 반올림하므로 격자마다 2명까지 다를 수 있다
        assert abs(result[START, g] - total * weights[g] / sum(weights.values())) < 2


def test_zero_is_not_missing():
    assert run([event(attendance=0)]) == run()
    far = event(attendance=None, ends=[START + timedelta(hours=5)])
    assert run([far]) == run()  # 영향이 없는 시간이면 관객 수가 없어도 된다


@pytest.mark.parametrize(
    "events, reason",
    [
        ([event(attendance=None)], "ATTENDANCE_MISSING"),
        ([event(attendance=-1)], "ATTENDANCE_MISSING"),
        ([event(ends=[])], "END_SAMPLES_MISSING"),
        ([event(ends=[datetime(2026, 9, 4, 21)])], "END_SAMPLES_MISSING"),
        ([event("FAN_MEETING")], "EVENT_KIND_UNSUPPORTED"),
        ([event("OTHER")], "EVENT_KIND_UNSUPPORTED"),
        ([event(), event()], "EVENT_DUPLICATE"),
    ],
)
def test_unusable_events(events, reason):
    with pytest.raises(ValueError, match=f"^{reason}$"):
        run(events)


@pytest.mark.parametrize("value", [None, -0.1, float("nan"), True])
def test_profiles_have_no_default(value):
    with pytest.raises(ValueError, match="^DISTRICT_SHARE$"):
        run(district_share=value)
    with pytest.raises(ValueError, match="^PEOPLE_PER_RIDE$"):
        run(people_per_ride=value)


def test_profile_limits():
    with pytest.raises(ValueError, match="^DISTRICT_SHARE$"):
        run(district_share=1.1)
    with pytest.raises(ValueError, match="^PEOPLE_PER_RIDE$"):
        run(people_per_ride=0)


def test_missing_exits():
    full = {k: 0 for k in run()}
    for exits in ({}, {**full, (START, GRIDS[0]): -1}, {**full, (START, GRIDS[0]): 1.5}):
        with pytest.raises(ValueError, match="^EXITS_MISSING$"):
            run(exits=exits)


def test_unknown_exits_affect_only_their_cell():
    full = run([event()])
    unknown = (START, GRIDS[6])  # 택시 비중이 가장 큰 칸(31%)
    result = run([event()], exits={**dict.fromkeys(full, 1000), unknown: None})
    assert result.keys() == full.keys()
    assert result.pop(unknown) is None
    # 미상 칸의 승객을 넘겨받지 않는다. 반올림으로 1명까지만 다르다
    assert all(abs(n - full[k]) <= 1 for k, n in result.items())
    assert set(run([event()], exits=dict.fromkeys(full)).values()) == {None}


def test_outside_model():
    for start, reason in [
        (START + timedelta(seconds=1), "STARTS_INVALID"),
        (START.replace(tzinfo=None), "STARTS_INVALID"),
        (datetime(2025, 12, 31, 14, 55, tzinfo=UTC), "MODEL_AFTER_EVENT"),
    ]:
        with pytest.raises(ValueError, match=f"^{reason}$"):
            run(start=start)
    ctx = {"starts": [START], "origins": GRIDS[:7], "profiles": {}}
    with pytest.raises(ValueError, match="^ORIGINS_UNSUPPORTED$"):
        predict(ctx, [], {})


@pytest.fixture
def train():
    pytest.importorskip("scipy")
    if not TRAIN.exists():
        pytest.skip("이미지에는 ml/이 없음")
    return runpy.run_path(str(TRAIN))


@pytest.fixture
def save(tmp_path):
    def write(name, rows):
        with (tmp_path / name).open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        return tmp_path / name

    return write


def game(day, **extra):
    return {"date": f"{day:%Y%m%d}", "scheduled": "18:00", "game_id": f"{day:%Y%m%d}KTLG0",
            "series": "0", "home": "LG", **extra}


def test_late_game_is_not_next_day_baseline(train, save, tmp_path):
    """23시 30분에 끝난 경기가 다음 날 0시에 더한 120건은 평시가 아니라 경기 증가분이다."""
    first = datetime(2025, 3, 3)
    days = [first + timedelta(days=i) for i in range(-1, 84)]
    games = days[::6]  # 첫 경기는 승차 자료가 시작하기 전날이다
    path = save("games.csv", [game(d, actual_end_kst=f"{d:%Y-%m-%d}T23:30:00") for d in games])
    concerts = tmp_path / "concerts.csv"
    concerts.touch()
    sessions, blocked = train["load_sessions"](path, concerts, lambda r: 20000, first.date())
    late = {d + timedelta(days=1) for d in games}
    table = {d + timedelta(hours=h): 60 + 120 * (h == 0 and d in late)
             for d in days[1:] for h in range(24)}

    taxi = train["fit"](table, sessions, blocked, datetime(2026, 1, 1))
    assert all(v == pytest.approx(60) for row in taxi["background"].values() for v in row.values())
    # 0시는 종료 30~90분 뒤의 네 칸이다
    assert 2 * sum(taxi["per_10k"][6:10]) == pytest.approx(120, rel=0.1)


@pytest.mark.filterwarnings("error::RuntimeWarning")
def test_retraining_separates_regular_and_event_rides(train, save, tmp_path):
    """만든 자료: 평시 60건, 경기가 끝난 뒤 한 시간만 경기 120건, 공연 40건을 더한다."""
    first = datetime(2025, 3, 3)
    days = [first + timedelta(days=i) for i in range(84)]
    games, shows = days[::6], days[3::6]
    hourly = []
    for day in days:
        for h in range(24):
            extra = 120 if day in games and h == 21 else 40 if day in shows and h == 21 else 0
            hourly.append({"kst": (day + timedelta(hours=h)).isoformat(), "taxi": 60 + extra})
    save("hourly.csv", hourly)
    save("games.csv", [game(d, actual_end_kst=f"{d:%Y-%m-%d}T21:00:00") for d in games])
    save("concerts.csv", [{"scheduled_kst": f"{d:%Y-%m-%d}T18:00:00",
                           "estimated_end_kst": f"{d:%Y-%m-%d}T21:00:00"} for d in shows])
    save("kbo.csv", [game(datetime(2024, 5, d), attendance=20000) for d in range(1, 29)])
    save("grid.csv", [{"년월": m, "500미터격자": p, "영업건수(건)": n}
                      for m, scale in [("2025-04", 1), ("2026-01", 100)]
                      for p, n in [("다사124092", 4 * scale), ("다사125092", 20 * scale), ("다사124091", 40 * scale)]])
    (tmp_path / "prior.json").write_text(json.dumps({"rates": {}, "overall": 20000}))

    names = {"hourly": "hourly.csv", "games": "games.csv", "concerts": "concerts.csv", "kbo": "kbo.csv",
             "prior": "prior.json", "taxi-500m": "grid.csv", "out": "out.json"}
    argv = [v for k, name in names.items() for v in (f"--{k}", str(tmp_path / name))]
    train["main"](argv)

    pack = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    taxi = pack["taxi"]
    assert all(v == pytest.approx(60) for row in taxi["background"].values() for v in row.values())
    # 종료 뒤 네 칸의 합. 매끄럽게 하는 항 때문에 정확히 같지는 않다
    assert 2 * sum(taxi["per_10k"][4:8]) == pytest.approx(120, rel=0.1)
    assert sum(taxi["show"][4:8]) == pytest.approx(40, rel=0.1)
    assert pack["grids"] == GRIDS
    assert [pack["spatial_taxi"][g] for g in GRIDS] == [1, 1, 1, 1, 10, 10, 20, 20]

    (tmp_path / "prior.json").write_text('{"rates": {}, "overall": NaN}')
    with pytest.raises(ValueError, match="^비유한값"):
        train["main"](argv)
