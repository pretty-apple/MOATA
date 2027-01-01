"""실자료 행에서 퇴장 곡선과 격자 비중을 다시 추정한다. 오프라인 전용이며 DB를 읽지 않는다.

hours.csv       at,outflow                         행정동 시간별 유출. at은 그 시간의 시작
events.csv      event_id,kind,ended_at,attendance  실제 종료 시각과 관객 수
population.csv  event_id,origin,population         종료 다음 한 시간의 격자 생활인구

시각에는 시간대가 있어야 한다. 빈 값은 0이 아니라 미관측이므로 학습에서 뺀다.
결과는 이동량과 생활인구로 만든 대리값이며 게이트 실측이 아니다.
"""

import argparse
import csv
import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import numpy as np
from scipy.optimize import nnls

KST = timezone(timedelta(hours=9))
STEP = 15
OFFSETS = range(-60, 120, STEP)
BINS = len(OFFSETS)
HOUR = timedelta(hours=1)


def exposure(minutes):
    """종료 기준 minutes분에 시작하는 한 시간이 각 15분 칸을 덮는 비율."""
    return np.array([max(0, min(minutes + 60, t + STEP) - max(minutes, t)) / STEP for t in OFFSETS])


def fit_flow(hours, events, cut, smooth):
    quiet, busy = defaultdict(list), []
    for row in hours:
        at = datetime.fromisoformat(row["at"])
        if not row["outflow"] or at + HOUR > cut:
            continue
        x, known = np.zeros(2 * BINS), True
        for e in events:
            part = exposure((at - e["end"]).total_seconds() / 60)
            if not part.any():
                continue
            if not e["usable"] or (e["game"] and e["attendance"] is None):
                known = False
            elif e["game"]:
                x[:BINS] += part * e["attendance"] / 10000
            else:
                x[BINS:] += part
        if not known:
            continue
        local = at.astimezone(KST)
        slot, y = (local.weekday(), local.hour), float(row["outflow"])
        if x.any():
            busy.append((slot, x, y))
        else:
            quiet[slot].append(y)

    # 같은 요일과 시각의 행사 없는 날 평균을 뺀 나머지를 행사 유출로 본다
    busy = [(x, y - np.mean(quiet[slot])) for slot, x, y in busy if slot in quiet]
    if not busy:
        raise ValueError("FLOW_UNOBSERVED")
    x, y = np.array([b[0] for b in busy]), np.array([b[1] for b in busy])
    penalty = []
    for first in (0, BINS):
        energy = (x[:, first : first + BINS] ** 2).sum() / BINS
        if not energy:
            raise ValueError("FLOW_UNOBSERVED")
        # 시간 단위 자료로 15분 칸을 나누므로 이웃한 칸의 급변을 억제한다
        rows = np.zeros((BINS - 1, 2 * BINS))
        for i in range(BINS - 1):
            rows[i, first + i], rows[i, first + i + 1] = 1, -1
        penalty.append(rows * np.sqrt(smooth * energy))
    curve, _ = nnls(np.vstack([x, *penalty]), np.concatenate([y, np.zeros(2 * (BINS - 1))]))
    game, show = curve[:BINS], curve[BINS:]
    if not game.sum() or not show.sum():
        raise ValueError("FLOW_UNOBSERVED")
    return {"per_10k": game.tolist(), "show": show.tolist(), "training_hours": len(busy), "cut": cut.isoformat()}


def fit_grids(population, events):
    usable = {e["id"] for e in events if e["usable"]}
    grids = list(dict.fromkeys(row["origin"] for row in population))
    seen = defaultdict(dict)
    for row in population:
        if row["event_id"] in usable and row["population"]:
            seen[row["event_id"]][row["origin"]] = float(row["population"])
    # 일부 격자만 관측된 행사를 섞으면 격자 비중이 틀어진다
    full = [[r[g] for g in grids] for r in seen.values() if len(r) == len(grids)]
    if not full:
        raise ValueError("GRID_UNOBSERVED")
    return grids, np.mean(full, axis=0).tolist()


def train(hours, events, population, cut, smooth=0.01):
    """crowd_egress.py가 읽는 flow, grids, spatial.post.bias를 만든다."""
    parsed = []
    for e in events:
        end = datetime.fromisoformat(e["ended_at"])
        parsed.append({
            "id": e["event_id"],
            "game": e["kind"] == "BASEBALL",
            "end": end,
            "attendance": float(e["attendance"]) if e["attendance"] else None,
            "usable": end + 2 * HOUR <= cut,  # 곡선과 다음 한 시간 인구가 모두 cut 전에 끝난다
        })
    grids, means = fit_grids(population, parsed)
    return {
        "grids": grids,
        "flow": fit_flow(hours, parsed, cut, smooth),
        "spatial": {"post": {"bias": means}},
    }


def read(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("hours", "events", "population", "out"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--cut", required=True, type=datetime.fromisoformat, help="이 시각 전 자료만 학습한다")
    parser.add_argument("--smooth", type=float, default=0.01)
    args = parser.parse_args()
    result = train(read(args.hours), read(args.events), read(args.population), args.cut, args.smooth)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
