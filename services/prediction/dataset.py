"""B가 줄 SUMO 학습 폴더를 읽어 (입력 x, 정답 y, 분할) 줄로 만든다.

    zone_inputs.csv entrance_inputs.csv entrances.csv labels/zone.csv
    labels/entrance.csv
    label_quality.csv (scenario_id, run_id, show_id, zone_id, entrance_id, bucket_at,
    target, valid)
    splits.csv (있으면. show_id나 run_id 같은 열과 split)

가정: label_quality는 목표마다 한 줄이고 target에 y_ 열 이름을 쓴다. 명세에 열이 적혀
있지 않아 B와 확인해야 한다.
"""

import hashlib
from collections import defaultdict
from pathlib import Path

from prediction.contract import COUNTS, KEY, read_csv
from prediction.features import build_road_features, build_zone_features
from prediction.targets import index_by_minute

RUN = ("scenario_id", "run_id", "show_id")
SPLITS = {
    "train": "train",
    "학습": "train",
    "valid": "valid",
    "val": "valid",
    "validation": "valid",
    "검증": "valid",
    "test": "test",
    "시험": "test",
}
ZONE_LABELS = [
    "y_new_people_5m",
    "y_new_people_10m",
    "y_waiting_people_5m",
    "y_waiting_people_10m",
]
ROAD_LABELS = ["y_travel_seconds_5m", "y_travel_seconds_10m"]


def read_table(path, needed):
    rows = read_csv(path)
    missing = set(needed) - set(rows[0] if rows else ())
    if missing:
        raise ValueError(f"{path.name}에 열이 없습니다: {', '.join(sorted(missing))}")
    return rows


def get_run_key(row):
    """같은 공연에서 나온 시드와 정책 변형은 한 묶음이다."""
    return row.get("demand_group") or row["show_id"]


def split_runs(rows, folder):
    """{run: split}과 기준 설명.

    제공된 분할이 먼저고, 없으면 공연 묶음을 날짜순으로 60/20/20으로 나눈다.
    """
    runs = {}
    for row in rows:
        run = tuple(row[k] for k in RUN)
        if run not in runs or row["bucket_at"] < runs[run]["bucket_at"]:
            runs[run] = row
    if (folder / "splits.csv").exists():
        given = read_table(folder / "splits.csv", ["split"])
        keys = [k for k in RUN if k in given[0]]
        if not keys:
            raise ValueError(
                "splits.csv에 scenario_id, run_id, show_id 중 하나가 필요합니다"
            )
        found = {tuple(r[k] for k in keys): r["split"] for r in given}
        names = {
            run: found.get(tuple(row[k] for k in keys)) for run, row in runs.items()
        }
        basis = "splits.csv"
    elif "split" in rows[0]:
        names, basis = (
            {run: row["split"] for run, row in runs.items()},
            "zone_inputs.csv의 split 열",
        )
    else:
        begins = {}
        for row in runs.values():
            begins[get_run_key(row)] = min(
                row["bucket_at"], begins.get(get_run_key(row), row["bucket_at"])
            )
        order = sorted(begins, key=lambda g: (begins[g], g))
        if len(order) < 3:
            raise ValueError(
                "공연 묶음이 3개보다 적어 학습·검증·시험으로 나눌 수 없습니다"
            )
        last, middle = max(1, round(len(order) * 0.2)), max(1, round(len(order) * 0.2))
        place = {
            g: (
                "test"
                if i >= len(order) - last
                else "valid"
                if i >= len(order) - last - middle
                else "train"
            )
            for i, g in enumerate(order)
        }
        names, basis = (
            {run: place[get_run_key(row)] for run, row in runs.items()},
            "공연 묶음 날짜순 60/20/20",
        )
    unknown = {str(v) for v in names.values() if v not in SPLITS}
    if unknown:
        raise ValueError(f"모르는 분할 이름: {', '.join(sorted(unknown))}")
    result, seen = {}, {}
    for run, row in runs.items():
        result[run] = SPLITS[names[run]]
        if seen.setdefault(get_run_key(row), result[run]) != result[run]:
            raise ValueError(f"같은 공연 묶음이 두 분할에 있습니다: {get_run_key(row)}")
    return result, basis


