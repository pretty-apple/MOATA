from datetime import datetime


def replacement_bays(current_bay_id: str, zone: dict, bays: list[dict], reservations: list[dict] | None, *, start_at: datetime,
                     end_at: datetime, now: datetime) -> list[str]:
    """같은 승차장의 대체 칸 후보. 확보는 아니다. zone·bay의 blocked = [(시작, 끝|None)], 없으면 근거 누락으로 본다."""
    if reservations is None or not all(map(_is_known, reservations)) or not zone.get("zone_id") or zone.get("status") != "OPEN" or _is_blocked(zone, start_at, end_at):
        return []
    taken = {r["bay_id"] for r in reservations if _is_taken(r, start_at, end_at, now)}
    refused = {b.get("bay_id") for b in bays
               if b.get("zone_id") != zone["zone_id"] or b.get("status") != "OPEN" or _is_blocked(b, start_at, end_at)}
    return sorted({b["bay_id"] for b in bays if b.get("bay_id")} - refused - taken - {current_bay_id})


def _is_known(r: dict) -> bool:
    keys = ["bay_id", "status", "start_at", "end_at", *(["expires_at"] if r.get("status") == "HELD" else [])]
    return all(r.get(k) is not None for k in keys)


def _is_blocked(place: dict, start_at: datetime, end_at: datetime) -> bool:
    spans = place.get("blocked")
    return spans is None or any(since is None or since < end_at and (until is None or until > start_at) for since, until in spans)


def _is_taken(r: dict, start_at: datetime, end_at: datetime, now: datetime) -> bool:
    if r["status"] == "RELEASED" or r["status"] == "HELD" and r["expires_at"] <= now:
        return False
    return r["status"] == "OCCUPIED" or r["start_at"] < end_at and r["end_at"] > start_at
