import csv
import json
import runpy
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path

import pytest

from prediction.crowd_egress import MODEL
from prediction.taxi_demand import PACK, PARK, STEP, event_rides, predict, regular_rides

GRIDS = PACK["grids"]
START = datetime(2026, 9, 4, 12, tzinfo=UTC)  # 금요일 21시(한국). 평시 시간당 13.67건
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
    assert totals(result) == [1, 2, 2]  # 금 23시 16.26 / 12, 토 0시 22.18 / 12


def test_rides_become_people_once():
    assert totals(run()) == [1] * 3  # 1.14건
    assert totals(run(people_per_ride=3)) == [3] * 3
    assert totals(run(people_per_ride=3, district_share=0.5)) == [2] * 3
    assert totals(run([event()], district_share=0)) == [0] * 3


def test_overlapping_events_add_to_one_baseline():
    game, show = event(), event("CONCERT", 10000, id="E2")
    assert totals(run([game])) == [26] * 3  # 1.14 + 25.01
    extra = event_rides(show, START)
    base = regular_rides(START)
    assert totals(run([show])) == [round(base + extra)] * 3  # 평시 1.14건에 공연분을 더한다
    assert totals(run([game, show])) == [round(base + event_rides(game, START) + extra)] * 3


def test_jamsil_show_rides_scale_with_attendance_and_follow_exits():
    assert {"show", "show_per_10k"}.isdisjoint(PACK["taxi"])
    model = PACK["taxi"]["show_taxi"]
    assert model["car_share"] == pytest.approx(17184 / (17184 + 31405.5))
    bins = MODEL["flow"]["show"]
    end = START - timedelta(minutes=35)
    for people in (0, 2608, 5216, 10000):
        show = event("CONCERT", people, [end])
        parts = [event_rides(show, end + i * STEP) for i in range(-12, 24)]
        assert sum(parts) == pytest.approx(249.8908 * people / 10000)
        assert parts[15] == pytest.approx(people * bins[5] / 3 * model["car_share"] * .089 * model["scale"])
    with pytest.raises(ValueError, match="ATTENDANCE_MISSING"):
        event_rides(event("CONCERT", None), START + 5 * STEP)


@pytest.mark.parametrize("utc_hour, before, after", [(13, 8.9, 14.2), (15, 14.2, 24.3)])
def test_show_uses_the_korean_hour_of_each_exit_slot(utc_hour, before, after):
    boundary = START.replace(hour=utc_hour)
    show = event("CONCERT", 2608, [boundary - 4 * STEP])
    earlier = event_rides(show, boundary - STEP)
    assert earlier > 0
    assert event_rides(show, boundary) == pytest.approx(earlier * after / before)
    mixed = event("CONCERT", 2608, [boundary - 4 * STEP, boundary + 12 * STEP])
    assert event_rides(mixed, boundary) == pytest.approx(event_rides(show, boundary) / 2)


@pytest.mark.parametrize("pack, kind", [(PACK, "BASEBALL"), (PARK, "CONCERT")])
def test_other_event_kernels_still_only_depend_on_offset(pack, kind):
    def rides(end):
        return event_rides(event(kind, 10000, [end]), end + 4 * STEP, pack)

    assert rides(START) == rides(START + timedelta(hours=3)) > 0


def test_end_samples_are_averaged():
    assert totals(run([event(ends=[START, START + timedelta(days=1)])])) == [14] * 3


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
    assert all(n == full[k] for k, n in result.items())  # 미상 칸의 승객을 넘겨받지 않는다
    assert set(run([event()], exits=dict.fromkeys(full)).values()) == {None}


@pytest.mark.parametrize("small", [20, 0])
def test_unknown_exits_do_not_move_riders_when_exits_differ(small):
    """이탈 인원이 격자마다 달라도, 상한을 넘긴 몫이 있어도 미상 칸 밖의 값은 그대로다."""
    leaving = dict(zip(GRIDS, [300, 300, 300, 300, 50, 50, 1000, small], strict=True))
    exits = {(START + i * STEP, g): n for i in range(3) for g, n in leaving.items()}
    full = run([event()], exits=exits)
    unknown = (START, GRIDS[6])
    result = run([event()], exits={**exits, unknown: None})
    assert result == {**full, unknown: None}