def read_labels(folder, name, names, keys):
    """{키: {목표: 값}}. label_quality에서 valid가 1인 목표만 남긴다."""
    rows = read_table(folder / "labels" / f"{name}.csv", [*keys, *names])
    quality = folder / "label_quality.csv"
    if not quality.exists():
        raise ValueError(
            "label_quality.csv가 없습니다. 유효한 정답을 구분할 수 없습니다"
        )
    valid = {
        (tuple(r.get(k) for k in keys), r["target"])
        for r in read_table(quality, [*keys, "target", "valid"])
        if r["valid"] == 1
    }
    result = {}
    for row in rows:
        key = tuple(row[k] for k in keys)
        if key in result:
            raise ValueError(f"{name} 정답 중복 {key}")
        result[key] = {n: row[n] if (key, n) in valid else None for n in names}
    return result


def calculate_fingerprint(folder):
    digest = hashlib.sha256()
    for path in sorted(Path(folder).rglob("*.csv")):
        digest.update(path.relative_to(folder).as_posix().encode() + path.read_bytes())
    return digest.hexdigest()[:12]


def load_dataset(folder):
    """(줄, 설명).

    구역 줄과 진입로 줄을 따로 만들어, 진입로가 여러 개여도 구역 인원을 두 번 세지
    않는다.
    """
    folder = Path(folder)
    zones = read_table(
        folder / "zone_inputs.csv", [*KEY, "bucket_at", "scheduled_end_at", *COUNTS]
    )
    splits, basis = split_runs(zones, folder)
    zone_y = read_labels(folder, "zone", ZONE_LABELS, [*KEY, "bucket_at"])
    roads = defaultdict(list)
    free = {
        r["entrance_id"]: r["free_flow_seconds"]
        for r in read_table(
            folder / "entrances.csv", ["zone_id", "entrance_id", "free_flow_seconds"]
        )
    }
    for r in read_table(
        folder / "entrance_inputs.csv",
        [
            *KEY,
            "entrance_id",
            "bucket_at",
            "entering_vehicle_count",
            "observed_travel_seconds",
        ],
    ):
        roads[tuple(r[k] for k in (*KEY, "bucket_at"))].append(r)
    road_y = read_labels(
        folder, "entrance", ROAD_LABELS, [*KEY, "entrance_id", "bucket_at"]
    )
    if (folder / "input_quality.csv").exists():
        print(
            "알림: input_quality.csv는 열 형식을 확인하기 전이라 읽지 않았습니다."
            " 빈칸만 결측으로 봅니다."
        )

    runs = defaultdict(list)
    for row in zones:
        runs[tuple(row[k] for k in RUN)].append(row)
    result, skipped = [], 0
    for run, rows in runs.items():
        for zone in sorted({r["zone_id"] for r in rows}):
            index = index_by_minute(rows, zone)
            for t, row in index.items():
                if any(row[name] is None for name in COUNTS):
                    skipped += 1  # 운영에서는 필수값이 빠진 입력을 받지 않는다
                    continue
                x = build_zone_features(index, t)
                common = dict(
                    run=run,
                    split=splits[run],
                    bucket_at=t,
                    minutes_to_end=x["minutes_to_end"],
                )
                key = (*run, zone)
                y = zone_y.get((*key, t), {})
                five, ten = y.get(ZONE_LABELS[0]), y.get(ZONE_LABELS[1])
                result.append(
                    {
                        **common,
                        "kind": "zone",
                        "place": zone,
                        "x": x,
                        "y": {
                            "new_5m": five,
                            "new_10m": ten,
                            "new_next": None
                            if five is None or ten is None
                            else ten - five,
                            "waiting_5m": y.get(ZONE_LABELS[2]),
                            "waiting_10m": y.get(ZONE_LABELS[3]),
                        },
                    }
                )
                for road in roads.get((*key, t), ()):
                    name = road["entrance_id"]
                    y = road_y.get((*key, name, t), {})
                    result.append(
                        {
                            **common,
                            "kind": "road",
                            "place": name,
                            "x": build_road_features(
                                x, {**road, "free_flow_seconds": free[name]}
                            ),
                            "y": {
                                "travel_5m": y.get(ROAD_LABELS[0]),
                                "travel_10m": y.get(ROAD_LABELS[1]),
                            },
                        }
                    )
    count = {
        s: len({run[2] for run, v in splits.items() if v == s})
        for s in ("train", "valid", "test")
    }
    return result, {
        "data": calculate_fingerprint(folder),
        "split_basis": basis,
        "shows": count,
        "skipped_rows": skipped,
    }
