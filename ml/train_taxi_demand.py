"""잠실 택시 승차 계수를 실제 시간별 자료로 다시 학습한다. NumPy와 SciPy는 학습에만 쓴다.

    python ml/train_taxi_demand.py --hourly hourly.csv --games game_review_455.csv \
        --concerts concert_sessions.csv --kbo kbo_completed.csv --prior prior.json \
        --taxi-500m taxi_500m.csv --out taxi_demand.json

--cut(자정) 전 자료로 학습하고, 그 뒤 행사 시간이 있으면 검증 오차를 출력한다. 시각은 모두 한국 시각이다.
cut 직전 한 시간은 cut 뒤의 행사 종료에 영향을 받으므로 학습과 검증에서 모두 뺀다.
경기가 자정을 넘겨 cut 뒤에 끝날 수 있으면 --schedule로 사전 일정을 넣어야 그날이 평시에서 빠진다.
--prior는 미리 집계한 값이라 여기서 거르지 못한다. --cut 전 경기로만 만든 파일을 넣어야 한다.
관객 수는 경기 전에 알 수 있는 값으로 추정해 쓴다. 공연 종료는 자료의 추정 종료 시각이다.
운영 파일의 평시와 야구는 movement.json에서 옮겼다. 잠실 공연은 train_jamsil_shows.py에서 시간대별로 보정한다.
"""

import argparse
import csv
import json
import statistics as st
import sys
from calendar import monthrange
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from scipy.optimize import nnls

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))
from prediction.taxi_demand import OFFSETS, PACK, exposure  # noqa: E402

N = len(OFFSETS)


def show_car_share(data, cut):
    until = cut.date().isoformat()
    subway = {
        (r["date"], r["hour"]): float(r["exit_people"])
        for r in records(data / "train_hourly.csv") if r["date"] < until and r["exit_people"]
    }
    quiet, busy = defaultdict(list), []
    for r in records(data / "songpa_hourly.csv"):
        if r["dong"] != "11710670" or r["date"] >= until or int(r["baseball_count"]):
            continue
        rail = subway.get((r["date"], r["hour"]))
        if rail is None or not r["car_people"]:
            continue
        counts = np.array([float(r["car_people"]), rail])
        if not np.isfinite(counts).all() or counts.sum() <= 0:
            continue
        slot = (r["is_off"], r["hour"])
        ending = max(int(r["show_people_ending_now"]), int(r["show_people_ended_1h_ago"]))
        if not ending:
            quiet[slot].append(counts)
        elif ending >= 2000:
            busy.append((slot, counts))
    base = {slot: np.median(values, axis=0) for slot, values in quiet.items()}
    extra = [counts - base[slot] for slot, counts in busy if slot in base]
    if not extra or min(np.sum(extra, axis=0)) <= 0:
        raise ValueError("SHOW_TRAVEL_UNOBSERVED")
    car, rail = np.sum(extra, axis=0)
    print("공연 시간, 차 증가, 지하철 증가", len(extra), car, rail)
    return float(car / (car + rail))


