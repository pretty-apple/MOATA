import csv
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from prediction.crowd_egress import MODEL, left_share, predict

END = datetime(2026, 9, 5, 12, 30, tzinfo=timezone.utc)
GRIDS = MODEL["grids"]
MIN = timedelta(minutes=1)


def ctx(offset, origins=GRIDS, **profiles):
    """종료 기준 offset분부터 5분씩 3구간."""
    starts = [END + (offset + i) * MIN for i in (0, 5, 10)]
    return {"forecast_id": "f", "event_venue_id": "v", "as_of": starts[0] - 10 * MIN,
            "starts": starts, "origins": origins, "profiles": profiles}


def event(id="a", kind="BASEBALL", attendance=20000, ends=(END,)):
    return {"id": id, "kind": kind, "attendance": attendance, "end_samples": list(ends)}


def total(offset, *events, **profiles):
    return sum(predict(ctx(offset, **profiles), list(events)).values())


def reason(context, *events):
    with pytest.raises(ValueError) as e:
        predict(context, list(events))
    return str(e.value)


@pytest.mark.parametrize("kind", ["BASEBALL", "CONCERT", "FAN_MEETING", "OTHER"])
def test_every_spectator_leaves_once(kind):
    e = event(kind=kind, attendance=19997, ends=(END, END + 7 * MIN))
    rows = [predict(ctx(t), [e]) for t in range(-75, 150, 15)]
    assert all(set(r) == {(s, g) for s in ctx(t)["starts"] for g in GRIDS}
               for t, r in zip(range(-75, 150, 15), rows))
    assert all(type(n) is int and n >= 0 for r in rows for n in r.values())
    assert sum(n for r in rows for n in r.values()) == 19997


def test_curve_starts_an_hour_before_the_end():
    bins = MODEL["flow"]["per_10k"]
    assert total(-75, event()) == 0
    for i in (0, 4, 11):
        assert total(-60 + 15 * i, event()) == pytest.approx(20000 * bins[i] / sum(bins), abs=8)
    assert total(120, event()) == 0


def test_jamsil_show_curve_centers_on_half_an_hour_after_the_adjusted_end():
    bins = MODEL["flow"]["show"]
    assert len(bins) == 12 and min(bins) >= 0
    mean = sum((-52.5 + i * 15) * n for i, n in enumerate(bins)) / sum(bins)
    assert 25 <= mean <= 35
    assert max(bins[4:7]) > max(bins[8:])


