import gzip
import importlib.util
import json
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


@pytest.mark.parametrize("content", [None, b"{", b"\xff"])
def test_unreadable_model_falls_back_to_schedule(monkeypatch, tmp_path, content):
    if content is not None:
        (tmp_path / "event_pitch.json").write_bytes(content)
    event_end.model.cache_clear()
    now, end = START + m(171), START + m(200)
    with monkeypatch.context() as patch:
        patch.setattr(event_end, "__file__", str(tmp_path / "event_end.py"))
        out = predict(session(pitch=pitch(), expected_end_at=end), now)
        assert (out["method"], out["end_samples"]) == ("SCHEDULE", [end])
        fails("END_UNKNOWN", session(pitch=pitch()), now)
        fails("PITCH_CLOCK", session(pitch=pitch(at=-1), expected_end_at=end), now)
    # 실패는 캐시되지 않아 파일이 돌아오면 다시 투구로 예측한다
    assert predict(session(pitch=pitch(), expected_end_at=end), now)["method"] == "PITCH_RIDGE"


PACE = {"bias": 0, "mean": [30], "coef": [1], "errors": {"9": [1.5, -2]}}


@pytest.mark.parametrize("corrupt", [
    lambda p: {"trained_through": p["trained_through"]},
    lambda p: None,
    lambda p: [p],
    lambda p: {k: v for k, v in p.items() if k != "bias"},
    lambda p: {**p, "bias": "190"},
    lambda p: {**p, "bias": True},
    lambda p: {**p, "bias": float("nan")},
    lambda p: {**p, "bias": 1e308},
    lambda p: {**p, "bias": 10**400},
    lambda p: {**p, "mean": p["mean"][:-1]},
    lambda p: {**p, "coef": [*p["coef"], 0]},
    lambda p: {**p, "coef": [*p["coef"][:-1], float("inf")]},
    lambda p: {**p, "coef": [*p["coef"][:-1], None]},
    lambda p: {**p, "errors": []},
    lambda p: {**p, "errors": {k: v for k, v in p["errors"].items() if k != "3"}},
    lambda p: {**p, "errors": {**p["errors"], "9": []}},
    lambda p: {**p, "errors": {**p["errors"], "9": [float("-inf")]}},
    lambda p: {**p, "errors": {**p["errors"], "9": 3}},
    lambda p: {**p, "trained_through": None},
    lambda p: {**p, "trained_through": "20260826"},
    lambda p: {**p, "trained_through": "2026-02-30"},
    lambda p: {**p, "pace": {}},
    lambda p: {**p, "pace": {**PACE, "coef": [1, 2]}},
    lambda p: {**p, "pace": {**PACE, "errors": {"10": [1]}}},
    lambda p: {**p, "pace": {**PACE, "errors": {"9": [float("nan")]}}},
])
def test_damaged_model_pack_falls_back_to_schedule(monkeypatch, tmp_path, corrupt):
    good = event_end.model()
    file = tmp_path / "event_pitch.json"
    file.write_text(json.dumps(corrupt(good)), encoding="utf-8")
    now, end = START + m(171), START + m(200)
    row = session(pitch=pitch(), expected_end_at=end)
    event_end.model.cache_clear()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(event_end, "__file__", str(tmp_path / "event_end.py"))
            with pytest.raises(ValueError, match="^MODEL_PACK$"):
                event_end.model()
            out = predict(row, now)
            assert (out["method"], out["end_samples"]) == ("SCHEDULE", [end])
            fails("END_UNKNOWN", session(pitch=pitch()), now)
            # 손상된 계수는 캐시되지 않아 같은 자리의 파일이 고쳐지면 바로 쓴다
            file.write_text(json.dumps(good), encoding="utf-8")
            assert predict(row, now)["method"] == "PITCH_RIDGE"
    finally:
        event_end.model.cache_clear()


@pytest.mark.parametrize("depth", [2000, 100_000])
@pytest.mark.parametrize("head, tail", [("", ""), ('{"errors": ', "}")])
def test_deeply_nested_model_is_damage_but_bad_input_still_fails(monkeypatch, tmp_path, depth, head, tail):
    (tmp_path / "event_pitch.json").write_text(head + "[" * depth + "]" * depth + tail, encoding="utf-8")
    now, end = START + m(171), START + m(200)
    event_end.model.cache_clear()
    with monkeypatch.context() as patch:
        patch.setattr(event_end, "__file__", str(tmp_path / "event_end.py"))
        with pytest.raises(ValueError, match="^MODEL_PACK$"):
            event_end.model()
        out = predict(session(pitch=pitch(), expected_end_at=end), now)
        assert (out["method"], out["end_samples"]) == ("SCHEDULE", [end])
        fails("END_UNKNOWN", session(pitch=pitch()), now)
        # 입력 오류는 모델이 손상되고 일정이 있어도 일정으로 가리지 않는다
        for code, bad in (
            ("PITCH_CLOCK", pitch(observed_at=START + m(171), received_at=START + m(170))),  # 시각 역전
            ("PITCH_CLOCK", pitch(at=-1)),
            ("PITCH_STATE", pitch(outs=3)),
            ("PITCH_STATE", pitch(home=None)),
        ):
            fails(code, session(pitch=bad, expected_end_at=end), now)
        fails("END_RANGE", session(pitch=pitch(), expected_end_at=START - m(1)), now)
    assert predict(session(pitch=pitch(), expected_end_at=end), now)["method"] == "PITCH_RIDGE"


