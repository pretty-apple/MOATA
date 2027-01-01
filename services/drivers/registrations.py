from datetime import datetime

from psycopg import AsyncConnection

from core.http import ApiError


def plate_duplicated() -> ApiError:
    return ApiError(409, "PLATE_NUMBER_DUPLICATED", "이미 등록된 차량번호입니다.")


async def check_shared(conn: AsyncConnection, driver_id: str, vehicle: dict) -> bool:
    """다른 기사가 지금 쓰는 번호판이면 법인택시끼리만 함께 쓴다. 함께 쓰는 차면 True."""
    others = await (await conn.execute(
        "select r.ownership, r.taxi_type from registrations r join applications a using (application_id)"
        " where r.plate = %s and r.valid_to is null and a.driver_id <> %s", (vehicle["plate_number"], driver_id))).fetchall()
    if others and {vehicle["ownership"], *(o[0] for o in others)} != {"CORPORATE"}:
        raise plate_duplicated()
    if any(o[1] != vehicle["taxi_type"] for o in others):
        raise ApiError(409, "SHARED_VEHICLE_MISMATCH", "같은 차량을 등록한 다른 기사와 차종이 다릅니다. 차종을 확인해 주세요.")
    return bool(others)


async def close_registrations(conn: AsyncConnection, driver_id: str, at: datetime) -> None:
    # 차를 먼저 잠근다. 같은 차의 다른 기사를 승인하는 일과 겹쳐도 남은 등록을 바르게 센다
    cars = [row[0] for row in await (await conn.execute(
        "select vehicle_id from vehicles where vehicle_id in (select r.vehicle_id from registrations r join applications a using (application_id)"
        " where a.driver_id = %s and r.valid_to is null) order by vehicle_id for update", (driver_id,))).fetchall()]
    await conn.execute("update registrations r set valid_to = %s from applications a where a.application_id = r.application_id and a.driver_id = %s"
                       " and r.valid_to is null", (at, driver_id))
    await conn.execute("update vehicles v set status = 'INACTIVE' where vehicle_id = any(%s)"
                       " and not exists (select 1 from registrations r where r.vehicle_id = v.vehicle_id and r.valid_to is null)", (cars,))
