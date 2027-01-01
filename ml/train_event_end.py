"""event_pitch.json 형식의 계수 학습과 평가. 운영에서는 실행하지 않는다.

저장소의 services/prediction/event_pitch.json은 제공받은 계수다. 이 도구는 --out 파일만 쓴다.

python ml/train_event_end.py DATA --out pitch.json
DATA에는 kbo_times.csv와 p2026.csv.gz가 있어야 한다. 투구 파일에 시간대가 있는
observed_at 열이 있으면 그 표본으로만 최근 투구 속도 계수를 더 학습한다.
kbo_times.csv에 시간대가 있는 starts_at(duration_min을 재기 시작한 실제 시작 시각) 열도 있으면
시험 평가에서 운영 예측처럼 관측 시각 이전의 종료 후보를 버린다. 보고서의 filtered가 그 표본 수다.
"""

import csv
import gzip
import json
import statistics
import sys
from argparse import ArgumentParser
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))
from prediction.event_end import (  # noqa: E402
    NOT_HELD, PACE_WINDOW, band, checked, durations, ends_after, features, linear, pace,
)

COLUMNS = {"inning": "inn", "bottom": "bot", "outs": "outs", "bases": "bases",
           "home": "h", "away": "a", "balls": "balls", "strikes": "strikes"}
PACE_GAMES = 30  # 속도 계수를 학습할 최소 경기 수
PACE_ERRORS = 20  # 이닝별 오차 분포로 쓸 최소 표본 수


def clock(text):
    at = datetime.fromisoformat(text) if text else None
    if at and at.utcoffset() is None:
        raise ValueError("CLOCK")
    return at


def load(data):
    with (data / "kbo_times.csv").open(encoding="utf-8-sig") as f:
        games = {
            r["game_id"]: {**r, "starts_at": clock(r.get("starts_at"))} for r in csv.DictReader(f)
            if r["duration_min"] and r.get("status") not in NOT_HELD
        }
    pitches = defaultdict(list)
    with gzip.open(data / "p2026.csv.gz", "rt", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if r["idd"] not in games:
                continue
            seq = pitches[r["idd"]]
            seq.append({**{k: int(r[c]) for k, c in COLUMNS.items()},
                        "pitch_no": len(seq) + 1, "observed_at": clock(r.get("observed_at"))})
    if games.keys() != pitches.keys():
        raise ValueError("MISSING_PITCHES")
    return games, pitches


def ridge(xs, ys, alpha=100):
    x, y = np.asarray(xs, float), np.asarray(ys, float)
    if not (np.isfinite(x).all() and np.isfinite(y).all()):
        raise ValueError("NON_FINITE")
    mean, sd = x.mean(0), x.std(0)
    sd[sd == 0] = 1
    z = (x - mean) / sd
    # macOS에서 @ 행렬곱이 부동소수점 경고를 내므로 같은 식을 einsum으로 계산한다
    gram = np.einsum("ni,nj->ij", z, z)
    target = np.einsum("ni,n->i", z, y - y.mean())
    coef = np.linalg.solve(gram + alpha * np.eye(z.shape[1]), target) / sd
    if not np.isfinite(coef).all():
        raise ValueError("NON_FINITE")
    return {"bias": float(y.mean()), "mean": mean.tolist(), "coef": coef.tolist()}


def first_halves(seq):
    seen = set()
    for state in seq:
        key = state["inning"], state["bottom"]
        if key not in seen:
            seen.add(key)
            yield state


def recent(seq, state):
    return seq[max(0, state["pitch_no"] - PACE_WINDOW):state["pitch_no"]]


def score(errors):
    """초 단위 오차. 적중은 반올림하지 않은 |오차| ≤ 300초다."""
    if not errors:
        return {"n": 0, "mae_sec": None, "hit_300_rate": None}
    return {
        "n": len(errors),
        "mae_sec": statistics.fmean(map(abs, errors)),
        "hit_300_rate": sum(abs(e) <= 300 for e in errors) / len(errors),
    }


def evaluate(pack, games, pitches, rows):
    """중앙값 오차. 시작·관측 시각이 모두 있으면 predict()가 반환할 후보만 쓴다.

    filtered는 그 기준을 적용한 표본 수, no_prediction은 그중 predict()가 오류를 내서 뺀 수다.
    """
    errors, filtered, missing = [], 0, 0
    for k, s in rows:
        game, at = games[k], s.get("observed_at")
        start = game.get("starts_at")
        minutes, _ = durations(pack, s, game["stadium"], recent(pitches[k], s))
        if start and at:
            filtered += 1
            minutes = [(t - start).total_seconds() / 60 for t in ends_after(start, minutes, at)]
            if at < start or not minutes:
                missing += 1
                continue
        errors.append(60 * (statistics.median(minutes) - float(game["duration_min"])))
    return {**score(errors), "filtered": filtered, "no_prediction": missing}


def build(games, pitches, cal_from="20260801", test_from="20260827"):
    """경기 날짜로 학습·보정·시험을 나눠 같은 경기가 섞이지 않게 한다."""
    fit = [k for k in games if k[:8] < cal_from]
    cal = [k for k in games if cal_from <= k[:8] < test_from]
    test = [k for k in games if k[:8] >= test_from]

    def residual(k, state):
        return float(games[k]["duration_min"]) - linear(pack, features(state, games[k]["stadium"]))

    samples = [(k, s) for k in fit for s in pitches[k][::4]]
    pack = ridge([features(s, games[k]["stadium"]) for k, s in samples],
                 [float(games[k]["duration_min"]) for k, _ in samples])
    errors, base, fast = defaultdict(list), [], defaultdict(list)
    for k in cal:
        for s in first_halves(pitches[k]):
            errors[band(s)].append(residual(k, s))

    timed = [(k, s, v) for k, s in samples if (v := pace(recent(pitches[k], s), s)) is not None]
    if len({k for k, _, _ in timed}) >= PACE_GAMES:
        extra = ridge([[v] for _, _, v in timed], [residual(k, s) for k, s, _ in timed])
        for k in cal:
            for s in first_halves(pitches[k]):
                if (v := pace(recent(pitches[k], s), s)) is not None:
                    base.append(residual(k, s))
                    fast[band(s)].append(base[-1] - linear(extra, [v]))
        # 보정 경기에서 평균 절대오차가 줄 때만 채택한다
        if base and sum(abs(e) for es in fast.values() for e in es) < sum(map(abs, base)):
            extra["errors"] = {b: es for b, es in fast.items() if len(es) >= PACE_ERRORS}
            pack["pace"] = extra
    last = datetime.strptime(test_from, "%Y%m%d") - timedelta(days=1)
    pack.update(errors=dict(errors), trained_through=last.date().isoformat())

    plain = {k: v for k, v in pack.items() if k != "pace"}
    report = {"fit": len(fit), "calibration": len(cal), "test": len(test), "pace": "pace" in pack}
    for name, inning, local in (("all", 1, False), ("late", 8, False), ("late_jamsil", 8, True)):
        rows = [
            (k, s) for k in test if not local or games[k]["stadium"] == "잠실"
            for s in first_halves(pitches[k]) if s["inning"] >= inning
        ]
        report[name] = {
            label: evaluate(p, games, pitches, rows)
            for label, p in (("base", plain), ("selected", pack))
        }
    return pack, report


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("data", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cal-from", default="20260801")
    parser.add_argument("--test-from", default="20260827")
    args = parser.parse_args()
    pack, report = build(*load(args.data), args.cal_from, args.test_from)
    # 운영에서 거부될 계수는 쓰지 않는다
    args.out.write_text(json.dumps(checked(pack),ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
