from datetime import datetime, timedelta, timezone

import pytest

from dispatch import match_state

T = datetime(2026, 12, 24, 13, tzinfo=timezone.utc)


def at(seconds):
    return T + timedelta(seconds=seconds)


@pytest.mark.parametrize("busy, expected", [
    ([], [(0, 600)]),
    ([(100, 200)], [(0, 100), (200, 600)]),  # 중간 예약 뒤 구간도 남는다
    ([(400, 500)], [(0, 400), (500, 600)]),  # 앞으로의 통제는 겹치는 부분만 뺀다
    ([(30, 200), (250, 300)], [(300, 600)]),
    ([(100, None)], [(0, 100)]),
    ([(0, 600)], []),
])
def test_free_spans(busy, expected):
    taken = [(at(a), None if b is None else at(b)) for a, b in busy]
    assert match_state.free_spans(at(0), at(600), taken, 60) == [(at(a), at(b)) for a, b in expected]


def test_a_car_is_listed_at_every_point_it_can_reach(monkeypatch):
    monkeypatch.setattr(match_state.rules, "rank_drivers", lambda need, drivers, *a: (drivers, []))
    monkeypatch.setattr(match_state.rules, "eta_of", lambda need, *a: at(300 if need["zone_id"] == "A" else 360))
    zones = [{"zone_id": z, "pickup_point_id": f"P{z}"} for z in "AB"]
    cars = [{"driver_id": "D1", "vehicle_id": "V1", "taxi_type": "MEDIUM", "capacity": 3, "vehicle_capacity": 3}]
    rows = match_state._vehicles(zones, cars, {}, {"PA": (at(0), at(600)), "PB": (at(0), at(600))}, at(0), {"D1": ["C-1"]})
    assert [(r["vehicle_id"], r["pickup_point_id"], r["refused_calls"]) for r in rows] == [("V1", "PA", ["C-1"]), ("V1", "PB", ["C-1"])]