def test_jamsil_training_excludes_non_music_and_future_events(tmp_path, monkeypatch):
    pytest.importorskip("scipy")
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "ml"))
    from train_jamsil_shows import observations

    def table(name, rows):
        path = tmp_path / name
        with path.open("w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows(rows)
        return path

    dates = ["2025-06-09", "2025-06-16", "2025-06-23", "2025-06-30"]
    table("train_hourly.csv", [("date", "hour", "exit_people"), *((d, 23, 100) for d in dates)])
    outflow = table("outflow.csv", [("at", "wd", "y"), *((d + " 23:00", 0, 200) for d in dates)])
    schedule = table("schedule.csv", [
        ("hall", "start_at", "genre"),
        ("본관", "2025-06-16 20:00", "대중음악"),
        ("본관", "2025-06-23 20:00", "연극"),
        ("본관", "2025-07-01 00:00", "대중음악"),
    ])
    table("events.csv", [
        ("place", "start_at", "end_at", "kind", "people"),
        ("본관", "2025-06-16 20:00", "2025-06-16 23:00", "show", 2608),
        ("본관", "2025-06-23 20:00", "2025-06-23 23:00", "show", 500),
        ("본관", "2025-07-01 00:00", "2025-07-01 01:00", "show", 9999),
    ])
    x, y, train, shows = observations(tmp_path, schedule, outflow)
    assert shows == [(23 * 60, 2608)]
    assert train.tolist() == [True]
    assert y.tolist() == [[0, 0]]
    assert x[0, 1, 4:8].tolist() == pytest.approx([0.2608] * 4)


def test_end_samples_are_averaged():
    late = END + 30 * MIN
    mixed = total(0, event(ends=(END, late)))
    assert mixed == pytest.approx((total(0, event()) + total(0, event(ends=(late,)))) / 2, abs=16)


def test_overlapping_events_add_up():
    a, b = event("a"), event("b", "CONCERT", 8000, (END + 20 * MIN,))
    one, two, both = (predict(ctx(0), e) for e in ([a], [b], [a, b]))
    assert sum(two.values()) > 0
    assert both == {k: one[k] + two[k] for k in both}
    assert reason(ctx(0), a, a) == "EVENT_DUPLICATE"


def test_zero_is_not_unknown():
    assert set(predict(ctx(0), []).values()) == {0}
    assert total(0, event(attendance=0)) == 0
    assert reason(ctx(0), event(attendance=None)) == "ATTENDANCE_UNKNOWN"
    assert reason(ctx(0), event(attendance=-1)) == "ATTENDANCE_INVALID"
    assert reason(ctx(0), event(ends=())) == "EVENT_END_UNKNOWN"
    # 퇴장이 끝난 행사는 관객 수를 몰라도 0명이 확실하다
    assert total(120, event(attendance=None)) == 0


def test_unobserved_grid_is_unknown():
    assert reason(ctx(0, GRIDS + ["다사00000000"]), event()) == "GRID_UNOBSERVED"
    assert reason(ctx(0, GRIDS[:7]), event()) == "GRID_UNOBSERVED"
    assert reason(ctx(0, ["x", "y"], direction={"x": 1}), event()) == "GRID_UNOBSERVED"
    for bad in (None, -1, float("nan")):
        assert reason(ctx(0, ["x", "y"], direction={"x": 1, "y": bad}), event()) == "DIRECTION_INVALID"
    assert reason(ctx(0, ["x"], direction={"x": 0}), event()) == "DIRECTION_INVALID"


def test_direction_replaces_learned_weights():
    learned = predict(ctx(0), [event()])
    start = ctx(0)["starts"][0]
    assert max(GRIDS, key=lambda g: learned[start, g]) == "다사62004575"

    rows = predict(ctx(0, ["x", "y", "z"], direction={"x": 3, "y": 1, "z": 0}), [event()])
    assert rows[start, "x"] == pytest.approx(3 * rows[start, "y"], abs=3)
    assert rows[start, "z"] == 0


def test_observed_exit_delay_only_shifts_time():
    def at(offset, **profiles):
        return list(predict(ctx(offset, ["x"], direction={"x": 1}, **profiles), [event()]).values())
    assert at(10, exit_delay_sec={"x": 600}) == at(0) != at(10)
    assert reason(ctx(0, exit_delay_sec={GRIDS[0]: -1}), event()) == "EXIT_DELAY_INVALID"


def naive(at):
    return at.replace(tzinfo=None)


def test_times_without_a_zone_are_rejected():
    good, bad_end = ctx(0), event(ends=(END, naive(END)))
    bad_starts = {**good, "starts": [naive(s) for s in good["starts"]]}
    assert reason(bad_starts, event()) == "TIMEZONE_MISSING"
    assert reason(bad_starts, event(ends=(naive(END),))) == "TIMEZONE_MISSING"
    assert reason(bad_starts) == "TIMEZONE_MISSING"
    assert reason({**good, "as_of": naive(good["as_of"])}, event()) == "TIMEZONE_MISSING"
    assert reason(good, bad_end) == "TIMEZONE_MISSING"
    # 시간대가 UTC가 아니어도 같은 순간이면 결과가 같다
    kst = END.astimezone(timezone(timedelta(hours=9)))
    assert predict(good, [event(ends=(kst,))]) == predict(good, [event()])


@pytest.fixture
def ml():
    pytest.importorskip("scipy")
    path = Path(__file__).parents[2] / "ml/train_crowd_egress.py"
    spec = importlib.util.spec_from_file_location("train_crowd_egress", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fit_grids(ml, *rows):
    """행사 a는 학습 대상이고 b는 cut 뒤의 행사다."""
    events = [{"id": "a", "usable": True}, {"id": "b", "usable": False}]
    return ml.fit_grids([dict(zip(("event_id", "origin", "population"), r, strict=True)) for r in rows], events)


def test_training_ignores_grids_seen_only_after_the_cut(ml):
    past = [("a", "x", "1"), ("a", "y", "3")]
    assert fit_grids(ml, *past, ("b", "z", "5")) == (["x", "y"], [1, 3])
    # 학습 대상 행사의 빈 격자는 여전히 미관측이다
    with pytest.raises(ValueError, match="GRID_UNOBSERVED"):
        fit_grids(ml, *past, ("a", "z", ""))


def test_cli_writes_a_model_only_with_all_production_grids(ml, tmp_path, monkeypatch):
    monkeypatch.setattr(ml, "fit_flow", lambda *args: {})  # 격자 검사만 본다
    cut, out = END + timedelta(hours=3), tmp_path / "model.json"

    def run(population):
        tables = {
            "hours": [("at", "outflow")],
            "events": [("event_id", "kind", "ended_at", "attendance"),
                       ("a", "BASEBALL", END.isoformat(), "20000"),
                       ("b", "BASEBALL", (END + timedelta(days=10)).isoformat(), "20000")],
            "population": [("event_id", "origin", "population"), *population],
        }
        argv = ["--cut", cut.isoformat(), "--out", str(out)]
        for name, rows in tables.items():
            path = tmp_path / f"{name}.csv"
            with path.open("w", encoding="utf-8", newline="") as f:
                csv.writer(f).writerows(rows)
            argv += [f"--{name}", str(path)]
        ml.main(argv)

    assert list(ml.GRIDS) == GRIDS and len(set(GRIDS)) == 8
    # 여덟 번째 격자가 cut 뒤 행사에만 있으면 7칸 모델을 쓰지 않고 실패한다
    with pytest.raises(ValueError, match="GRID_UNOBSERVED"):
        run([("a", g, 1) for g in GRIDS[:7]] + [("b", g, 1) for g in GRIDS])
    assert not out.exists()

    # 행 순서가 달라도 비중은 운영 격자 순서를 따르고, 그 밖의 격자는 넣지 않는다
    run([("a", "다사00000000", 99), *(("a", g, i + 1) for i, g in reversed(list(enumerate(GRIDS))))])
    model = json.loads(out.read_text(encoding="utf-8"))
    assert model["grids"] == GRIDS
    assert model["spatial"]["post"]["bias"] == [1, 2, 3, 4, 5, 6, 7, 8]


def test_event_ending_after_the_cut_does_not_change_training(ml):
    cut = datetime(2026, 9, 6, tzinfo=timezone(timedelta(hours=9)))
    last, week = cut - timedelta(hours=1), timedelta(days=7)  # 토요일 23시
    # 같은 요일 23시에 평시, 공연, 야구가 한 번씩 있고 마지막 주만 평시보다 유출이 많다
    hours = [{"at": (last - n * week).isoformat(), "outflow": y}
             for n, y in ((3, "1000"), (2, "12000"), (1, "13000"), (0, "9000"))]
    events = [{"event_id": "show", "kind": "CONCERT", "ended_at": (last - 2 * week).isoformat(), "attendance": ""},
              {"event_id": "game", "kind": "BASEBALL", "ended_at": (last - week).isoformat(), "attendance": "10000"}]
    late = {"event_id": "late", "kind": "CONCERT", "ended_at": (cut + 30 * MIN).isoformat(), "attendance": ""}
    population = [{"event_id": "game", "origin": "x", "population": "1"}]

    known = ml.train(hours, events, population, cut)
    assert ml.train(hours, [*events, late], population, cut) == known
    assert known["flow"]["training_hours"] == 2
    # 한 시간 뒤를 기준으로 하면 그 23시도 평시에 들어가 행사 몫이 줄어든다
    later = ml.train(hours, events, population, cut + timedelta(hours=1))
    assert sum(later["flow"]["per_10k"]) < sum(known["flow"]["per_10k"])


def test_training_rejects_population_the_predictor_would_reject(ml):
    for bad in ("-1", "nan", "inf"):
        with pytest.raises(ValueError, match="POPULATION_INVALID"):
            fit_grids(ml, ("a", "x", "1"), ("a", "y", bad))
    with pytest.raises(ValueError, match="POPULATION_INVALID"):
        fit_grids(ml, ("a", "x", "0"), ("a", "y", "0"))
    # 관측된 0은 미관측이 아니다
    assert fit_grids(ml, ("a", "x", "0"), ("a", "y", "3")) == (["x", "y"], [0, 3])


def test_training_rejects_times_without_a_zone(ml):
    def train(at=END, end=END, cut=END + timedelta(hours=3)):
        with pytest.raises(ValueError) as e:
            ml.train([{"at": at.isoformat(), "outflow": "1"}],
                     [{"event_id": "a", "kind": "BASEBALL", "ended_at": end.isoformat(), "attendance": "1"}],
                     [{"event_id": "a", "origin": "x", "population": "1"}], cut)
        return str(e.value)

    cut = naive(END + timedelta(hours=3))
    assert train() == "FLOW_UNOBSERVED"  # 시간대가 모두 있으면 시각 검사를 지나 자료 부족으로 끝난다
    assert train(at=naive(END)) == "TIMEZONE_MISSING"
    assert train(end=naive(END)) == "TIMEZONE_MISSING"
    assert train(cut=cut) == "TIMEZONE_MISSING"
    assert train(naive(END), naive(END), cut) == "TIMEZONE_MISSING"


def test_training_recovers_the_curve_that_made_the_rows(ml):
    base, hour = datetime(2026, 3, 2, tzinfo=timezone.utc), timedelta(hours=1)
    flow, events, hours = MODEL["flow"], [], []
    for day in range(14):  # 앞 7일은 야구, 뒤 7일은 공연. 나머지 14일은 행사가 없다
        game = day < 7
        events.append((base + timedelta(days=day, hours=12, minutes=day % 4 * 15),
                       flow["per_10k" if game else "show"], 1 + day / 10 if game else 1, game))
    for h in range(28 * 24):
        at = base + h * hour
        extra = sum(size * sum(bins) * (left_share(bins, end, at + hour) - left_share(bins, end, at))
                    for end, bins, size, _ in events)
        hours.append({"at": at.isoformat(), "outflow": str(1000 + extra)})
    rows = [{"event_id": str(i), "kind": "BASEBALL" if game else "CONCERT", "ended_at": end.isoformat(),
             "attendance": str(size * 10000) if game else ""} for i, (end, _, size, game) in enumerate(events)]
    # 관객을 모르는 경기의 시간과 빈 유출은 0으로 읽지 않고 뺀다
    unknown = base + timedelta(days=20, hours=12)
    rows.append({"event_id": "u", "kind": "BASEBALL", "ended_at": unknown.isoformat(), "attendance": ""})
    hours[20 * 24 + 12]["outflow"] = "999999"
    hours[25 * 24 + 12]["outflow"] = ""
    population = [{"event_id": e, "origin": g, "population": n}
                  for e, g, n in (("0", "x", "1"), ("0", "y", "3"), ("1", "x", "9"), ("1", "y", ""))]

    cut = base + timedelta(days=28)
    result = ml.train(hours, rows, population, cut, smooth=0)
    assert result["flow"]["per_10k"] == pytest.approx(flow["per_10k"], abs=0.1)
    assert result["flow"]["show"] == pytest.approx(flow["show"], abs=0.1)
    assert (result["grids"], result["spatial"]["post"]["bias"]) == (["x", "y"], [1, 3])
    with pytest.raises(ValueError, match="GRID_UNOBSERVED"):
        ml.train(hours, rows, population[2:], cut)
