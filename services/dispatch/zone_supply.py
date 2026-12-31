"""승차장별 배분에 넣을 승차장과 차량을 읽고 예측의 구간을 고른다 (#499). 읽기만 하고 잠그지 않는다."""
from datetime import datetime

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import repository as repo
from dispatch import rules
from dispatch.zone_allocation import BUCKET, Vehicle, Zone

# 승객 한 명을 혼자 태우는 중형 택시를 누구에게도 요청하기 전이다
NEED = {"is_pool": False, "proposal_id": None, "seat_count": 1}
ZONES = """
    select z.zone_id, z.status <> 'OPEN' or exists (select 1 from zone_controls k where k.zone_id = z.zone_id and k.status <> all(%s)
               and k.starts_at < %s and (k.ends_at is null or k.ends_at > %s)) as is_closed
      from zones z where z.event_venue_id = %s order by z.zone_id"""


def next_bucket(computed_at: str) -> str:
    """computed_at이 든 10분 구간의 다음 구간 시작. 택시가 도착해야 하는 시각이기도 하다."""
    at = datetime.fromisoformat(computed_at)
    return utc_z(at.replace(minute=at.minute - at.minute % 10, second=0, microsecond=0) + BUCKET)


async def load(conn: AsyncConnection, event_venue_id: str, bucket_from: str, max_count: int, extra: int) -> tuple[list[Zone], list[Vehicle], datetime]:
    """allocate에 넘길 (승차장, 차량)과 읽은 시점의 DB 시각. 승객을 태우러 가거나 태운 차, 요청에 답하는 중인 차는 넣지 않는다.

    extra는 모의 차량 수다. 근무로 저장하지 않고 알림 대상도 아니다.
    승차장과 차량은 한 시점의 것이다. 격리 수준을 여기서 정하므로 트랜잭션 밖에서 부른다.
    """
    start = datetime.fromisoformat(bucket_from)
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read read only")
        now = await repo.clock(conn)  # 첫 조회라 스냅샷 시점이다. 읽는 데 걸린 시간 때문에 그때 새것이던 위치를 오래됐다고 보지 않는다
        found = await repo.rows(conn, ZONES, list(repo.CONTROL_ENDED), start + BUCKET, start, event_venue_id)
        drivers = await repo.load_drivers(conn)
    zones = [Zone(z["zone_id"], max_count, z["is_closed"]) for z in found]
    here = {None, *(z.zone_id for z in zones)}
    # NEARBY는 어느 승차장에도 확인되지 않은 차라 새로 보낼 수 있다
    vehicles = [Vehicle(d["vehicle_id"], None if d["phase"] == "NEARBY" else d["zone_id"])
                for d in drivers if rules.check_driver(NEED, d, now) is None and d["zone_id"] in here]
    return zones, vehicles + [Vehicle(f"extra-{n}", None) for n in range(1, extra + 1)], now
