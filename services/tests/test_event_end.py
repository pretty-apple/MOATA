import gzip
import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median

import pytest

from prediction import event_end
from prediction.event_end import predict

START = datetime(2026, 9, 12, 9, 30, tzinfo=UTC)  # 18시 30분 KST


def m(minutes):
    return timedelta(minutes=minutes)


def session(**kw):
    return {"id": "g1", "kind": "BASEBALL", "starts_at": START, "expected_end_at": None,
            "attendance": None, "inning": None, "score_gap": None, **kw}


def pitch(at=170, **kw):
    return {"inning": 9, "bottom": 0, "outs": 0, "bases": 0, "home": 5, "away": 3, "balls": 0,
            "strikes": 0, "pitch_no": 270, "observed_at": START + m(at), "received_at": START + m(at), **kw}


def middle(out):
    return median(t.timestamp() for t in out["end_samples"])


def fails(code, row, as_of=START + m(171)):
    with pytest.raises(ValueError, match=f"^{code}$"):
        predict(row, as_of)


def test_pitch_distribution_keeps_session_and_drops_past_ends():
    row = session(pitch=pitch(), attendance=0)
    before = dict(row)
    out = predict(row, START + m(171))
    assert row == before and out["attendance"] == 0
    assert out["method"] == "PITCH_RIDGE"
    assert out["end_samples"] == sorted(out["end_samples"])
    assert min(out["end_samples"]) > START + m(170)
    assert 0 <= out["p5"] <= out["p10"] <= 1


def test_tie_and_extra_innings_end_later():
    lead = predict(session(pitch=pitch()), START + m(171))
    tie = predict(session(pitch=pitch(home=4, away=4)), START + m(171))
    extra = predict(session(pitch=pitch(at=215, inning=11, home=4, away=4, pitch_no=340)), START + m(216))
    assert middle(lead) < middle(tie) < middle(extra)
    assert min(extra["end_samples"]) > START + m(215)


def test_delay_shifts_pitch_distribution():
    plain = predict(session(pitch=pitch(at=120)), START + m(121))
    late = predict(session(pitch=pitch(at=120), delay_min=30), START + m(121))
    assert middle(late) - middle(plain) == pytest.approx(1800, abs=0.01)


@pytest.mark.parametrize("before, p5, p10", [
    (m(5), 1, 1), (m(5) + timedelta(seconds=1), 0, 1), (m(10), 0, 1),
    (m(10) + timedelta(seconds=1), 0, 0), (m(0), 0, 0),
])
def test_schedule_adds_delay_and_encore_with_exact_bounds(before, p5, p10):
    end = START + m(155)
    row = session(kind="CONCERT", expected_end_at=START + m(120), delay_min=15, encore_min=20)
    out = predict(row, end - before)
    assert (out["end_samples"], out["method"], out["p5"], out["p10"]) == ([end], "SCHEDULE", p5, p10)


def test_future_information_is_ignored():
    now, end = START + m(171), START + m(200)
    late = pitch(received_at=now + timedelta(seconds=1))
    assert predict(session(pitch=late, expected_end_at=end), now)["method"] == "SCHEDULE"
    fails("END_UNKNOWN", session(pitch=late), now)
    row = session(confirmed_end_at=now + timedelta(seconds=1), expected_end_at=end)
    assert predict(row, now)["end_samples"] == [end]
    out = predict({**row, "confirmed_end_at": now}, now)
    assert (out["method"], out["end_samples"], out["p10"]) == ("CONFIRMED", [now], 0)


def test_unknown_reasons():
    fails("END_UNKNOWN", session())
    fails("EVENT_NOT_HELD", session(pitch=pitch(), status="CANCELLED"))
    fails("EVENT_KIND", session(kind="SOCCER"))
    fails("CLOCK", session(starts_at=START.replace(tzinfo=None)))
    fails("DELAY", session(expected_end_at=START + m(120), delay_min=-1))
    fails("END_RANGE", session(expected_end_at=START - m(1)))
    fails("PITCH_CLOCK", session(pitch=pitch(observed_at=None)))
    fails("PITCH_CLOCK", session(pitch=pitch(at=-1)))
    fails("PITCH_STATE", session(pitch=pitch(outs=3)))
    fails("PITCH_STATE", session(pitch=pitch(home=None)))
    fails("DURATION_OUT_OF_SUPPORT", session(pitch=pitch(at=400)), START + m(401))
    old = START - timedelta(days=60)
    fails("MODEL_AFTER_EVENT", session(starts_at=old, pitch=pitch()))