def show_taxi(curve, shows, car_share, hours, rides_per_show):
    rates = {int(r["hour"]): float(r["taxi_rides_per_100"]) for r in records(hours)}
    if rates.keys() != set(range(24)) or min(finite(list(rates.values()), "시간대별 택시")) < 0:
        raise ValueError("SHOW_TAXI_HOURS")
    end = round(st.mean(minutes for minutes, _ in shows) / 5) * 5
    people = st.mean(n for _, n in shows)
    exits = np.repeat(curve, 3) * people / (3 * sum(curve))
    total = sum(n * car_share * rates[(end + offset) // 60 % 24] / 100
                for n, offset in zip(exits, range(OFFSETS.start, OFFSETS.stop, 5), strict=True))
    if total <= 0 or rides_per_show <= 0:
        raise ValueError("SHOW_TAXI_INVALID")
    print("평균 종료 분, 평균 관객, 보정 전 건수", end, people, total)
    return {"car_share": car_share, "rides_per_100": [rates[h] for h in range(24)],
            "scale": float(rides_per_show / total)}


def parent(grid):
    return f"다사{int(grid[2:6]) // 50:03d}{int(grid[6:]) // 50:03d}"


def area_rides(taxi, dongs, events, grids):
    cells = {parent(g) for g in grids}
    total, near, people = defaultdict(float), defaultdict(float), defaultdict(float)
    for r in records(taxi):
        if r["500미터격자"] in cells:
            total[r["년월"].replace("-", "")] += float(r["영업건수(건)"].replace(",", ""))
    for r in records(dongs):
        if r["dong"] != "11710670":
            near[r["month"].replace("-", "")] += float(r["rides"])
    for r in records(events):
        people[r["date"][:7].replace("-", ""), r["kind"]] += float(r["people"] or 0) / 10000
    months = sorted(total)
    if len(months) < 12 or not near.keys() >= set(months):
        raise ValueError("AREA_MONTHS")
    days = np.array([monthrange(int(m[:4]), int(m[4:]))[1] for m in months])
    season = np.array([near[m] for m in months]) / days
    x = np.c_[days * season / season.mean(), [[people[m, k] for k in ("baseball", "show")] for m in months]]
    y = np.array([total[m] for m in months])
    weight = 1 / np.sqrt(days)
    coef = finite(nnls(x * weight[:, None], y * weight)[0], "행사장 칸 승차")
    if min(coef) <= 0:
        raise ValueError("AREA_RIDES_UNOBSERVED")
    print("행사장 칸 평소 하루, 야구 1만 명, 공연 1만 명", coef, "월 오차", np.mean(np.abs(x @ coef - y) / y))
    return [float(n) for n in coef]


def scale_to_area(taxi, daily, baseball):
    ratio = daily / st.mean(sum(hours.values()) for hours in taxi["background"].values())
    taxi["background"] = {d: {h: n * ratio for h, n in hours.items()} for d, hours in taxi["background"].items()}
    taxi["per_10k"] = [n * baseball / sum(taxi["per_10k"]) for n in taxi["per_10k"]]


def quiet_people(data, cut):
    groups = defaultdict(list)
    for r in records(data / "songpa_hourly.csv"):
        events = (r["show_count"], r["baseball_count"], r["basketball_count"], r["other_event"])
        if (r["dong"] == "11710670" and r["car_people"] and int(r["hour"]) < 24
                and datetime.fromisoformat(r["date"]) < cut and not any(float(n or 0) for n in events)):
            groups[r["weekday"], r["hour"]].append(float(r["car_people"]))
    return {key: st.median(values) for key, values in groups.items()}


def drop_event_leak(base, quiet):
    fixed = {day: dict(hours) for day, hours in base.items()}
    for hour in {h for _, h in quiet}:
        rates = {day: base[day][hour] / quiet[day, hour] for day in base if quiet.get((day, hour))}
        limit = 1.5 * st.median(rates.values())
        usual = st.median(r for r in rates.values() if r <= limit)
        for day, rate in rates.items():
            if rate > limit:
                fixed[day][hour] = quiet[day, hour] * usual
    return fixed


def records(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        yield from csv.DictReader(f)


def game_start(r):
    return datetime.strptime(r["date"] + r["scheduled"], "%Y%m%d%H:%M")


def finite(values, name):
    values = np.array(values, dtype=float)
    if not np.isfinite(values).all():
        raise ValueError(f"비유한값: {name}")
    return values


def midnight(text):
    """팩은 적용 시작을 날짜로만 저장하므로 학습 경계도 한국 시각 자정만 받는다."""
    cut = datetime.fromisoformat(text)
    if cut.tzinfo or cut != datetime(cut.year, cut.month, cut.day):
        raise argparse.ArgumentTypeError(f"시간대 없는 자정이어야 함: {text}")
    return cut


def attendance_model(kbo, prior, cut):
    """2023~2024년 경기 중 cut 전 경기로 만든 관객 수 추정 함수 (능형 회귀)."""

    def features(r):
        t = game_start(r)
        rival = r["game_id"][8:10] + str(int(t.weekday() >= 4))
        row = [
            prior["rates"].get(rival, prior["overall"]),
            t.weekday() >= 5,
            t.weekday() == 4,
            t.month,
            t.month in (7, 8),
            t.hour,
            r["series"] == "1",
            r["series"] not in ("0", "1"),
            r["home"] == "LG",
        ]
        return finite(row, "관객 수 입력")

    until = min("20250101", cut.strftime("%Y%m%d"))
    rows = [r for r in records(kbo) if "20230101" <= r["date"] < until and r["scheduled"]]
    if not rows:
        raise ValueError(f"관객 수 학습 자료 없음: {until} 전")
    x = np.array([features(r) for r in rows])
    y = np.array([int(r["attendance"]) for r in rows], dtype=float)
    mu, scale = x.mean(0), x.std(0)
    scale[scale == 0] = 1

    def standard(x):
        return np.clip((x - mu) / scale, -3, 3)

    z = standard(x)
    # macOS의 행렬곱(@)은 정상 값에도 경고를 내서 einsum으로 같은 값을 계산한다
    gram = np.einsum("ni,nj->ij", z, z) + 10 * np.eye(z.shape[1])
    coef = finite(np.linalg.solve(gram, np.einsum("ni,n->i", z, y - y.mean())), "관객 수 계수")
    return lambda r: round(float(np.clip(y.mean() + standard(features(r)) @ coef, 0, y.max())))


def load_sessions(games, concerts, attendance, first, cut, schedule=None):
    """종료 날짜별 (종류, 종료, 관객 수)와 평시에서 뺄 날짜.

    평시에서 뺄 날은 cut 전에 알 수 있던 일정과 cut 전에 끝난 경기로만 정한다.
    games는 끝난 경기 기록이라 cut 뒤에 끝난 경기가 있다는 것도 사후 정보다.
    """
    sessions, blocked = defaultdict(list), set()
    for r in records(schedule) if schedule else ():
        blocked.add(datetime.strptime(r["date"], "%Y%m%d").date())
    for r in records(concerts):
        day = datetime.fromisoformat(r["scheduled_kst"]).date()
        blocked.add(day)
        if r["estimated_end_kst"]:
            end = datetime.fromisoformat(r["estimated_end_kst"])
            sessions[end.date()].append(("CONCERT", end, 0))
    since = first - timedelta(days=1)  # 전날 밤 경기가 자료 첫날 새벽에 영향을 준다
    for r in records(games):
        if r["date"] >= since.strftime("%Y%m%d"):
            end = datetime.fromisoformat(r["actual_end_kst"])
            if end < cut:
                blocked.add(game_start(r).date())
            sessions[end.date()].append(("BASEBALL", end, attendance(r)))
    return sessions, blocked


def effects(t, sessions):
    """t부터 한 시간에 영향을 주는 행사의 (종류, 칸별 비율, 관객 수). 자정을 넘는 영향도 찾는다."""
    for days in (-1, 0, 1):
        for kind, end, people in sessions.get(t.date() + timedelta(days=days), ()):
            part = np.array(exposure((t - end).total_seconds() / 60, 60))
            if part.any():
                yield kind, part, people


def background(regular):
    """요일·시각 평균. 표본이 적으면 평일이나 주말 중앙값에 가깝게 당긴다."""
    result = {}
    for d in range(7):
        row = result[str(d)] = {}
        for h in range(24):
            hour = [(t, y) for t, y in regular if t.hour == h]
            same = [y for t, y in hour if t.weekday() == d]
            group = [y for t, y in hour if (t.weekday() >= 5) == (d >= 5)] or [y for _, y in hour]
            if not group:
                raise ValueError(f"평시 자료 없음: {h}시")
            row[str(h)] = (sum(same) + 3 * st.median(group)) / (len(same) + 3)
    return result


def features(t, sessions):
    v = np.zeros(2 * N)
    for kind, part, people in effects(t, sessions):
        if kind == "BASEBALL":
            v[:N] += part * people / 10000
        else:
            v[N:] += part
    return v


def fit(table, sessions, blocked, cut):
    """평시를 먼저 정하고, 행사 시간에서 평시를 뺀 나머지로 경기와 공연 증가분을 함께 푼다.

    행사는 종료 60분 전부터 영향을 주므로 cut 직전 한 시간의 입력은 cut 뒤의 실제 종료에 좌우된다.
    학습 시점에 모르는 값이라 그 시간은 행사 유무와 관계없이 평시와 행사 학습에서 모두 뺀다.
    """
    last = cut + timedelta(minutes=OFFSETS.start - 60)  # 학습에 쓰는 마지막 시간의 시작
    base = background(
        [
            (t, y)
            for t, y in table.items()
            if t <= last and t.date() not in blocked and not any(effects(t, sessions))
        ]
    )
    rows = [
        (t, v, y, base[str(t.weekday())][str(t.hour)])
        for t, y in sorted(table.items())
        if (v := features(t, sessions)).any()
    ]
    train = [(v, y - b) for t, v, y, b in rows if t <= last]
    smooth = np.kron(np.eye(2), np.diff(np.eye(N), n=2, axis=0))
    design = np.vstack([[v for v, _ in train], 3 * smooth, 0.8 * np.eye(2 * N)])
    target = np.pad([y for _, y in train], (0, len(design) - len(train)))
    weights = nnls(design, target)[0]
    test = [(y, b, b + v @ weights) for t, v, y, b in rows if t >= cut]
    if test:
        y, b, p = np.array(test).T
        print(f"검증 {len(y)}시간 MAE: 평시만 {abs(y - b).mean():.2f}, 모델 {abs(y - p).mean():.2f}")
    day = cut.date().isoformat()
    return {
        "background": base,
        "per_10k": weights[:N].tolist(),
        "show": weights[N:].tolist(),
        "training_hours": len(train),
        "cut": day,
        "apply_from": day,
    }


def locations(path, grids, month):
    """500m 격자의 영업 건수를 그 안의 대상 250m 격자끼리만 똑같이 나눈다.

    대상이 2칸뿐이면 그 2칸이 전부 나눠 갖는다. 대상이 아닌 칸의 몫은 따로 빼지 않는다.
    """
    volume = {}
    for r in records(path):
        if r["년월"] < month:
            key = r["500미터격자"]
            volume[key] = volume.get(key, 0) + float(r["영업건수(건)"])
    parents = {g: parent(g) for g in grids}
    return {g: volume[p] / list(parents.values()).count(p) for g, p in parents.items()}


def main(argv=None):
    parser = argparse.ArgumentParser()
    for name in ("hourly", "games", "concerts", "kbo", "prior", "taxi-500m", "out"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--schedule", type=Path, help="cut 전에 공개된 경기 일정 CSV (date 열)")
    parser.add_argument("--cut", type=midnight, default=datetime(2026, 1, 1))
    a = parser.parse_args(argv)
    table = {
        datetime.fromisoformat(r["kst"]): float(r["taxi"]) for r in records(a.hourly) if r["taxi"]
    }
    prior = json.loads(a.prior.read_text(encoding="utf-8"))
    attendance = attendance_model(a.kbo, prior, a.cut)
    sessions, blocked = load_sessions(
        a.games, a.concerts, attendance, min(table).date(), a.cut, a.schedule
    )
    pack = {
        "grids": PACK["grids"],
        "taxi": fit(table, sessions, blocked, a.cut),
        "spatial_taxi": locations(a.taxi_500m, PACK["grids"], a.cut.strftime("%Y-%m")),
    }
    text = json.dumps(pack, ensure_ascii=False, indent=2, allow_nan=False)
    a.out.write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
