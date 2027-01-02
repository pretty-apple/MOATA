"""실제 근무와 위치를 공급 스냅샷으로 만들고, 지점마다 언제 닿는지 기존 내비에 묻는다."""
import logging
import time
from collections.abc import Collection, Iterable, Mapping
from datetime import datetime

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import repository as repo
from dispatch import rules
from dispatch.zone_supply import NEED
from navigation.graph import distance_meters
from planning.contract import SLOT_SECONDS, PlanningError, fingerprint, parse

log = logging.getLogger("uvicorn.error")
ETA_SECONDS = 30  # 모든 지점의 조회가 함께 쓰는 시간. 계획의 수명보다 충분히 짧아야 한다
ARRIVED_METERS = 60  # 수락한 차가 이 안에 있으면 지점에 온 것으로 본다. 대기 순번이나 운행 도착으로 쓰지 않는다
MOVED_METERS = 150  # 도착 시간을 계산한 곳에서 이보다 멀어졌으면 그 시간을 쓰지 않는다
MAX_METERS_PER_SECOND = 25  # 직선거리를 이 속도로도 못 오는 차는 묻지 않는다
NEAR_METERS = MAX_METERS_PER_SECOND * 20 * 60  # 계획의 마지막 구간은 늦어도 20분 뒤에 시작한다. 이보다 먼 차는 이 행사장의 공급이 아니다


def check(driver: Mapping, now: datetime) -> str | None:
    """지금 새로 부를 수 없는 이유. 차종은 가리지 않는다. 일행과 차종이 맞는지는 배분이 본다."""
    return rules.check_driver({**NEED, "taxi_type": driver["taxi_type"]}, driver, now)


def _check_all(rows: Collection[Mapping], now: datetime, centers: Mapping[str, tuple]) -> dict[str, str | None]:
    """{근무: 부를 수 없는 이유}. 행사장 근처에 쓸 수 있는 차가 없는데 위치가 끊긴 차가 있으면 0대가 아니라 모르는 것이다."""
    reasons = {d["shift_id"]: check(d, now) for d in rows}

    def has_near(reason: str | None) -> bool:
        return any(reasons[d["shift_id"]] == reason and _may_be_near(d, centers) for d in rows)
    if has_near("LOCATION_STALE") and not has_near(None):
        raise PlanningError("SUPPLY_UNKNOWN")
    return reasons


def _may_be_near(driver: Mapping, centers: Mapping[str, tuple]) -> bool:
    """마지막 위치가 출발 격자에서 NEAR_METERS 안인지. 위치를 받은 적이 없으면 멀다고 볼 수 없다."""
    last = driver["last"]
    return last is None or any(distance_meters(last, (lat, lng)) <= NEAR_METERS for lng, lat in centers.values())


async def load(conn: AsyncConnection) -> list[dict]:
    """모든 근무. 로그인이 끊겨 load_drivers가 가린 위치도 last에는 남긴다. 먼 도시의 차인지 볼 때만 쓰고, 부를 차를 고르는 데는 쓰지 않는다."""
    drivers = await repo.load_drivers(conn)
    hidden = {r["shift_id"]: (r["lat"], r["lng"]) for r in await repo.rows(
        conn, "select shift_id, st_y(position::geometry) as lat, st_x(position::geometry) as lng from dispatch_presence where shift_id = any(%s)",
        [d["shift_id"] for d in drivers if d["lat"] is None])}
    return [{**d, "last": hidden.get(d["shift_id"]) if d["lat"] is None else (d["lat"], d["lng"])} for d in drivers]


async def read(conn: AsyncConnection, now: datetime, centers: Mapping[str, tuple]) -> dict:
    """빈 차만 담은 {snapshot_id, drivers}. 위치가 오래됐거나 배차·운행·응답 중인 차는 dispatch.rules가 거른다."""
    rows = await load(conn)
    reasons = _check_all(rows, now, centers)
    found = [d for d in rows if reasons[d["shift_id"]] is None]
    received = {r["shift_id"]: r["received_at"] for r in await repo.rows(
        conn, "select shift_id, received_at from dispatch_presence where shift_id = any(%s)", [d["shift_id"] for d in found])}
    drivers = [{"driver_id": d["driver_id"], "vehicle_id": d["vehicle_id"], "shift_id": d["shift_id"], **_ability(d),
                "observed_at": utc_z(d["recorded_at"]), "received_at": utc_z(received[d["shift_id"]]), "lat": d["lat"], "lng": d["lng"],
                "phase": d["phase"], "zone_id": d["zone_id"], "recorded_at": d["recorded_at"]} for d in found]
    keys = [[d[k] for k in ("driver_id", "vehicle_id", "shift_id", "observed_at", "phase", "zone_id")] for d in drivers]
    return {"snapshot_id": f"fleet-{fingerprint([utc_z(now), keys])}", "drivers": drivers}


def _ability(driver: Mapping) -> dict:
    return {"seats": min(driver["capacity"], driver["vehicle_capacity"]), "can_pool": driver["is_pool_dispatch_enabled"], "taxi_type": driver["taxi_type"]}


