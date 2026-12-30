"""한 구역·한 분의 모델 입력.

학습과 예측이 같은 함수를 쓰고, 기준 시각 t보다 뒤의 줄은 읽지 않는다.
"""

from prediction.baseline import capacity
from prediction.contract import ZONES, get_seconds_between, shift_utc

NOW = [
    "waiting_people",
    "unassigned_people",
    "provisional_people",
    "assigned_not_boarded_people",
    "available_vehicles",
    "inbound_vehicles",
    "occupied_bays",
    "free_bays",
    "expected_attendance",
]
SUMS = [(name, m) for name in ("new_people", "boarded_people") for m in (1, 5, 15)] + [
    ("canceled_people", 5),
    ("expired_people", 5),
]
ZONE = [
    "zone_no",
    "minutes_to_end",
    "is_closed",
    "capacity",
    "waiting_change_5m",
    *NOW,
    *(f"{name}_{m}m" for name, m in SUMS),
]
ROAD = [
    "free_flow_seconds",
    "entering_vehicle_count",
    "observed_travel_seconds",
    "zone_no",
    "minutes_to_end",
    "inbound_vehicles",
    "free_bays",
    "waiting_people",
    "new_people_5m",
    "is_closed",
]


def build_zone_features(index, t):
    """index는 {분: 줄}. 이력 중간이 비면 그 구간 합계는 None이다."""
    now = index[t]
    recent = [index.get(shift_utc(t, -60 * k)) for k in range(15)]

    def total(name, minutes):
        values = [row and row[name] for row in recent[:minutes]]
        return None if None in values else sum(values)

    before = recent[5]
    # 예정 시각. 실제 종료 시각은 미래 정보라 쓰지 않는다
    return {
        "zone_no": ZONES.index(now["zone_id"]),
        "minutes_to_end": (get_seconds_between(t, now["scheduled_end_at"]) / 60),
        "is_closed": int(now["is_closed"]),
        "capacity": capacity(index, t),
        "waiting_change_5m": (
            now["waiting_people"] - before["waiting_people"]
            if before and before["waiting_people"] is not None
            else None
        ),
        **{name: now[name] for name in NOW},
        **{f"{name}_{m}m": total(name, m) for name, m in SUMS},
    }


def build_road_features(zone, road):
    """road는 진입로 관측 한 줄 (entrance_observations와 같은 모양)."""
    return {
        **{name: zone[name] for name in ROAD if name in zone},
        **{name: road.get(name) for name in ROAD[:3]},
    }
