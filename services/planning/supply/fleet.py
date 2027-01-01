"""실제 근무와 위치를 공급 스냅샷으로 만들고, 지점마다 언제 닿는지 기존 내비에 묻는다."""
import logging
import time
from collections.abc import Iterable, Mapping
from datetime import datetime

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import repository as repo
from dispatch import rules
from dispatch.zone_supply import NEED
from navigation.graph import distance_meters
from planning.contract import PlanningError, fingerprint, parse

log = logging.getLogger("uvicorn.error")
ETA_SECONDS = 30  # 모든 지점의 조회가 함께 쓰는 시간. 계획의 수명보다 충분히 짧아야 한다
ARRIVED_METERS = 60  # 수락한 차가 이 안에 있으면 지점에 온 것으로 본다. 대기 순번이나 운행 도착으로 쓰지 않는다
MOVED_METERS = 150  # 도착 시간을 계산한 곳에서 이보다 멀어졌으면 그 시간을 쓰지 않는다
MAX_METERS_PER_SECOND = 25  # 직선거리를 이 속도로도 못 오는 차는 묻지 않는다


async def read(conn: AsyncConnection, now: datetime) -> dict:
    """빈 차만 담은 {snapshot_id, drivers}. 위치가 오래됐거나 배차·운행·응답 중인 차는 dispatch.rules가 거른다."""
    found = [d for d in await repo.load_drivers(conn) if rules.check_driver(NEED, d, now) is None]
    received = {r["shift_id"]: r["received_at"] for r in await repo.rows(
        conn, "select shift_id, received_at from dispatch_presence where shift_id = any(%s)", [d["shift_id"] for d in found])}
    drivers = [{"driver_id": d["driver_id"], "vehicle_id": d["vehicle_id"], "shift_id": d["shift_id"], "seats": min(d["capacity"], d["vehicle_capacity"]),
                "observed_at": utc_z(d["recorded_at"]), "received_at": utc_z(received[d["shift_id"]]), "lat": d["lat"], "lng": d["lng"],
                "phase": d["phase"], "zone_id": d["zone_id"], "recorded_at": d["recorded_at"], "can_pool": d["is_pool_dispatch_enabled"]} for d in found]
    keys = [[d[k] for k in ("driver_id", "vehicle_id", "shift_id", "observed_at", "phase", "zone_id")] for d in drivers]
    return {"snapshot_id": f"fleet-{fingerprint([utc_z(now), keys])}", "drivers": drivers}


async def locate(snapshot: Mapping, doc: Mapping, estimate, at: datetime) -> dict:
    """계획에 뽑힌 지점까지의 경로를 붙여 decide가 받는 공급 문서로 만든다.

    내비가 한 곳도 답하지 못하면 빈 차가 0대인 것과 구분해 멈춘다. 한 지점만 실패하면 그 지점에는 추천하지 않는다.
    """
    sites = _sites(doc)
    last = max((parse(row["start"]) for row in doc["rows"]), default=at)
    routes: dict[str, dict] = {d["shift_id"]: {} for d in snapshot["drivers"]}
    deadline, asked, answered = time.monotonic() + ETA_SECONDS, 0, 0
    for candidate_id, site in sites.items():
        lng, lat = site["driver_point"]
        near = [d for d in snapshot["drivers"]
                if distance_meters((d["lat"], d["lng"]), (lat, lng)) <= MAX_METERS_PER_SECOND * (last - at).total_seconds()]
        if not near:
            continue
        pickup = {"pickup_point_id": candidate_id, "lat": lat, "lng": lng, "heading_degrees": site["heading"]}
        cars = [{k: d[k] for k in ("driver_id", "vehicle_id", "shift_id", "lat", "lng", "recorded_at")} for d in near]
        shift_of = {(d["driver_id"], d["vehicle_id"]): d["shift_id"] for d in near}
        for row in await estimate(pickup, cars, at, deadline=deadline):
            asked += 1
            answered += row["status"] in ("OK", "NO_ROUTE")
            if row["status"] == "OK":  # 요청한 방향으로 들어오는 경로만 답하므로 지점의 방향을 그대로 적는다
                routes[shift_of[row["driver_id"], row["vehicle_id"]]][candidate_id] = {
                    "approach": site["approach"], "eta_sec": row["duration_seconds"], "distance_m": row["distance_meters"]}
    if asked and not answered:
        raise PlanningError("ETA_UNKNOWN")
    if asked > answered:
        log.warning("승차 지점까지의 시간을 모르는 차: %d/%d", asked - answered, asked)
    at_zone = {s["dispatch_zone_id"]: k for k, s in sites.items() if s["dispatch_zone_id"]}
    drivers = []
    for d in snapshot["drivers"]:
        here = at_zone.get(d["zone_id"]) if d["phase"] != "NEARBY" else None
        if d["phase"] == "WAITING" and here:  # 확인된 도착 기록이 있는 차다. 다시 달려올 필요가 없다
            routes[d["shift_id"]][here] = {"approach": sites[here]["approach"], "eta_sec": 0, "distance_m": 0}
        drivers.append({**{k: d[k] for k in ("driver_id", "vehicle_id", "shift_id", "seats", "can_pool", "observed_at", "received_at", "lat", "lng", "phase", "zone_id")},
                        "state": "IDLE" if d["phase"] == "NEARBY" else d["phase"], "candidate_id": here, "near": _find_near(d, sites),
                        "routes": routes[d["shift_id"]]})
    return {"snapshot_id": snapshot["snapshot_id"], "map_version": doc["context"]["map_version"], "drivers": drivers}


def _find_near(driver: Mapping, sites: Mapping[str, dict]) -> str | None:
    far = {k: distance_meters((driver["lat"], driver["lng"]), (s["driver_point"][1], s["driver_point"][0])) for k, s in sites.items()}
    nearest = min(far, key=far.get, default=None)
    return nearest if nearest and far[nearest] <= ARRIVED_METERS else None


def is_still_there(driver: Mapping, now: Mapping) -> bool:
    """도착 시간을 계산한 뒤로 위치와 대기 상태가 그대로라고 볼 수 있는지. 위치 번호는 몇 초마다 올라 같기를 바랄 수 없다."""
    return ((driver["phase"], driver["zone_id"]) == (now["phase"], now["zone_id"]) and (not driver["can_pool"] or now["is_pool_dispatch_enabled"])
            and distance_meters((driver["lat"], driver["lng"]), (now["lat"], now["lng"])) <= MOVED_METERS)


def _sites(doc: Mapping) -> dict[str, dict]:
    found: Iterable[dict] = (s for row in doc["rows"] for s in row["selected"])
    return {s["candidate_id"]: s for s in found}
