"""추천이나 약속을 걸 수 있는 지점인지. 발행·수락·재동의·종료가 모두 이 기준을 쓴다."""
from collections.abc import Mapping, Sequence
from datetime import datetime

from psycopg import AsyncConnection

from dispatch import repository as repo
from planning.spatial import site_map
from planning.supply import controls

# 배분에서 나온 추천은 지점을 모른다. 구역의 배차 정책과 정차 칸을 보고, 그 구역에 등록된 지점이 있으면 승인도 본다
READY_ZONES = """
    select z.zone_id from zones z join dispatch_pickup_policy d using (zone_id) left join planning_places p using (zone_id)
     where z.zone_id = any(%s) and z.status = 'OPEN' and (p.place_id is null or p.permission = 'APPROVED' and p.policy_revision = d.revision)
       and exists (select 1 from bays b where b.zone_id = z.zone_id and b.status = 'OPEN')"""


def is_ready(place: Mapping | None, key: str | None, begin: datetime, end: datetime) -> bool:
    """place가 [begin, end)를 모두 쓸 수 있는 승인된 지점이고, key를 적어 둘 때와 구역·위치·방향·정책이 같은지."""
    return (place is not None and place["permission"] == "APPROVED" and bool(place["is_current"]) and place["status"] == "OPEN"
            and bool(place["stop_seconds"]) and place["open_bays"] > 0 and place["valid_from"] <= begin
            and (place["valid_to"] is None or end <= place["valid_to"]) and site_map.place_key(place) == key)


async def find_lost(conn: AsyncConnection, venue_id: str, offers: Sequence[dict], blocks: Sequence, now: datetime) -> list[tuple[dict, str]]:
    """열린 추천 가운데 막혔거나 더는 쓸 수 없는 곳으로 가라는 것과 그 이유. 새 계획에 그 지점이 없어도 찾는다."""
    found = await site_map.read_places(conn, venue_id)
    zones = {z["zone_id"] for z in await repo.rows(conn, READY_ZONES, [o["zone_id"] for o in offers])}
    lost = []
    for o in offers:
        place = site_map.find(found, o["candidate_id"]) if o["plan_id"] else None
        if controls.is_stopped(controls.windows(blocks, o["zone_id"]), o["slot_end"], now):
            lost.append((o, "STOP_CONTROL"))
        elif not (is_ready(place, o["place_key"], o["slot_at"], o["slot_end"]) if o["plan_id"] else o["zone_id"] in zones):
            lost.append((o, "PLACE_CHANGED"))
    return lost