def test_pace_needs_coefficients_and_visible_timestamps(monkeypatch):
    now = START + m(121)
    recent = [
        {"pitch_no": n, "observed_at": START + m(120) - timedelta(seconds=40 * (270 - n)),
         "received_at": START + m(120)} for n in range(256, 270)
    ]
    row = session(pitch=pitch(at=120, recent=recent))
    plain = predict(row, now)
    assert plain["method"] == "PITCH_RIDGE"  # 배포된 계수에는 속도가 없다

    pack = event_end.model()
    extra = {"bias": 0, "mean": [30], "coef": [1], "errors": pack["errors"]}
    monkeypatch.setattr(event_end, "model", lambda: {**pack, "pace": extra})
    fast = predict(row, now)
    assert fast["method"] == "PITCH_PACE"
    assert middle(fast) - middle(plain) == pytest.approx(600, abs=0.01)  # 40초 - 평균 30초 = 10분

    noise = [
        {**recent[5], "observed_at": START, "cancelled": True},
        {**recent[5], "observed_at": START, "received_at": now + timedelta(seconds=1)},
        {**recent[5], "observed_at": None},
    ]
    assert predict(session(pitch=pitch(at=120, recent=recent + noise)), now)["end_samples"] == fast["end_samples"]
    for short in ([], recent[-8:], [{**p, "received_at": now + m(1)} for p in recent]):
        out = predict(session(pitch=pitch(at=120, recent=short)), now)
        assert (out["method"], out["end_samples"]) == ("PITCH_RIDGE", plain["end_samples"])


@pytest.fixture(scope="module")
def train():
    pytest.importorskip("numpy")
    path = Path(__file__).parents[2] / "ml/train_event_end.py"
    spec = importlib.util.spec_from_file_location("train_event_end", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_hit_rate_is_not_rounded(train):
    out = train.score([300, -300, 300.001])
    assert (out["n"], out["hit_300_rate"]) == (3, 2 / 3)
    assert train.score([])["hit_300_rate"] is None


def test_load_skips_cancelled_games(train, tmp_path):
    (tmp_path / "kbo_times.csv").write_text(
        "game_id,duration_min,stadium,status\n20260401A,180,잠실,\n20260401B,,잠실,\n20260401C,90,잠실,CANCELLED\n",
        encoding="utf-8")
    with gzip.open(tmp_path / "p2026.csv.gz", "wt", encoding="utf-8") as f:
        f.write("idd,inn,bot,outs,bases,h,a,balls,strikes\n")
        f.writelines(f"20260401{k},1,0,0,0,0,0,0,0\n" for k in "ABC")
    games, pitches = train.load(tmp_path)
    assert list(games) == list(pitches) == ["20260401A"]
    assert pitches["20260401A"][0]["observed_at"] is None


@pytest.mark.parametrize("timed", [True, False])
def test_build_learns_pace_only_from_timestamps(train, timed):
    days = ["20260401"] * 40 + ["20260801"] * 20 + ["20260827"] * 10
    games, pitches = {}, {}
    for i, day in enumerate(days):
        sec = 20 + i % 7 * 3
        k = f"{day}{i:02}"
        games[k] = {"duration_min": str(sec * 6), "stadium": "잠실"}
        pitches[k] = [
            {"inning": n // 12 + 1, "bottom": n // 6 % 2, "outs": n % 6 // 2, "bases": 0, "home": 0, "away": 0,
             "balls": 0, "strikes": 0, "pitch_no": n + 1,
             "observed_at": START + timedelta(seconds=sec * n) if timed else None} for n in range(108)
        ]
    pack, report = train.build(games, pitches)
    assert (report["fit"], report["calibration"], report["test"]) == (40, 20, 10)
    assert pack["trained_through"] == "2026-08-26"
    assert ("pace" in pack) is report["pace"] is timed
    base, selected = report["late"]["base"], report["late"]["selected"]
    assert base["n"] == 40
    assert selected["mae_sec"] < base["mae_sec"] if timed else selected == base
