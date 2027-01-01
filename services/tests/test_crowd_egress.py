import importlib.util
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


def test_training_recovers_the_curve_that_made_the_rows():
    pytest.importorskip("scipy")
    path = Path(__file__).parents[2] / "ml/train_crowd_egress.py"
    spec = importlib.util.spec_from_file_location("train_crowd_egress", path)
    ml = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ml)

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
