"""기사 도착 시각을 길찾기(C)에 물어 배차 규칙이 쓰는 모양으로 바꾼다. DB 트랜잭션 밖에서 부른다.

source = (estimate, 비용 버전 또는 그것을 읽는 함수). estimate(pickup, candidates, depart_at)는 후보마다 {vehicle_id, status, eta}를 한 건씩 준다.
답이 없거나 겹치거나 깨진 차만 모르는 것으로 두고, 나머지 차는 계속 쓴다.
shortcut: 연결 전에는 None이고, 그동안 기사 요청과 확정은 미뤄진다. 도착 시각을 지어내지 않는다.
"""
import logging
from collections.abc import Collection
from copy import deepcopy
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from dispatch import repository as repo
from dispatch import rules

log = logging.getLogger("uvicorn.error")

source = None


async def load(conn: AsyncConnection, zone_ids: Collection[str] = (), proposal_id: str | None = None, driver_id: str | None = None) -> dict:
    """진행 중인 제안의 승차 지점과 zone_ids까지 가는 시각을 모은다.

    proposal_id를 주면 그 제안의 지점만 묻는다. 응답 마감(15초) 안에 다른 제안의 조회를 기다리지 않게 한다. driver_id를 주면 그 기사만.
    """
    if source is None:
        return {"route_cost_version": None, "etas": {}}
    estimate, cost_version = source
    version = await _current(cost_version)
    async with conn.transaction():
        now = await repo.clock(conn)
        zones = await repo.rows(
            conn, "select zone_id, pickup_point_id, st_y(location::geometry) as lat, st_x(location::geometry) as lng from zones join dispatch_pickup_policy"
            " using (zone_id) where zone_id = any(%s) or zone_id in (select zone_id from dispatch_context join proposals using (proposal_id)"
            " where status = any(%s) and (%s::text is null or proposal_id = %s)) order by zone_id",
            list(zone_ids), list(repo.ACTIVE), proposal_id, proposal_id)
        drivers = await repo.load_drivers(conn) if zones else []
        if driver_id:
            drivers = [d for d in drivers if d["driver_id"] == driver_id]
    etas = {}
    for zone in zones:
        cars = {d["vehicle_id"]: d for d in drivers if d["recorded_at"] and now - d["recorded_at"] <= rules.LOCATION_AGE
                and not (d["phase"] == "WAITING" and d["zone_id"] == zone["zone_id"])}
        if not cars:
            continue
        asked = [{k: d[k] for k in ("driver_id", "vehicle_id", "lat", "lng", "recorded_at")} for d in cars.values()]
        for car, status, eta in _read(await _ask(estimate, zone, asked, now), zone, cars, now):
            etas[car["shift_id"], zone["zone_id"]] = {"status": status, "eta": eta, "computed_at": now, "recorded_at": car["recorded_at"], "seq": car["seq"]}
    if callable(cost_version) and await _current(cost_version) != version:
        version = None  # 도착 시각을 묻는 사이 비용이 바뀌었다. 어느 버전의 값인지 모른다
    return read_supply({"route_cost_version": version, "etas": etas})


async def _current(cost_version) -> str | None:
    if not callable(cost_version):
        return cost_version
    try:
        return await cost_version()
    except Exception:
        return None


def read_supply(supply: dict) -> dict:
    """부르는 쪽이 나중에 바꿔도 영향받지 않는 사본. 읽을 수 없는 비용 버전은 바뀐 것이 아니라 모르는 것으로 둔다."""
    version = supply["route_cost_version"]
    return {**deepcopy(supply), "route_cost_version": version if isinstance(version, str) and version.strip() else None}


async def _ask(estimate, zone: dict, asked: list[dict], now: datetime) -> list:
    """길찾기가 실패하면 이 지점의 답만 없는 것으로 본다. 다른 지점과 지점에서 기다리는 차는 계속 처리한다."""
    try:
        rows = await estimate(zone, asked, now)
    except TimeoutError:
        log.warning("도착 시각 조회가 제한 시간을 넘김: %s", zone["pickup_point_id"])
    except Exception:  # 외부 계산이 어떤 이유로 실패하든 부르는 배차 작업은 멈추지 않아야 한다
        log.exception("도착 시각을 조회하지 못함: %s", zone["pickup_point_id"])
    else:
        return rows if isinstance(rows, list) else []
    return []


def _read(rows: list, zone: dict, cars: dict[str, dict], now: datetime):
    """물어본 차에 대해 이 지점의 답이 정확히 한 건일 때만 쓴다. 기사·지점 ID는 답에 있으면 대조한다."""
    answers: dict[str, list[dict]] = {}
    for row in rows:
        vehicle_id = row.get("vehicle_id") if isinstance(row, dict) else None
        car = cars.get(vehicle_id) if isinstance(vehicle_id, str) else None
        if car and row.get("pickup_point_id", zone["pickup_point_id"]) == zone["pickup_point_id"] and row.get("driver_id", car["driver_id"]) == car["driver_id"]:
            answers.setdefault(car["vehicle_id"], []).append(row)
    for vehicle_id, found in answers.items():
        status, eta = found[0].get("status"), _instant(found[0].get("eta"))
        if len(found) != 1:
            log.warning("도착 시각 답이 겹쳐 쓰지 않음: %s", vehicle_id)
        elif status == "NO_ROUTE":
            yield cars[vehicle_id], status, None
        elif status == "OK" and eta and eta >= now - timedelta(seconds=1):  # 초 단위로 버린 시각까지는 받는다
            yield cars[vehicle_id], status, eta


def _instant(value) -> datetime | None:
    try:
        at = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else None
