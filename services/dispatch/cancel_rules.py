from datetime import datetime

REMATCH_REASONS = ("CANNOT_ARRIVE_ON_TIME", "ETC")
BREAKDOWN = "VEHICLE_BREAKDOWN"
NOT_BOARDED = ("WAITING", "CHECKED_IN", "PIN_VERIFIED", "RECHECK")


def driver_cancel(trip: dict, driver_id: str, state_version: int, reason: str, is_eligible: bool) -> dict:
    if trip["driver_id"] != driver_id:
        return {"error": "NOT_ASSIGNED_DRIVER"}
    if trip["state_version"] != state_version:
        return {"error": "STATE_VERSION_CONFLICT"}
    if trip["status"] != "ASSIGNED" or trip["started_at"] or trip["boarded_count"]:
        return {"error": "TRIP_NOT_CANCELABLE"}
    if reason not in (*REMATCH_REASONS, BREAKDOWN):
        return {"error": "INVALID_REASON"}
    is_broken = reason == BREAKDOWN
    return {"error": None, "duty_status": "OFFLINE" if is_broken or not is_eligible else "ONLINE", "can_rematch": not is_broken}


def after_cancel(wait_limit_at: datetime | None, now: datetime, can_rematch: bool) -> str:
    if not can_rematch:
        return "UNMATCHED"
    if wait_limit_at is None:
        return "HOLD"
    return "REMATCH" if now < wait_limit_at else "UNMATCHED"


def is_same_kept_pair(registered: list[str], selected: list[str], kept: list[list[str]], latest: dict, source_trip_id: str) -> bool:
    """latest = {호출: (최근 운행 ID, 취소 사유)}"""
    pair = set(registered)
    return (source_trip_id is not None and len(registered) == len(selected) == 2 and len(pair) == 2 and set(selected) == pair
            and any(len(k) == 2 and set(k) == pair for k in kept)
            and all(latest.get(call) == (source_trip_id, "DRIVER_CANCELED") for call in pair))


def no_show(passengers: list[dict], targets: list[str], *, arrived_at: datetime | None, deadline: datetime | None,
            has_server_call: bool, now: datetime) -> dict:
    """passengers는 운행 전체의 [{participant_id, status}]."""
    if arrived_at is None or arrived_at > now:
        return {"error": "NOT_ARRIVED"}
    if deadline is None or now < deadline:
        return {"error": "DEADLINE_NOT_PASSED"}
    if not has_server_call:
        return {"error": "CONTACT_NOT_CONFIRMED"}
    status = {p["participant_id"]: p["status"] for p in passengers}
    if not targets or any(status.get(t) not in NOT_BOARDED for t in targets):
        return {"error": "PASSENGER_NOT_ELIGIBLE"}
    absent = set(targets)
    return {"error": None, "no_show": sorted(absent),
            "ends_trip": all(i in absent or s == "NO_SHOW" for i, s in status.items())}