async def locate(snapshot: Mapping, doc: Mapping, estimate, at: datetime, offered: Collection[str] = ()) -> dict:
    """계획에 뽑힌 지점까지의 경로를 붙여 decide가 받는 공급 문서로 만든다.

    내비가 한 곳도 답하지 못하면 빈 차가 0대인 것과 구분해 멈춘다. 한 지점만 실패하면 그 지점에는 추천하지 않는다.
    """
    sites = _sites(doc)
    # 이미 추천한 차는 직선거리만 보고 빼면 같은 호출에 다른 차를 또 부른다
    seconds = (max((parse(row["start"]) for row in doc["rows"]), default=at) - at).total_seconds() + SLOT_SECONDS
    routes: dict[str, dict] = {d["shift_id"]: {} for d in snapshot["drivers"]}
    unknown: dict[str, list] = {d["shift_id"]: [] for d in snapshot["drivers"]}
    deadline, asked, answered = time.monotonic() + ETA_SECONDS, 0, 0
    for candidate_id, site in sites.items():
        lng, lat = site["driver_point"]
        far = {d["shift_id"] for d in snapshot["drivers"]
               if distance_meters((d["lat"], d["lng"]), (lat, lng)) > MAX_METERS_PER_SECOND * seconds}
        near = [d for d in snapshot["drivers"] if d["shift_id"] in offered or d["shift_id"] not in far]
        if not near:
            continue
        pickup = {"pickup_point_id": candidate_id, "lat": lat, "lng": lng, "heading_degrees": site["heading"]}
        cars = [{k: d[k] for k in ("driver_id", "vehicle_id", "shift_id", "lat", "lng", "recorded_at")} for d in near]
        shift_of = {(d["driver_id"], d["vehicle_id"]): d["shift_id"] for d in near}
        for row in await estimate(pickup, cars, at, deadline=deadline):
            asked += 1
            answered += row["status"] in ("OK", "NO_ROUTE")
            if row["status"] not in ("OK", "NO_ROUTE"):
                unknown[shift_of[row["driver_id"], row["vehicle_id"]]].append(candidate_id)
            if row["status"] == "OK":  # 요청한 방향으로 들어오는 경로만 답하므로 지점의 방향을 그대로 적는다
                shift_id = shift_of[row["driver_id"], row["vehicle_id"]]
                routes[shift_id][candidate_id] = {"approach": site["approach"], "eta_sec": row["duration_seconds"],
                                                  "distance_m": row["distance_meters"], "is_far": shift_id in far}
    if asked and not answered:
        raise PlanningError("ETA_UNKNOWN")
    if asked > answered:
        log.warning("승차 지점까지의 시간을 모르는 차: %d/%d", asked - answered, asked)
    drivers = []
    for d in snapshot["drivers"]:
        drivers.append(_stand(d, sites, routes[d["shift_id"]], unknown[d["shift_id"]]))
    return {"snapshot_id": snapshot["snapshot_id"], "map_version": doc["context"]["map_version"], "drivers": drivers}


def refresh(supply: Mapping, doc: Mapping, rows: Collection[Mapping], now: datetime, centers: Mapping[str, tuple],
            destinations: Mapping | None = None) -> dict:
    """저장하기 직전에 다시 읽은 기사로 고친 공급. 부를 수 없게 된 차는 뺀다.

    계산한 뒤 멀리 움직였거나 계산하는 동안 다시 보인 차는 도착 시간을 모르는 차로 둔다. 새로 부르지는 않고, 이미 추천한 차인지 볼 때만 쓴다.
    """
    measured, sites = {d["shift_id"]: d for d in supply["drivers"]}, {**(destinations or {}), **_sites(doc)}
    reasons = _check_all(rows, now, centers)
    drivers = []
    for seen in rows:
        if reasons[seen["shift_id"]] is not None:
            continue
        d = measured.get(seen["shift_id"])
        has_left = d and d["state"] == "WAITING" and (seen["phase"], seen["zone_id"]) != ("WAITING", d["zone_id"])
        has_moved = not d or has_left or distance_meters((d["lat"], d["lng"]), (seen["lat"], seen["lng"])) > MOVED_METERS
        observed_at = utc_z(seen["recorded_at"])
        place = {k: seen[k] for k in ("driver_id", "vehicle_id", "shift_id", "lat", "lng", "phase", "zone_id", "recorded_at")}
        drivers.append(_stand({**place, **_ability(seen), "observed_at": observed_at, "received_at": max(d["received_at"], observed_at) if d else observed_at,
                               "has_moved": has_moved}, sites, *(({}, []) if has_moved else (d["routes"], d["unknown"]))))
    return {**supply, "drivers": drivers, "lost": sorted(i for i, reason in reasons.items() if reason == "LOCATION_STALE"),
            "uncounted": {d["shift_id"]: _ability(d) for d in rows if reasons[d["shift_id"]] and check({**d, "asked_by": None}, now) is None}}


def _stand(driver: Mapping, sites: Mapping[str, dict], routes: Mapping, unknown: list) -> dict:
    """기사가 지금 어느 지점에 있거나 가는지 붙인다."""
    zone_id = driver["zone_id"] if driver["phase"] != "NEARBY" else None
    here = next((k for k, s in sites.items() if zone_id and s["dispatch_zone_id"] == zone_id), None)
    near = _find_near(driver, sites)
    if driver["phase"] == "WAITING" and here in near:  # 도착 기록이 있고 지금도 그 자리에 있다. 다시 달려올 필요가 없다
        routes = {**routes, here: {"approach": sites[here]["approach"], "eta_sec": 0, "distance_m": 0}}
    return {**driver, "state": "IDLE" if driver["phase"] == "NEARBY" else driver["phase"], "candidate_id": here, "near": near,
            "routes": routes, "unknown": unknown}


def _find_near(driver: Mapping, sites: Mapping[str, dict]) -> list[str]:
    return sorted(k for k, s in sites.items()
                  if distance_meters((driver["lat"], driver["lng"]), (s["driver_point"][1], s["driver_point"][0])) <= ARRIVED_METERS)


def _sites(doc: Mapping) -> dict[str, dict]:
    found: Iterable[dict] = (s for row in doc["rows"] for s in row["selected"])
    return {s["candidate_id"]: s for s in found}
