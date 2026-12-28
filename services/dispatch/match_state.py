from datetime import datetime, timedelta

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import repository as repo
from dispatch import rules


def _up(at: datetime) -> str:
    return utc_z((at + timedelta(microseconds=999_999)).replace(microsecond=0))


async def load_state(conn: AsyncConnection, job_id: str, supply: dict) -> dict:
    """매칭 선택(selection.py)이 보는 지금의 호출·차량·칸. 잠금 없이 읽고, 확보할 때 다시 검사한다."""
    async with conn.transaction():
        job = await repo.row(conn, "select request_body from dispatch_jobs where job_id = %s", job_id)
        request = job["request_body"]
        windows = _windows(request)
        calls = await repo.rows(
            conn, "select c.call_id, c.version, p.route_version, c.wait_limit_at, c.status from calls c join parties p using (party_id)"
            " where c.call_id = any(%s) order by c.call_id", [c["call_id"] for c in request["calls"]])
        now = await repo.clock(conn)
        zones = await repo.rows(
            conn, "select zone_id, pickup_point_id, stop_seconds, status from zones join dispatch_pickup_policy using (zone_id)"
            " where pickup_point_id = any(%s) order by zone_id", list(windows))
        drivers = await repo.load_drivers(conn)
        stop = max((z["stop_seconds"] for z in zones), default=1)
        vehicles = _vehicles(zones, drivers, supply, windows, now)
        bays = []
        for zone in zones:
            start = max(now, windows[zone["pickup_point_id"]][0])
            end = windows[zone["pickup_point_id"]][1] + timedelta(seconds=stop)
            bays += [await _bay(conn, zone, bay, start, end, stop, now) for bay in await repo.rows(
                conn, "select bay_id, status from bays where zone_id = %s order by bay_id", zone["zone_id"])]
    return {"job_id": job_id, "now": utc_z(now), "route_cost_version": supply["route_cost_version"], "required_stop_seconds": stop,
            "latest_calls": [{"call_id": c["call_id"], "version": c["version"], "party_route_version": c["route_version"],
                              "wait_limit_at": utc_z(c["wait_limit_at"]), "status": c["status"]} for c in calls],
            "vehicles": vehicles, "bays": bays}


def _windows(request: dict) -> dict[str, tuple[datetime, datetime]]:
    found = {}
    for call in request["calls"]:
        for place in call["pickup_candidates"]:
            since, until = (datetime.fromisoformat(place["boarding_window"][k]) for k in ("from", "until"))
            was = found.get(place["pickup_point_id"], (since, until))
            found[place["pickup_point_id"]] = min(was[0], since), max(was[1], until)
    return found


def _vehicles(zones: list, drivers: list, supply: dict, windows: dict, now: datetime) -> list[dict]:
    """차 한 대는 가장 빨리 닿는 지점 한 곳에만 내놓는다."""
    best = {}
    for zone in zones:
        need = {"proposal_id": "", "zone_id": zone["zone_id"], "pickup_at": windows[zone["pickup_point_id"]][1], "seat_count": 1,
                "is_pool": True}
        for driver in rules.rank_drivers(need, drivers, supply, set(), now)[0]:
            eta = rules.eta_of(need, driver, supply, now)
            if driver["vehicle_id"] not in best or eta < best[driver["vehicle_id"]][0]:
                best[driver["vehicle_id"]] = eta, {
                    "vehicle_id": driver["vehicle_id"], "pickup_point_id": zone["pickup_point_id"], "eligible": True,
                    "taxi_type": driver["taxi_type"], "free_seats": min(driver["capacity"], driver["vehicle_capacity"]), "eta": _up(eta)}
    return [row for _, row in best.values()]


async def _bay(conn: AsyncConnection, zone: dict, bay: dict, start: datetime, end: datetime, stop: int, now: datetime) -> dict:
    place = {"zone_id": zone["zone_id"], "status": zone["status"], "bay": bay}
    row = {"bay_id": bay["bay_id"], "pickup_point_id": zone["pickup_point_id"]}
    if start >= end or await repo.row(conn, "select 1 from reservations where bay_id = %s and status = 'OCCUPIED'", bay["bay_id"]):
        return {**row, "available": False, "free_from": utc_z(start), "free_until": utc_z(start)}
    taken = await repo.rows(
        conn, "select start_at, end_at from reservations where bay_id = %s and end_at > %s and start_at < %s and status <> 'RELEASED'"
        " and (status <> 'HELD' or expires_at > %s) order by start_at", bay["bay_id"], start, end, now)
    free_from, free_until = start, end
    for r in taken:
        if r["start_at"] - free_from >= timedelta(seconds=stop):
            free_until = r["start_at"]
            break
        free_from = max(free_from, r["end_at"])
    is_open = await repo.find_block(conn, place, start, end, now) is None and free_until - free_from >= timedelta(seconds=stop)
    return {**row, "available": is_open,
            "free_from": _up(free_from), "free_until": utc_z(max(free_until, free_from))}
