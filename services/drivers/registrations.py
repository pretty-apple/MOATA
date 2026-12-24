from datetime import datetime

from psycopg import AsyncConnection


async def close_registrations(conn: AsyncConnection, driver_id: str, at: datetime) -> None:
    await conn.execute(
        "with old as (update registrations r set valid_to = %s from applications a where a.application_id = r.application_id and a.driver_id = %s"
        " and r.valid_to is null returning r.vehicle_id) update vehicles set status = 'INACTIVE' where vehicle_id in (select vehicle_id from old)",
        (at, driver_id))