@pytest.mark.parametrize("limit", [0, 3, 7, 8, 1000])
def test_only_a_known_limit_hands_riders_over(limit):
    """행사 승객 25명 중 GRIDS[6]의 몫은 8명이다. 아는 상한을 넘는 몫만 넘기고 미상이면 떼어 둔다."""
    regular = run()
    cell = (START, GRIDS[6])
    others = [(START, g) for g in GRIDS if g != GRIDS[6]]
    enough = dict.fromkeys(regular, 1000)
    unknown = run([event()], exits={**enough, cell: None})
    known = run([event()], exits={**enough, cell: limit})

    assert unknown[cell] is None
    assert sum(unknown[k] - regular[k] for k in others) == 25 - 8
    assert known[cell] - regular[cell] == min(limit, 8)
    assert sum(known[k] - unknown[k] for k in others) == max(0, 8 - limit)
    assert all(known[k] >= unknown[k] for k in others)


def test_unknown_grid_with_no_riders_changes_nothing():
    """GRIDS[1]의 몫은 0명이므로 0에서 미상으로 바뀌어도 GRIDS[0]이 1명을 더 받지 않는다."""
    regular = run()
    exits = {(t, g): 1000 * (g in (GRIDS[0], GRIDS[6])) for t, g in regular}
    full = run([event()], exits=exits)
    assert full[START, GRIDS[0]] == regular[START, GRIDS[0]]
    assert full[START, GRIDS[6]] - regular[START, GRIDS[6]] == 25
    unknown = (START, GRIDS[1])
    assert run([event()], exits={**exits, unknown: None}) == {**full, unknown: None}


def test_unknown_never_raises_other_grids():
    """이탈 인원이 0이거나 충분한 모든 조합에서 한 칸을 미상으로 바꿔 본다."""

    def riders(limits):
        exits = {(START + i * STEP, g): n for i in range(3) for g, n in zip(GRIDS, limits, strict=True)}
        result = run([event()], exits=exits)
        return [result[START, g] for g in GRIDS]

    known = {limits: riders(limits) for limits in product((0, 1000), repeat=len(GRIDS))}
    for limits, enough in known.items():
        for i, limit in enumerate(limits):
            if limit:
                unknown = riders((*limits[:i], None, *limits[i + 1 :]))
                assert unknown == [*enough[:i], None, *enough[i + 1 :]]
                none = known[(*limits[:i], 0, *limits[i + 1 :])]
                assert all(a <= b for j, (a, b) in enumerate(zip(unknown, none, strict=True)) if j != i)


def test_grids_without_taxi_share_get_no_riders(monkeypatch):
    """영업 건수가 0인 격자에만 이탈 인원이 남아도 실패하지 않고 배분을 멈춘다."""
    zero = GRIDS[:4]
    weights = {g: 0.0 if g in zero else w for g, w in PACK["spatial_taxi"].items()}
    monkeypatch.setitem(PACK, "spatial_taxi", weights)
    regular = run()
    assert all(regular[START, g] == 0 for g in zero)

    only_zero = {(t, g): 1000 * (g in zero) for t, g in regular}
    assert run([event()], exits=only_zero) == regular
    # 비중이 있는 칸은 이탈 인원만큼 채우고, 남은 승객은 비중 0인 칸으로 가지 않는다
    few = {(t, g): 1000 if g in zero else 2 for t, g in regular}
    result = run([event()], exits=few)
    assert {k: result[k] - n for k, n in regular.items()} == {
        (t, g): 0 if g in zero else 2 for t, g in regular
    }
    result = run([event()], exits={**only_zero, (START, GRIDS[0]): None})
    assert result == {**regular, (START, GRIDS[0]): None}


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


