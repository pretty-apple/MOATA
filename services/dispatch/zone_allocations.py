"""승차장별 배분을 계산해 저장하고 읽는다 (#499). 차량을 고르거나 알리지 않는다."""
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from core.http import ApiError, utc_z
from dispatch import repository as repo
from dispatch import zone_supply
from dispatch.zone_allocation import BUCKET, AllocationUnavailable, allocate
from prediction.egress import ASSUMED
from prediction.replays import load_egress_forecast

log = logging.getLogger("uvicorn.error")
# 가정: 승차장 한 곳의 택시 상한. 이벤트 101의 제안이며 팀 확정이 아니다
MAX_COUNT = 10
REFRESH = timedelta(seconds=60)  # 바뀐 것이 없어도 다시 계산하는 간격
SAVED = "select 1 from zone_allocations where replay_id = %s and forecast_computed_at = %s and bucket_at = %s limit 1"
REPLAY = "select replay_id, started_at, extra_taxi_count from event_replays where event_venue_id = %s and ended_at is null"
RUNNING = "select event_venue_id, replay_id, started_at from event_replays where ended_at is null order by event_venue_id"
SAVE = """
    insert into zone_allocations (event_venue_id, replay_id, zone_id, forecast_computed_at, bucket_at, computed_at, arrive_by,
        expected_taxi_people, people_per_taxi, capacity, existing_taxi_count, assigned_taxi_count, total_taxi_count, unassigned_taxi_count)
    values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""
# 진행 중인 재생에서 가장 늦게 읽은 공급의 계산 한 묶음. 그 구간이 지났으면 아무것도 주지 않는다
# 지금 시각은 한 번만 읽는다. 행마다 읽으면 구간 끝에서 일부만 남는다
LATEST = """
    with asked as materialized (select clock_timestamp() as at), last as (
        select a.replay_id, a.forecast_computed_at, a.bucket_at, a.computed_at from zone_allocations a
          join event_replays r on r.replay_id = a.replay_id and r.ended_at is null
         where a.event_venue_id = %s order by a.computed_at desc, a.forecast_computed_at desc limit 1)
    select a.*, z.name from last join zone_allocations a using (replay_id, forecast_computed_at, bucket_at, computed_at)
      join zones z on z.zone_id = a.zone_id cross join asked
     where asked.at < a.bucket_at + %s order by a.zone_id"""


async def refresh(connect, event_venue_id: str) -> bool:
    """행사장 하나를 한 번 계산해 저장한다. 다음 회차에 다시 해야 하면 False.

    읽는 사이 재생이나 구간이 바뀌었거나, 같은 초의 예측으로 저장한 묶음이 이미 있을 때다. 묶음에는 행을 더하지 않는다.
    """
    async with connect() as conn:
        replay = await repo.row(conn, REPLAY, event_venue_id)
        now = await repo.clock(conn)
    if not replay:
        return True
    bucket = zone_supply.next_bucket(utc_z(now))
    async with connect() as conn:  # load는 자체 트랜잭션에서 격리 수준을 정해 저장 트랜잭션 밖에서 읽는다
        zones, vehicles, read_at = await zone_supply.load(conn, event_venue_id, bucket, MAX_COUNT, replay["extra_taxi_count"])

    async with connect() as conn, conn.transaction():
        await conn.execute("select pg_advisory_xact_lock(hashtext('zone_allocations'), hashtext(%s))", (event_venue_id,))
        try:
            forecast = await load_egress_forecast(conn, event_venue_id)  # 재생 행을 잡아 저장이 끝날 때까지 바뀌지 않는다
            if await repo.row(conn, REPLAY, event_venue_id) != replay or zone_supply.next_bucket(forecast["computed_at"]) != bucket:
                return False
            if await repo.row(conn, SAVED, replay["replay_id"], forecast["computed_at"], bucket):
                return False
            plan = allocate(forecast, bucket, zones, vehicles, ASSUMED.people_per_ride)
        except (AllocationUnavailable, ApiError) as e:
            if isinstance(e, ApiError) and e.error != "PICKUP_ZONES_NOT_READY":
                raise
            log.warning("승차장 배분 보류: %s %s", event_venue_id, e)
            return True
        for z in plan["zones"]:
            await conn.execute(SAVE, (
                event_venue_id, replay["replay_id"], z["zone_id"], plan["computed_at"], bucket, read_at, bucket, z["taxi_people"],
                plan["people_per_taxi"], 0 if z["is_closed"] else z["max_count"], z["existing_count"],
                z["existing_count"] + z["new_count"], plan["total_count"], plan["unallocated_count"]))
    return True


def rounds(connect) -> Callable[[], Awaitable[None]]:
    """부를 때마다 재생 중인 행사장을 돈다. 재생이나 구간이 바뀌었거나 마지막 계산 뒤 REFRESH가 지난 곳만 계산한다."""
    done: dict[str, tuple[tuple, datetime]] = {}  # {행사장: ((재생, 시작 시각, 구간), 계산한 시각)}. 잃으면 한 번 더 계산할 뿐이다

    async def run() -> None:
        async with connect() as conn:
            running = await repo.rows(conn, RUNNING)
            now = await repo.clock(conn)
        bucket = zone_supply.next_bucket(utc_z(now))
        for r in running:
            venue, key = r["event_venue_id"], (r["replay_id"], r["started_at"], bucket)
            if (last := done.get(venue)) and last[0] == key and now - last[1] < REFRESH:
                continue
            try:
                if await refresh(connect, venue):
                    done[venue] = (key, now)
            except Exception as e:  # 한 행사장의 실패가 다른 행사장을 막지 않는다
                log.warning("승차장 배분 실패: %s %s", venue, type(e).__name__)
    return run


async def latest(conn: AsyncConnection, event_venue_id: str) -> dict | None:
    """운영자에게 보여 줄 배분. 쿼리 한 번이라 여러 계산이 섞이지 않는다."""
    found = await repo.rows(conn, LATEST, event_venue_id, BUCKET)
    if not found:
        return None
    first = found[0]
    return {**{k: utc_z(first[k]) for k in ("computed_at", "forecast_computed_at", "bucket_at", "arrive_by")}, "is_replay": True,
            "people_per_taxi": float(first["people_per_taxi"]), "total_taxi_count": first["total_taxi_count"],
            "unassigned_taxi_count": first["unassigned_taxi_count"],
            "zones": [{"pickup_zone_id": r["zone_id"], **{k: r[k] for k in (
                "name", "capacity", "expected_taxi_people", "existing_taxi_count", "assigned_taxi_count")}} for r in found]}
