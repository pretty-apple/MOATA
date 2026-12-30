from collections.abc import Collection
from datetime import datetime

from dispatch import rules


def askable(need: dict, drivers: list[dict], now: datetime, tried: Collection[str] = ()) -> list[dict]:
    """배차 규칙상 태울 수 있고 길찾기가 필요한 기사. 그 지점에서 기다리는 차는 묻지 않는다."""
    return [d for d in drivers if d["driver_id"] not in tried and rules.check_driver(need, d, now) is None
            and not (d["phase"] == "WAITING" and d["zone_id"] == need["zone_id"])]


async def collect(estimate, zone: dict, need: dict, drivers: list[dict], now: datetime, tried: Collection[str] = (),
                  recheck_driver_id: str | None = None) -> dict:
    """{(shift_id, zone_id): {status, eta, computed_at, recorded_at, seq}}. 확인하지 못한 차도 남긴다."""
    if zone["zone_id"] != need["zone_id"]:
        raise ValueError("ZONE_MISMATCH")
    cars = askable(need, drivers, now, tried)
    keys = ("driver_id", "vehicle_id", "shift_id", "lat", "lng", "recorded_at")
    rows = await estimate(zone, [{k: d[k] for k in keys} for d in cars], now, recheck_driver_id=recheck_driver_id) if cars else []
    by_car = {(d["driver_id"], d["vehicle_id"]): d for d in cars}
    etas = {}
    for row in rows:
        car = by_car[row["driver_id"], row["vehicle_id"]]
        etas[car["shift_id"], need["zone_id"]] = {
            "status": row["status"], "eta": datetime.fromisoformat(row["eta"]) if row["status"] == "OK" else None,
            "computed_at": now, "recorded_at": car["recorded_at"], "seq": car["seq"]}
    return etas
