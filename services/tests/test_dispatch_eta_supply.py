import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from dispatch import eta_supply, rules

NOW = datetime(2026, 12, 24, 13, 4, tzinfo=timezone.utc)
NEED = {"proposal_id": "p1", "zone_id": "B", "pickup_at": NOW + timedelta(minutes=10), "seat_count": 2, "is_pool": True}


def car(n, **changes):
    return {"driver_id": f"d{n}", "vehicle_id": f"v{n}", "shift_id": f"s{n}", "lat": 37.5, "lng": 127.0, "recorded_at": NOW, "seq": 1,
            "zone_id": None, "phase": "NEARBY", "arrived_at": None, "approval_status": "APPROVED", "driver_status": "ACTIVE",
            "is_pool_dispatch_enabled": True, "duty_status": "ONLINE", "has_trip": False, "asked_by": None, "vehicle_status": "ACTIVE",
            "taxi_type": rules.TAXI_TYPE, "is_same_driver": True, "is_same_vehicle": True, "valid_from": NOW - timedelta(days=1),
            "valid_to": None, "capacity": 4, "vehicle_capacity": 4, **changes}


def run(drivers, statuses, **kw):
    asked = []

    async def estimate(zone, candidates, depart_at, recheck_driver_id=None):
        asked.extend(c["driver_id"] for c in candidates)
        return [{**c, "status": statuses.get(c["driver_id"], "OK"), "eta": "2026-12-24T13:08:00Z"} for c in candidates]
    return asyncio.run(eta_supply.collect(estimate, {"zone_id": "B"}, NEED, drivers, NOW, **kw)), asked


def test_only_eligible_cars_are_asked():
    drivers = [car(1), car(2, recorded_at=NOW - timedelta(seconds=31)), car(3, duty_status="ASSIGNED"),
               car(4, zone_id="B", phase="WAITING", arrived_at=NOW), car(5, capacity=1), car(6)]
    assert run(drivers, {}, tried={"d6"})[1] == ["d1"]


def test_entries():
    etas, _ = run([car(1), car(2), car(3)], {"d2": "NO_ROUTE", "d3": "TIMEOUT"})
    assert [(k, v["status"], v["eta"] is None, v["seq"]) for k, v in etas.items()] == [
        (("s1", "B"), "OK", False, 1), (("s2", "B"), "NO_ROUTE", True, 1), (("s3", "B"), "TIMEOUT", True, 1)]


def test_other_zone_is_refused():
    with pytest.raises(ValueError):
        asyncio.run(eta_supply.collect(None, {"zone_id": "A"}, NEED, [car(1)], NOW))


def test_no_car_no_call():
    assert run([], {}) == ({}, [])
