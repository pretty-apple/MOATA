import argparse
import csv
import json
import statistics as st
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from scipy.optimize import nnls

STEP = 15
OFFSETS = range(-60, 120, STEP)
BINS = len(OFFSETS)
HOURS = range(8, 23)
BIG = 1000
USUAL_MIN, LATE_MIN, LATE_BELOW_MIN = 180, 45, 150
SMOOTH = 0.1
HALLS = {
    "FC001247-01": "다사67004650",
    "FC001247-02": "다사66754650",
    "FC001247-03": "다사67004600",
    "FC001247-04": "다사67004600",
    "FC001247-05": "다사67004600",
}
TAXI_500M = {
    "다사67004600": "다사134092",
    "다사67004650": "다사134093",
    "다사66754650": "다사133093",
}


def records(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def exposure(minutes):
    return np.array([max(0, min(minutes + 60, t + STEP) - max(minutes, t)) / STEP for t in OFFSETS])


def day_kind(day, holidays):
    return 2 if day in holidays or day.weekday() == 6 else int(day.weekday() == 5)


def load_shows(path, cut):
    shows, sold = [], defaultdict(dict)
    for r in records(path):
        starts_at, seats = datetime.fromisoformat(r["starts_at"]), int(r["seats"])
        kind = (r["hall"], r["is_popular"])
        if r["tickets"] and seats and starts_at < cut:
            sold[kind][starts_at.date()] = float(r["tickets"]) / seats
        minutes = int(r["runtime_min"] or USUAL_MIN)
        if r["runtime_min"] and r["is_popular"] == "1" and minutes < LATE_BELOW_MIN:
            minutes += LATE_MIN
        shows.append((kind, starts_at, starts_at + timedelta(minutes=minutes), seats))
    ratio = {k: st.median(v.values()) for k, v in sold.items() if len(v) >= 10}
    return [(s, e, n * ratio[k] if k in ratio else None, n) for k, s, e, n in shows], ratio


def build_rows(hours, shows, holidays, cut):
    by_day = defaultdict(list)
    for show in shows:
        by_day[show[0].date()].append(show)
    quiet = defaultdict(list)
    for at, *people in hours:
        found = by_day[at.date()]
        if at < cut and all(n is not None and n < 300 for _, _, n, _ in found):
            quiet[day_kind(at.date(), holidays), at.hour].append(people)
    usual = {k: np.mean(v, axis=0) for k, v in quiet.items()}
    rows = []
    for at, *people in hours:
        found = by_day[at.date()]
        if at.hour not in HOURS or any(n is None and seats >= 300 for _, _, n, seats in found):
            continue
        x, is_big = np.zeros(BINS), False
        for _, end, n, _ in found:
            part = exposure((at - end).total_seconds() / 60)
            if n and part.any():
                x, is_big = x + part * n / 10000, is_big or n >= BIG
        if is_big:
            rows.append((at, x, np.array(people) - usual[day_kind(at.date(), holidays), at.hour]))
    return rows


def fit_curve(x, y):
    i, slope = np.arange(BINS - 1), np.zeros((BINS - 1, BINS))
    slope[i, i], slope[i, i + 1] = -1, 1
    slope *= np.sqrt(SMOOTH * (x**2).sum() / BINS)
    return nnls(np.vstack([x, slope]), np.concatenate([y, np.zeros(BINS - 1)]))[0]


def fit_taxi(taxi, shape, shows, holidays):
    weight = {(int(r["weekday"]), int(r["hour"])): float(r["weight"]) for r in shape}
    daily = [sum(weight[d, h] for h in range(24)) for d in range(7)]
    months, cells = defaultdict(float), defaultdict(float)
    for r in taxi:
        months[r["month"]] += float(r["rides"])
        cells[r["cell"]] += float(r["rides"])
    x, y = [], []
    for month, rides in sorted(months.items()):
        day, days = datetime.fromisoformat(f"{month}-01").date(), 0
        while f"{day:%Y-%m}" == month:
            days += daily[6 if day in holidays else day.weekday()]
            day += timedelta(days=1)
        x.append((days, sum(n or 0 for s, _, n, _ in shows if f"{s:%Y-%m}" == month) / 10000))
        y.append(rides)
    (usual, per_10k), *_ = np.linalg.lstsq(np.array(x), np.array(y), rcond=None)
    if per_10k <= 0:
        raise ValueError("TAXI_EFFECT_MISSING")
    spatial = {g: round(cells[c] / len(months), 1) for g, c in TAXI_500M.items()}
    usual *= sum(cells[c] for c in TAXI_500M.values()) / sum(cells.values())
    background = {
        str(d): {str(h): round(float(usual) * weight[d, h], 3) for h in range(24)} for d in range(7)
    }
    return background, float(per_10k), spatial


def main():
    parser = argparse.ArgumentParser()
    for name in ("hours", "shows", "holidays", "taxi-500m", "taxi-shape", "cut", "out"):
        parser.add_argument(f"--{name}", required=True)
    a = parser.parse_args()
    cut = datetime.fromisoformat(a.cut)
    holidays = {datetime.fromisoformat(r["date"]).date() for r in records(a.holidays)}
    hours = [
        (datetime.fromisoformat(r["at"]), float(r["people"]), float(r["car_people"]))
        for r in records(a.hours)
    ]
    shows, ratio = load_shows(a.shows, cut)
    rows = [r for r in build_rows(hours, shows, holidays, cut) if r[0] < cut - timedelta(hours=1)]
    x, y = np.array([r[1] for r in rows]), np.array([r[2] for r in rows])
    people, cars = fit_curve(x, y[:, 0]), fit_curve(x, y[:, 1])
    background, per_10k, spatial = fit_taxi(
        records(a.taxi_500m), records(a.taxi_shape), shows, holidays
    )
    grids = list(TAXI_500M)
    out = Path(a.out)
    egress = {"grids": grids, "halls": HALLS, "flow": {"show": [round(v, 3) for v in people.tolist()]}}
    taxi = {
        "grids": grids,
        "taxi": {
            "background": background,
            "show_per_10k": [round(v, 3) for v in (cars / cars.sum() * per_10k).tolist()],
            "apply_from": a.cut[:10],
        },
        "spatial_taxi": spatial,
    }
    for name, pack in (("crowd_egress", egress), ("taxi_demand", taxi)):
        text = json.dumps(pack, ensure_ascii=False, indent=1) + "\n"
        (out / f"{name}_olympic_park.json").write_text(text, encoding="utf-8", newline="\n")
    print(json.dumps({
        "training_hours": len(rows),
        "training_days": len({r[0].date() for r in rows}),
        "left_per_10k": round(float(people.sum())),
        "car_per_10k": round(float(cars.sum())),
        "rides_per_10k": round(per_10k),
        "sold": {" ".join(k): round(v, 3) for k, v in ratio.items()},
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
