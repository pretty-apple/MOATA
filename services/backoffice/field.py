from backoffice.schemas import PaymentTaskQuery
from core.db import db
from core.http import utc_z
from core.pages import read_page

ZONES = """select z.zone_id, z.name, st_y(z.location::geometry), st_x(z.location::geometry), z.status, m.waiting, m.inbound, m.occupied_bays, m.bucket_at,
    (select count(*) from bays b where b.zone_id = z.zone_id and b.status = 'OPEN'),
    (select jsonb_object_agg(f.horizon_min, jsonb_build_object('wait_seconds', round(f.wait_min * 60)::int,
       'remaining_capacity', round(f.capacity_left_est)::int, 'waiting_passenger_count', round(f.waiting_est)::int))
     from (select distinct on (horizon_min) * from forecasts where zone_id = z.zone_id and horizon_min in (5, 10)
           and as_of > now() - interval '5 minutes' order by horizon_min, as_of desc) f), v.event_venue_id, v.name
    from zones z join event_venues v using (event_venue_id) left join lateral (select * from zone_metrics where zone_id = z.zone_id order by bucket_at desc limit 1) m on true
    where %s::text is null or event_venue_id = %s order by v.name, event_venue_id, z.name, z.zone_id"""
TASK = "task_id, payment_id, kind, amount, status, requested_by_type, operator_id, queued_at, completed_at, fail_reason"


def _zone(row: tuple) -> dict:
    forecast = row[10] or {}
    return {"event_venue_id": row[11], "event_venue_name": row[12], "pickup_zone_id": row[0], "name": row[1], "lat": row[2], "lng": row[3], "is_closed": row[4] == "CLOSED",
            "waiting_passenger_count": row[5], "entering_vehicle_count": row[6],
            "free_bay_count": None if row[7] is None else max(row[9] - row[7], 0), "congestion_level": None, "wait_seconds": None,
            "forecast_5m": forecast.get("5"), "forecast_10m": forecast.get("10")}


async def read_zones(event_venue_id: str | None) -> dict:
    async with db.connection() as conn:
        rows = await (await conn.execute(ZONES, (event_venue_id, event_venue_id))).fetchall()
    measured = min((row[8] for row in rows if row[8]), default=None)
    return {"measured_at": measured and utc_z(measured), "zones": [_zone(row) for row in rows]}


def _task(row: tuple) -> dict:
    return {"task_id": row[0], "payment_id": row[1], "kind": row[2], "amount_krw": row[3], "status": row[4], "requested_by_type": row[5],
            "operator_id": row[6], "queued_at": utc_z(row[7]), "completed_at": row[8] and utc_z(row[8]), "fail_reason": row[9]}


async def read_payment_tasks(query: PaymentTaskQuery) -> dict:
    where, values = "from payment_tasks where true", []
    for condition, value in (("kind = %s", query.kind), ("status = %s", query.status), ("%s in (task_id, payment_id)", query.keyword)):
        if value:
            where, values = f"{where} and {condition}", [*values, value]
    async with db.connection() as conn:
        return await read_page(conn, query.page, query.size, TASK, where, values, "queued_at desc, task_id", _task)
