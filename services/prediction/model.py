"""분 단위 모델.

목표마다 '기준선에서 얼마나 벗어나는지'를 배우고, 검증에서 기준선을 못 이기면 기준선을
쓴다.

신규 10분은 뒤 5분(next)을 따로 예측해 더하므로 항상 5분 값 이상이다.
"""

import hashlib
import json
import math
from pathlib import Path

import lightgbm as lgb
import numpy as np

from prediction.contract import round_half_up
from prediction.features import ROAD, ZONE

ZONE_TARGETS = ("new_5m", "new_next", "waiting_5m", "waiting_10m")
ROAD_TARGETS = ("travel_5m", "travel_10m")
TARGETS = ZONE_TARGETS + ROAD_TARGETS
PARAMS = dict(
    learning_rate=0.05,
    num_leaves=15,
    min_child_samples=40,
    subsample=0.8,
    subsample_freq=1,
    colsample_bytree=0.8,
    max_bin=127,
    seed=0,
    deterministic=True,
    force_row_wise=True,
    num_threads=4,
    verbose=-1,
)
OBJECTIVES = ("regression_l1", "regression")
ROUNDS, PATIENCE = 400, 30


def get_columns(target):
    return ROAD if target in ROAD_TARGETS else ZONE


def get_start_value(target, x):
    """모델이 출발하는 값. None이면 예측하지 않고 결측으로 둔다."""
    if target in ("new_5m", "new_next"):
        return x["new_people_5m"]
    if target in ("waiting_5m", "waiting_10m"):
        return x["waiting_people"]
    if x["observed_travel_seconds"] is not None:
        return x["observed_travel_seconds"]
    # 센서는 있는데 최근 5분에 나간 차가 없으면 평시 초에서 출발한다. 센서가 없으면
    # 결측이다
    return None if x["entering_vehicle_count"] is None else x["free_flow_seconds"]


def build_matrix(target, xs):
    return np.array(
        [[math.nan if x[c] is None else x[c] for c in get_columns(target)] for x in xs],
        float,
    )


class Model:
    """boosters에 없는 목표는 기준선을 그대로 쓴다."""

    def __init__(self, version, boosters, info):
        self.version, self.texts, self.info = version, boosters, info
        self.boosters = {
            name: lgb.Booster(model_str=text) for name, text in boosters.items()
        }

    def predict(self, target, xs):
        """정수 또는 None. 입력 순서와 같다."""
        starts = [get_start_value(target, x) for x in xs]
        if target not in self.boosters:
            if target in ROAD_TARGETS:  # 기준선은 관측이 없으면 결측이다
                return [x["observed_travel_seconds"] for x in xs]
            return starts
        if not xs:
            return []
        moves = self.boosters[target].predict(build_matrix(target, xs), num_threads=1)
        return [
            None if s is None else max(0, round_half_up(s + float(m)))
            for s, m in zip(starts, moves)
        ]

    def predict_zone(self, xs):
        first, later = self.predict("new_5m", xs), self.predict("new_next", xs)
        return {
            "new_5m": first,
            "new_10m": [
                None if a is None or b is None else a + b for a, b in zip(first, later)
            ],
            "waiting_5m": self.predict("waiting_5m", xs),
            "waiting_10m": self.predict("waiting_10m", xs),
        }

    def predict_road(self, xs):
        return {name: self.predict(name, xs) for name in ROAD_TARGETS}

    def save(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "model_version": self.version,
                    "info": self.info,
                    "boosters": self.texts,
                },
                ensure_ascii=False,
                indent=1,
            )
            + "\n",
            encoding="utf-8",
        )

    @classmethod
    def load(cls, path):
        saved = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(saved["model_version"], saved["boosters"], saved["info"])


def _calculate_mae(found, real):
    return float(np.mean(np.abs(np.array(found, float) - np.array(real, float))))


def _fit_booster(target, train, valid, objective):
    def data(rows, reference=None):
        base = np.array([get_start_value(target, r["x"]) for r in rows], float)
        return lgb.Dataset(
            build_matrix(target, [r["x"] for r in rows]),
            np.array([r["y"][target] for r in rows], float) - base,
            feature_name=get_columns(target),
            categorical_feature=["zone_no"],
            reference=reference,
            free_raw_data=False,
        )

    first = data(train)
    return lgb.train(
        {**PARAMS, "objective": objective, "metric": "l1"},
        first,
        ROUNDS,
        valid_sets=[data(valid, first)],
        callbacks=[lgb.early_stopping(PATIENCE, verbose=False)],
    )


def train_model(rows, prefix="LGBM-01", info=None):
    """rows는 dataset.load의 결과.

    train으로 배우고 valid로만 고른다. test 줄은 여기서 읽지 않는다.
    """
    boosters, choices = {}, {}
    for target in TARGETS:

        def usable(split):
            return [
                r
                for r in rows
                if r["split"] == split
                and r["y"].get(target) is not None
                and get_start_value(target, r["x"]) is not None
            ]

        known, valid = usable("train"), usable("valid")
        if not known or not valid:
            choices[target] = {
                "use": "baseline",
                "reason": "정답 없음",
                "train": len(known),
                "valid": len(valid),
            }
            continue
        real = [r["y"][target] for r in valid]
        base = _calculate_mae([get_start_value(target, r["x"]) for r in valid], real)
        best = (base, "baseline", None)
        for objective in OBJECTIVES:
            booster = _fit_booster(target, known, valid, objective)
            text = booster.model_to_string(num_iteration=booster.best_iteration)
            error = _calculate_mae(
                Model("", {target: text}, {}).predict(target, [r["x"] for r in valid]),
                real,
            )
            if error < best[0]:
                best = (error, objective, text)
        if best[2]:
            boosters[target] = best[2]
        choices[target] = {
            "use": best[1],
            "train": len(known),
            "valid": len(valid),
            "start_mae": round(base, 3),
            "valid_mae": round(best[0], 3),
        }
    info = {
        **(info or {}),
        "choices": choices,
        "features": {"zone": ZONE, "road": ROAD},
        "params": PARAMS,
        "lightgbm": lgb.__version__,
    }
    # 내용이 같으면 버전도 같다. 다시 학습해 달라지면 forecast_id도 달라진다
    digest = hashlib.sha256(
        json.dumps([boosters, info], sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()[:8]
    return Model(f"{prefix}-{digest}", boosters, info)
