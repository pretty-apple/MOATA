"""기사 근무의 시작·복원·종료. 넘겨받은 연결만 쓰고 커밋하지 않는다. 기사 본인 확인은 부르는 쪽이 끝낸 뒤다.

거절은 ShiftRefused(사유)로 알리고 아무것도 바꾸지 않는다. 사유를 공개 오류로 옮기는 일은 명세 합의 뒤에 한다.
잠금 순서: 배차 공통 잠금 → 운행 → 기사 → 근무 → 차량 → 등록 (drivers/reviews.py와 같은 기사 → 근무).
"""
import sys
from collections.abc import Mapping
from datetime import datetime

from psycopg import AsyncConnection, errors

from core.http import utc_z
from dispatch import presence
from dispatch import repository as repo
from planning.supply import offers

LOCATION_LIMITS = {"lat": (-90, 90), "lng": (-180, 180), "accuracy_meters": (0, sys.float_info.max)}
ON_DUTY_CONFLICTS = ("shifts_active_driver", "shifts_active_vehicle")


class ShiftRefused(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _is_location(given) -> bool:
    if not isinstance(given, Mapping):
        return False
    for key, (low, high) in LOCATION_LIMITS.items():
        value = given.get(key)
        # 범위 비교만으로 NaN·무한대와 float에 담지 못하는 큰 정수까지 거른다
        if type(value) not in (int, float) or not low <= value <= high:
            return False
    return True


def _view(shift: dict) -> dict:
    return {"shift_id": shift["shift_id"], "vehicle_id": shift["vehicle_id"], "duty_status": shift["duty_status"],
            "online_at": utc_z(shift["online_at"])}


async def read_me(conn: AsyncConnection, driver_id: str) -> dict:
    """한 문장으로 읽어 기사·근무·차량이 같은 시점의 것이 되게 한다.

    차량은 지금 start가 고를 차만 준다. 열린 근무는 그 차가 없어도 근무 행 그대로 복원한다.
    """
    found = await repo.row(
        conn, "select d.driver_id, d.name, d.status, d.approval_status, d.is_pool_dispatch_enabled, s.shift_id,"
        " s.vehicle_id as shift_vehicle_id, s.registration_id as shift_registration_id, s.duty_status, s.online_at,"
        " c.registration_id, c.vehicle_id, c.plate_number, c.model, c.color, c.taxi_type, c.capacity"
        " from drivers d left join shifts s on s.driver_id = d.driver_id and s.offline_at is null"
        " left join lateral (select r.registration_id, v.vehicle_id, v.plate_number, v.model, v.color, v.taxi_type, v.capacity"
        "   from registrations r join applications a using (application_id) join vehicles v on v.vehicle_id = r.vehicle_id,"
        "        (select clock_timestamp() as at) t"
        "   where a.driver_id = d.driver_id and v.driver_id = d.driver_id and v.status = 'ACTIVE'"
        "     and v.plate_number = r.plate and v.taxi_type = r.taxi_type"
        "     and r.valid_from <= t.at and (r.valid_to is null or t.at < r.valid_to)"
        '   order by r.valid_from desc, r.registration_id collate "C" desc limit 1) c on true'
        " where d.driver_id = %s", driver_id)
    if not found:
        raise ShiftRefused("DRIVER_NOT_FOUND")
    # 열린 근무가 다른 차나 옛 등록을 쓰고 있으면 지금 차를 근무의 차처럼 보이지 않게 비운다
    is_other = found["shift_id"] and (found["vehicle_id"], found["registration_id"]) != (found["shift_vehicle_id"], found["shift_registration_id"])
    vehicle = None if is_other or not found["vehicle_id"] else {k: found[k] for k in ("vehicle_id", "plate_number", "model", "color", "taxi_type", "capacity")}
    shift = found["shift_id"] and _view({**found, "vehicle_id": found["shift_vehicle_id"]})
    return {"driver_id": found["driver_id"], "name": found["name"], "account_status": found["status"],
            "approval_status": found["approval_status"], "is_pool_dispatch_enabled": found["is_pool_dispatch_enabled"],
            "vehicle": vehicle, "shift": shift}


async def start(conn: AsyncConnection, driver_id: str, initial: Mapping | None = None) -> dict:
    """적격한 기사의 근무를 연다. 같은 차·등록으로 이미 열려 있으면 그 근무를 준다.

    initial(첫 위치)은 검증만 한다. 위치 하나로 대기 순번이나 presence를 만들지 않는다.
    """
    if initial is not None and not _is_location(initial):
        raise ShiftRefused("INVALID_LOCATION")
    async with conn.transaction():
        await repo.lock(conn)
        driver = await repo.row(conn, "select status, approval_status from drivers where driver_id = %s for update", driver_id)
        if not driver or driver["status"] != "ACTIVE":
            raise ShiftRefused("DRIVER_NOT_ACTIVE")
        if driver["approval_status"] != "APPROVED":
            raise ShiftRefused("DRIVER_NOT_APPROVED")
        shift = await _open_shift(conn, driver_id)
        vehicles = await repo.rows(conn, "select vehicle_id, plate_number, taxi_type, status from vehicles where driver_id = %s"
                                         " order by vehicle_id for update", driver_id)
        registrations = await repo.rows(
            conn, "select r.registration_id, r.vehicle_id, r.plate, r.taxi_type, r.valid_from, r.valid_to from registrations r"
            " join applications a using (application_id) where a.driver_id = %s order by r.registration_id for update of r", driver_id)
        now = await repo.clock(conn)
        current = _current_vehicle(vehicles, registrations, now)
        if not current:
            raise ShiftRefused("VEHICLE_NOT_REGISTERED")
        if shift:
            if (shift["vehicle_id"], shift["registration_id"]) != current:
                raise ShiftRefused("SHIFT_VEHICLE_MISMATCH")
            return _view(shift)
        try:
            async with conn.transaction():
                shift = await repo.row(
                    conn, "insert into shifts (driver_id, vehicle_id, registration_id, online_at, last_seen_at)"
                    " values (%s, %s, %s, %s, %s) returning shift_id, vehicle_id, duty_status, online_at",
                    driver_id, *current, now, now)
        except errors.UniqueViolation as e:
            if e.diag.constraint_name not in ON_DUTY_CONFLICTS:
                raise
            raise ShiftRefused("VEHICLE_IN_USE") from None
        return _view(shift)


def _current_vehicle(vehicles: list[dict], registrations: list[dict], now: datetime) -> tuple[str, str] | None:
    """지금 유효한 등록과 소유·번호판·차종이 맞는 사용 중인 차. (차량, 등록)"""
    cars = {v["vehicle_id"]: v for v in vehicles if v["status"] == "ACTIVE"}
    found = [r for r in registrations
             if r["valid_from"] <= now and (r["valid_to"] is None or now < r["valid_to"])
             and (car := cars.get(r["vehicle_id"])) and (car["plate_number"], car["taxi_type"]) == (r["plate"], r["taxi_type"])]
    if not found:
        return None
    newest = max(found, key=lambda r: (r["valid_from"], r["registration_id"]))
    return newest["vehicle_id"], newest["registration_id"]


async def _open_shift(conn: AsyncConnection, driver_id: str) -> dict | None:
    return await repo.row(conn, "select shift_id, vehicle_id, registration_id, duty_status, online_at from shifts"
                                " where driver_id = %s and offline_at is null for update", driver_id)


async def end(conn: AsyncConnection, driver_id: str, expected_shift_id: str) -> dict:
    """조회할 때 확인한 근무를 닫는다. 그 사이 근무가 바뀌었으면 새 근무를 대신 닫지 않는다."""
    if not isinstance(expected_shift_id, str) or not expected_shift_id:
        raise ShiftRefused("SHIFT_NOT_ACTIVE")
    async with conn.transaction():
        await repo.lock(conn)
        busy = ("select t.trip_id from trips t join shifts x using (shift_id) where (x.driver_id = %s or x.vehicle_id ="
                " (select vehicle_id from shifts where shift_id = %s and driver_id = %s)) and t.status in ('ASSIGNED', 'IN_PROGRESS')")
        ids = (driver_id, expected_shift_id, driver_id)
        await conn.execute(f"{busy} order by t.trip_id for update of t", ids)
        await conn.execute("select 1 from drivers where driver_id = %s for update", (driver_id,))
        shift = await _open_shift(conn, driver_id)
        if not shift or shift["shift_id"] != expected_shift_id:
            raise ShiftRefused("SHIFT_NOT_ACTIVE")
        # 잠금을 기다리는 동안 배정됐을 수 있어 다시 읽는다
        if shift["duty_status"] != "ONLINE" or await repo.row(conn, busy, *ids):
            raise ShiftRefused("ACTIVE_TRIP_EXISTS")
        # 응답을 기다리는 요청은 배차(#106)가 닫는다. 여기서 거절로 만들거나 다음 기사를 부르지 않는다
        if await repo.row(conn, "select 1 from driver_requests where (driver_id = %s or vehicle_id = %s) and decision is null"
                                " and closed_at is null limit 1", driver_id, shift["vehicle_id"]):
            raise ShiftRefused("REQUEST_PENDING")
        now = await repo.clock(conn)
        if await repo.change(conn, "update shifts set duty_status = 'OFFLINE', offline_at = %s where shift_id = %s and offline_at is null",
                             now, expected_shift_id) != 1:
            raise repo.DispatchLost(expected_shift_id)
        await offers.close(conn, driver_id, shift["vehicle_id"], "SHIFT_CLOSED", now)
        await presence.clear_presence(conn, expected_shift_id, now)
        return {**_view(shift), "duty_status": "OFFLINE", "offline_at": utc_z(now)}
