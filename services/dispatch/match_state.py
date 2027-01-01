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
        # shortcut: 한 호출이라도 거절한 기사는 이 작업에서 모두 뺀다. 한 작업에 여러 조를 함께 담게 되면(#539) 조마다 나눠 본다
        refused = await repo.find_refused(conn, [c["call_id"] for c in request["calls"]])
        drivers = [d for d in await repo.load_drivers(conn) if d["driver_id"] not in refused]
        stop = max((z["stop_seconds"] for z in zones), default=1)
        vehicles = _vehicles(zones, drivers, supply, windows, now)
        bays = []
        for zone in zones:
            start = max(now, windows[zone["pickup_point_id"]][0])
            end = windows[zone["pickup_point_id"]][1] + timedelta(seconds=stop)
            for bay in await repo.rows(conn, "select bay_id, status from bays where zone_id = %s order by bay_id", zone["zone_id"]):
                bays += await _bay(conn, zone, bay, start, end, stop, now)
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
    """차와 닿을 수 있는 지점마다 한 행. 같은 차를 두 조합에 쓰지 않는 것은 선택(selection.py)이 vehicle_id로 지킨다."""
    found = []
    for zone in zones:
        need = {"proposal_id": "", "zone_id": zone["zone_id"], "pickup_at": windows[zone["pickup_point_id"]][1], "seat_count": 1,
                "is_pool": True}
        for driver in rules.rank_drivers(need, drivers, supply, set(), now)[0]:
            found.append({"vehicle_id": driver["vehicle_id"], "pickup_point_id": zone["pickup_point_id"], "eligible": True,
                          "taxi_type": driver["taxi_type"], "free_seats": min(driver["capacity"], driver["vehicle_capacity"]),
                          "eta": _up(rules.eta_of(need, driver, supply, now))})
    return found


def free_spans(start: datetime, end: datetime, busy: list, stop: int) -> list[tuple[datetime, datetime]]:
    """[start, end)에서 busy [(low, high|None)]를 뺀, 정차 시간이 들어가는 구간들."""
    spans, at = [], start
    for low, high in sorted(busy, key=lambda b: b[0]):
        if low > at:
            spans.append((at, min(low, end)))
        at = max(at, high or end)
    spans.append((at, end))
    return [(a, b) for a, b in spans if b - a >= timedelta(seconds=stop)]


async def _bay(conn: AsyncConnection, zone: dict, bay: dict, start: datetime, end: datetime, stop: int, now: datetime) -> list[dict]:
    row = {"bay_id": bay["bay_id"], "pickup_point_id": zone["pickup_point_id"]}
    closed = [{**row, "available": False, "free_from": utc_z(start), "free_until": utc_z(start)}]
    place = {"zone_id": zone["zone_id"], "status": zone["status"], "bay": bay}
    # 구간이 비면 지금 닫혔는지만 본다. 앞으로의 통제는 아래에서 겹치는 부분만 뺀다
    if (start >= end or await repo.find_block(conn, place, now, now, now)
            or await repo.row(conn, "select 1 from reservations where bay_id = %s and status = 'OCCUPIED'", bay["bay_id"])):
        return closed
    taken = await repo.rows(
        conn, "select start_at, end_at from reservations where bay_id = %s and end_at > %s and start_at < %s and status <> 'RELEASED'"
        " and (status <> 'HELD' or expires_at > %s)", bay["bay_id"], start, end, now)
    controls = await repo.rows(
        conn, "select starts_at, ends_at from zone_controls where zone_id = %s and status <> all(%s) and (ends_at is null or ends_at > %s)"
        " and starts_at < %s", zone["zone_id"], list(repo.CONTROL_ENDED), now, end)
    busy = [(r["start_at"], r["end_at"]) for r in taken] + [(c["starts_at"], c["ends_at"]) for c in controls]
    spans = free_spans(start, end, busy, stop)
    return [{**row, "available": True, "free_from": _up(a), "free_until": utc_z(b)} for a, b in spans] or closed
