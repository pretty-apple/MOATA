import argparse
import json
from collections import defaultdict
from datetime import datetime
from itertools import product
from pathlib import Path

import numpy as np
from scipy.optimize import nnls
from scipy.special import gammainc

from train_crowd_egress import HOUR, OFFSETS, STEP, exposure, read
from train_taxi_demand import area_rides, drop_event_leak, quiet_people, scale_to_area, show_car_share, show_taxi

CUT = datetime(2025, 7, 1)
STOP = datetime(2026, 1, 1)
HALLS = ("실내체육관", "본관")


def observations(data, schedule, outflow):
    subway = {
        datetime.fromisoformat(r["date"]) + int(r["hour"]) * HOUR: float(r["exit_people"])
        for r in read(data / "train_hourly.csv") if r["exit_people"]
    }
    music = {
        (r["hall"], r["start_at"]) for r in read(schedule)
        if r["genre"] == "대중음악" and r["hall"] in HALLS
    }
    blocked, busy = set(), set()
    design = defaultdict(lambda: np.zeros((len(HALLS), len(OFFSETS))))
    shows = []
    for r in read(data / "events.csv"):
        if not r["end_at"]:
            continue
        start, end = map(datetime.fromisoformat, (r["start_at"], r["end_at"]))
        if end >= STOP:
            continue
        concert = r["kind"] == "show" and (r["place"], r["start_at"]) in music
        first = start.replace(minute=0) - (2 if start.minute else 3) * HOUR
        if end >= CUT:
            first = max(first, CUT)
        hour = end.replace(minute=0)
        at = first
        while at <= end + (4 if concert else 3) * HOUR:
            busy.add(at)
            if not concert:
                blocked.add(at)
            at += HOUR
        if not concert:
            continue
        people = int(r["people"])
        if end < CUT:
            shows.append(((end.date() - start.date()).days * 1440 + end.hour * 60 + end.minute, people))
        for i in range(-2, 4):
            at = hour + i * HOUR
            if end >= CUT and at < CUT:
                continue
            part = exposure((at - end).total_seconds() / 60)
            design[at][HALLS.index(r["place"])] += part * people / 10000

    quiet = defaultdict(list)
    rows = []
    for r in read(outflow):
        at = datetime.fromisoformat(r["at"])
        if at >= STOP:
            continue
        slot = (r["wd"], at.hour)
        values = (subway.get(at, np.nan), float(r["y"]) if r["y"] else np.nan)
        if at < CUT and at not in busy:
            for i, value in enumerate(values):
                if np.isfinite(value):
                    quiet[slot, i].append(value)
        if at in design and at not in blocked:
            rows.append((at, slot, values))
    base = {key: np.median(values) for key, values in quiet.items()}
    x = np.array([design[at] for at, _, _ in rows])
    y = np.array([[v - base.get((slot, i), np.nan) for i, v in enumerate(values)] for _, slot, values in rows])
    train = np.array([at < CUT for at, _, _ in rows])
    return x, y, train, shows


def candidates():
    for shift, early, mean, width in product(
        (0, 15, 30), (0, .05, .1, .2), (8, 12, 16, 20, 25, 30, 40, 50, 60, 75, 90), (.4, .7, 1.)
    ):
        t = np.arange(OFFSETS.start, OFFSETS.stop + STEP, STEP) - shift
        cdf = early * np.clip((t + 30) / 30, 0, 1)
        cdf += (1 - early) * gammainc(1 / width**2, np.maximum(t, 0) / (mean * width**2))
        yield np.diff(cdf) / cdf[-1], (shift, early, mean, width)


def fit(x, y, curve):
    features = x @ curve
    coefs = []
    errors = []
    for target in y.T:
        ok = np.isfinite(target)
        coef, _ = nnls(features[ok], target[ok])
        coefs.append(coef)
        errors.append(np.abs(features[ok] @ coef - target[ok]).mean())
    return np.array(coefs).T, np.array(errors)


def select(x, y):
    scale = np.nanmean(np.abs(y), axis=0)
    return min(candidates(), key=lambda item: (fit(x, y, item[0])[1] / scale).mean())


def main():
    parser = argparse.ArgumentParser()
    for name in ("data", "schedule", "outflow", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--models", type=Path, default=Path(__file__).resolve().parents[1] / "services/prediction")
    parser.add_argument("--taxi-hours", type=Path, required=True)
    parser.add_argument("--taxi-500m", type=Path, required=True)
    parser.add_argument("--dong-rides", type=Path, required=True)
    args = parser.parse_args()
    x, y, train, shows = observations(args.data, args.schedule, args.outflow)
    curve, params = select(x[train], y[train])
    print("시차, 조기 비율, 평균, 상대 폭", params, "칸 중심 평균", curve @ (np.array(OFFSETS) + STEP / 2))
    print("학습 공연 수, 관객 합계", len(shows), sum(n for _, n in shows))
    print("지하철, 행정동 학습 시간", np.isfinite(y[train]).sum(0))
    models = {
        name: json.loads((args.models / name).read_text(encoding="utf-8"))
        for name in ("crowd_egress.json", "taxi_demand.json")
    }
    flow, taxi = models["crowd_egress.json"]["flow"], models["taxi_demand.json"]["taxi"]
    for name, bins in (("기존", flow["show"]), ("새", curve)):
        weights = np.array(bins) / sum(bins)
        coef, errors = fit(x[train], y[train], weights)
        print(name, "학습 MAE", errors)
        if (~train).any():
            test = (x[~train] @ weights) @ coef - y[~train]
            print(name, "시험 시간", np.isfinite(test).sum(0), "시험 MAE", np.nanmean(np.abs(test), axis=0))
    flow["show"] = curve.tolist()
    taxi.pop("show", None)
    taxi.pop("show_per_10k", None)
    daily, baseball, show = area_rides(
        args.taxi_500m, args.dong_rides, args.data / "events.csv", models["taxi_demand.json"]["grids"])
    rides_per_show = show * np.mean([n for _, n in shows]) / 10000
    taxi["show_taxi"] = show_taxi(curve, shows, show_car_share(args.data, CUT), args.taxi_hours, rides_per_show)
    before = taxi["background"]
    taxi["background"] = drop_event_leak(before, quiet_people(args.data, CUT))
    print("행사가 섞여 고친 평시", [(d, h, round(n, 1), round(taxi["background"][d][h], 1))
                              for d, hours in before.items() for h, n in hours.items() if n != taxi["background"][d][h]])
    scale_to_area(taxi, daily, baseball)
    for part in (flow, taxi):
        part.update(shows=len(shows), show_cut=CUT.date().isoformat())
    args.out.mkdir(exist_ok=True)
    for name, model in models.items():
        text = json.dumps(model, ensure_ascii=False, indent=2, allow_nan=False)
        (args.out / name).write_text(text + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