def test_show_car_share_excludes_games_other_districts_and_test_period(train, save, tmp_path):
    rows = [
        {"date": day, "hour": 21, "is_off": 0, "dong": "11710670", "car_people": cars,
         "baseball_count": game, "show_people_ending_now": n, "show_people_ended_1h_ago": 0}
        for day, cars, game, n in [
            ("2025-06-01", 100, 0, 0), ("2025-06-02", 150, 0, 2000),
            ("2025-06-03", 500, 1, 3000), ("2025-07-01", 9999, 0, 3000),
            ("2025-07-02", 500, 0, 0),
        ]
    ]
    save("songpa_hourly.csv", [*rows, {**rows[1], "dong": "11710650", "car_people": 9999}])
    save("train_hourly.csv", [{"date": r["date"], "hour": 21, "exit_people": 100 if i == 0 else 250}
                              for i, r in enumerate(rows)])
    assert train["show_car_share"](tmp_path, datetime(2025, 7, 1)) == pytest.approx(.25)


def test_area_rides_recover_each_share_without_the_season(train, save):
    months = [f"2025{m:02d}" for m in range(1, 13)]
    days = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    season = [1 + (i % 3 - 1) / 10 for i in range(12)]
    games = [0, 0, 3, 5, 5, 4, 4, 5, 3, 1, 0, 0]
    shows = [0, 1, 0, 2, 0, 3, 1, 0, 2, 5, 8, 4]
    rides = [300 * d * s + 190 * g + 250 * n for d, s, g, n in zip(days, season, games, shows, strict=True)]
    taxi = save("taxi.csv", [{"500미터격자": c, "년월": m, "영업건수(건)": n} for m, n in zip(months, rides, strict=True)
                             for c, n in (("다사124091", n), ("다사130095", 9999))])
    dongs = [{"dong": d, "month": f"{m[:4]}-{m[4:]}", "rides": n} for m, k, s in zip(months, days, season, strict=True)
             for d, n in (("11710650", 1000 * k * s), ("11710670", 5))]
    events = save("events.csv", [{"date": f"2025-{i + 1:02d}-05", "kind": k, "people": n[i] * 10000}
                                 for i in range(12) for k, n in (("baseball", games), ("show", shows))])
    average = sum(season) / 12
    assert train["area_rides"](taxi, save("dongs.csv", dongs), events, GRIDS) == pytest.approx([300 * average, 190, 250], rel=.01)
    with pytest.raises(ValueError, match="AREA_MONTHS"):
        train["area_rides"](taxi, save("dongs.csv", dongs[2:]), events, GRIDS)


def test_scaling_to_the_area_keeps_the_shape(train):
    taxi = {"background": {str(d): {"20": 30.0, "21": 10.0} for d in range(7)}, "per_10k": [1.0, 3.0]}
    train["scale_to_area"](taxi, 80, 200)
    assert taxi == {"background": {str(d): {"20": 60.0, "21": 20.0} for d in range(7)}, "per_10k": [50.0, 150.0]}


def test_baseline_drops_only_the_hours_mixed_with_events(train):
    base = {str(d): {"20": 50.0, "21": 90.0 if d in (2, 3, 4) else 45.0} for d in range(7)}
    quiet = {(str(d), h): 500.0 for d in range(7) for h in ("20", "21")}
    fixed = train["drop_event_leak"](base, quiet)
    assert fixed == {str(d): {"20": 50.0, "21": 45.0} for d in range(7)}
    assert base["2"]["21"] == 90 and train["drop_event_leak"](fixed, quiet) == fixed


def test_no_weekday_baseline_jumps_when_games_usually_end():
    for day in "01234":
        hours = PACK["taxi"]["background"][day]
        assert hours["21"] < 1.15 * hours["20"]


def test_attendance_uses_only_games_before_cut(train, save):
    """cut 당일과 그 뒤 경기의 관객 수는 추정에 들어가지 않는다."""
    before = [game(datetime(2024, 5, d), attendance=20000) for d in range(1, 29)]
    after = [game(datetime(2024, 7, d), attendance=5000) for d in range(1, 29)]
    path = save("kbo.csv", before + after)
    prior = {"rates": {}, "overall": 20000}
    target = game(datetime(2024, 6, 4))

    assert train["attendance_model"](path, prior, datetime(2024, 7, 1))(target) == 20000
    assert train["attendance_model"](path, prior, datetime(2026, 1, 1))(target) < 20000
    with pytest.raises(ValueError, match="^관객 수 학습 자료 없음"):
        train["attendance_model"](path, prior, datetime(2024, 5, 1))