def test_recursion_error_outside_model_parsing_is_not_hidden(monkeypatch):
    def broken(*args):
        raise RecursionError

    monkeypatch.setattr(event_end, "durations", broken)
    with pytest.raises(RecursionError):
        predict(session(pitch=pitch(), expected_end_at=START + m(200)), START + m(171))


def test_valid_model_packs_are_accepted():
    good = event_end.model()
    assert len(event_end.features(pitch(), "잠실")) == event_end.FEATURES
    for pace in (None, PACE, {**PACE, "errors": {}}):  # 표본이 모자란 이닝은 속도 오차가 없을 수 있다
        pack = {**good, "pace": pace}
        assert event_end.checked(pack) is pack


def test_unused_pitch_clock_does_not_block_other_paths():
    now, end = START + m(171), START + m(200)
    naive = (START + m(170)).replace(tzinfo=None)
    future = pitch(observed_at=naive, received_at=now + timedelta(seconds=1))
    current = pitch(observed_at=naive)
    for bad in (future, current, pitch(received_at=naive), pitch(at=-1)):
        out = predict(session(pitch=bad, confirmed_end_at=now), now)
        assert (out["method"], out["end_samples"]) == ("CONFIRMED", [now])
    assert predict(session(pitch=future, expected_end_at=end), now)["method"] == "SCHEDULE"
    fails("END_UNKNOWN", session(pitch=future), now)
    # 쓸 투구이거나 수신 시각을 알 수 없으면 일정이 있어도 기존 오류를 유지한다
    for bad in (current, pitch(received_at=naive), pitch(received_at=None)):
        fails("PITCH_CLOCK", session(pitch=bad, expected_end_at=end), now)
        fails("PITCH_CLOCK", session(pitch=bad, confirmed_end_at=now + m(1)), now)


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


def test_evaluation_uses_returned_distribution(train, monkeypatch):
    pack = {"bias": 0, "mean": [0] * 18, "coef": [0] * 18, "trained_through": "2026-08-26",
            "errors": {"9": [150, 180, 185, 201, 205, 230]}}
    monkeypatch.setattr(event_end, "model", lambda: pack)
    state = pitch(at=190)
    returned = middle(predict(session(pitch=state), START + m(190))) - START.timestamp()
    assert returned == pytest.approx(205 * 60)

    def run(start, s=state):
        game = {"duration_min": "204", "stadium": "잠실", "starts_at": start}
        return train.evaluate(pack, {"g": game}, {"g": [s]}, [("g", s)])

    out = run(START)
    assert out["mae_sec"] == pytest.approx(returned - 204 * 60)
    assert (out["n"], out["hit_300_rate"], out["filtered"], out["no_prediction"]) == (1, 1, 1, 0)
    # 시각을 모르면 전체 후보(중앙값 193분)로 평가하고 filtered로 구분한다
    for plain in (run(None), run(START, {**state, "observed_at": None})):
        assert plain["mae_sec"] == pytest.approx(11 * 60)
        assert (plain["n"], plain["hit_300_rate"], plain["filtered"]) == (1, 0, 0)
    # 운영에서 오류가 나는 입력은 오차에 넣지 않고 따로 센다
    for at in (-1, 231):
        out = run(START, pitch(at=at))
        assert (out["n"], out["mae_sec"], out["filtered"], out["no_prediction"]) == (0, None, 1, 1)


@pytest.mark.parametrize("zone", ["+09:00", ""])
def test_load_reads_aware_start(train, tmp_path, zone):
    (tmp_path / "kbo_times.csv").write_text(
        f"game_id,duration_min,stadium,starts_at\n20260912A,180,잠실,2026-09-12T18:30:00{zone}\n", encoding="utf-8")
    with gzip.open(tmp_path / "p2026.csv.gz", "wt", encoding="utf-8") as f:
        f.write("idd,inn,bot,outs,bases,h,a,balls,strikes\n20260912A,1,0,0,0,0,0,0,0\n")
    if zone:
        assert train.load(tmp_path)[0]["20260912A"]["starts_at"] == START
    else:
        with pytest.raises(ValueError, match="^CLOCK$"):
            train.load(tmp_path)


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
    assert event_end.checked(pack) is pack  # 학습 결과는 운영 검증을 통과해야 한다
    assert ("pace" in pack) is report["pace"] is timed
    base, selected = report["late"]["base"], report["late"]["selected"]
    assert base["n"] == 40
    assert selected["mae_sec"] < base["mae_sec"] if timed else selected == base
