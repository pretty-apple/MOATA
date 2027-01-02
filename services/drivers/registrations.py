from datetime import datetime

from psycopg import AsyncConnection

from core.http import ApiError


def plate_duplicated() -> ApiError:
    return ApiError(409, "PLATE_NUMBER_DUPLICATED", "이미 등록된 차량번호입니다.")


async def check_shared(conn: AsyncConnection, driver_id: str, vehicle: dict) -> None:
    """다른 기사가 지금 쓰는 번호판이면 법인택시끼리만 함께 쓴다."""
    others = await (await conn.execute(
        "select r.ownership, r.taxi_type, r.capacity from registrations r join applications a using (application_id)"
        " where r.plate = %s and r.valid_to is null and a.driver_id <> %s", (vehicle["plate_number"], driver_id))).fetchall()
    if others and {vehicle["ownership"], *(o[0] for o in others)} != {"CORPORATE"}:
        raise plate_duplicated()
    if any(o[1:] != (vehicle["taxi_type"], vehicle["capacity"]) for o in others):
        raise ApiError(409, "SHARED_VEHICLE_MISMATCH", "같은 차량을 등록한 다른 기사와 차종이나 정원이 다릅니다. 확인해 주세요.")


async def close_registrations(conn: AsyncConnection, driver_id: str, at: datetime) -> None:
    await conn.execute(
        "with old as (update registrations r set valid_to = %s from applications a where a.application_id = r.application_id and a.driver_id = %s"
        " and r.valid_to is null returning r.vehicle_id) update vehicles set status = 'INACTIVE' where vehicle_id in (select vehicle_id from old)",
        (at, driver_id))