def test_cut_must_be_korean_midnight(train, capsys):
    """팩은 날짜만 저장하므로 정오로 학습하면 같은 날 오전에 학습 자료가 겹친다."""
    assert train["midnight"]("2024-07-01") == datetime(2024, 7, 1)
    assert train["midnight"]("2024-07-01T00:00") == datetime(2024, 7, 1)
    names = ("hourly", "games", "concerts", "kbo", "prior", "taxi-500m", "out")
    argv = [v for name in names for v in (f"--{name}", "unused")]
    for cut in ("2024-07-01T12:00", "2024-07-01T00:00:01", "2024-07-01T00:00+09:00"):
        with pytest.raises(SystemExit) as error:
            train["main"]([*argv, "--cut", cut])
        assert error.value.code == 2
        assert "자정이어야 함" in capsys.readouterr().err


def test_late_game_is_not_next_day_baseline(train, save, tmp_path):
    """23시 30분에 끝난 경기가 다음 날 0시에 더한 120건은 평시가 아니라 경기 증가분이다."""
    first = datetime(2025, 3, 3)
    days = [first + timedelta(days=i) for i in range(-1, 84)]
    games = days[::6]  # 첫 경기는 승차 자료가 시작하기 전날이다
    path = save("games.csv", [game(d, actual_end_kst=f"{d:%Y-%m-%d}T23:30:00") for d in games])
    concerts = tmp_path / "concerts.csv"
    concerts.touch()
    sessions, blocked = train["load_sessions"](
        path, concerts, lambda r: 20000, first.date(), datetime(2026, 1, 1)
    )
    late = {d + timedelta(days=1) for d in games}
    table = {d + timedelta(hours=h): 60 + 120 * (h == 0 and d in late)
             for d in days[1:] for h in range(24)}

    taxi = train["fit"](table, sessions, blocked, datetime(2026, 1, 1))
    assert all(v == pytest.approx(60) for row in taxi["background"].values() for v in row.values())
    # 0시는 종료 30~90분 뒤의 네 칸이다
    assert 2 * sum(taxi["per_10k"][6:10]) == pytest.approx(120, rel=0.1)


def test_end_after_cut_does_not_change_training(train, save, tmp_path):
    """전날 경기가 cut 뒤 언제 끝났는지는 학습 시점에 모르므로 학습 결과가 같아야 한다."""
    first = datetime(2025, 3, 3)
    days = [first + timedelta(days=i) for i in range(84)]
    cut = first + timedelta(days=84)
    games = days[::6]
    table = {d + timedelta(hours=h): 60 + 120 * (d in games and h == 21)
             for d in days for h in range(24)}
    # 두 시간 모두 학습에 들어가거나 빠지면 계수나 평시가 달라진다
    table[cut - timedelta(hours=1)] = table[cut - timedelta(hours=2)] = 500
    concerts = tmp_path / "concerts.csv"
    concerts.touch()
    last_day = save("schedule.csv", [{"date": f"{days[-1]:%Y%m%d}", "scheduled": "18:00"}])

    def fit(*late, schedule=None):
        rows = [game(d, actual_end_kst=f"{d:%Y-%m-%d}T21:00:00") for d in games]
        rows += [game(days[-1], actual_end_kst=end.isoformat()) for end in late]
        path = save("games.csv", rows)
        sessions, blocked = train["load_sessions"](
            path, concerts, lambda r: 20000, first.date(), cut, schedule
        )
        return train["fit"](table, sessions, blocked, cut)

    # cut 뒤에 끝난 경기 기록은 시각이 달라도, 아예 없어도 학습 결과가 같다
    for schedule in (None, last_day):
        before = fit(schedule=schedule)
        for minutes in (0, 30, 59, 180):
            assert fit(cut + timedelta(minutes=minutes), schedule=schedule) == before
    # 그날을 평시에서 빼는 근거는 사전 일정이다
    assert fit()["background"]["6"]["22"] > 61
    assert fit(schedule=last_day)["background"]["6"]["22"] == pytest.approx(60)
    # 행사가 없는 날이어도 cut 직전 한 시간은 평시에 들어가지 않는다
    assert fit()["background"]["6"]["23"] == pytest.approx(60)
    # cut 전에 끝난 경기는 그대로 학습한다
    assert fit(cut - timedelta(hours=2))["training_hours"] > fit()["training_hours"]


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
