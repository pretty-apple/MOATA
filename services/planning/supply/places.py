"""추천이나 약속을 걸 수 있는 지점인지. 발행·수락·재동의·종료가 모두 이 기준을 쓴다."""
from collections.abc import Mapping, Sequence
from datetime import datetime

from psycopg import AsyncConnection

from dispatch import repository as repo
from planning.spatial import site_map

# 배분에서 나온 추천은 지점을 모른다. 지점이 등록되지 않은 구역이면 배차 정책과 열린 정차 칸만 본다
OPEN_ZONES = """
    select z.zone_id from zones z join dispatch_pickup_policy d using (zone_id)
     where z.zone_id = any(%s) and z.status = 'OPEN' and exists (select 1 from bays b where b.zone_id = z.zone_id and b.status = 'OPEN')"""


def is_usable(place: Mapping, begin: datetime, end: datetime) -> bool:
    """[begin, end)를 모두 쓸 수 있는 승인된 지점인지."""
    return (place["permission"] == "APPROVED" and bool(place["is_current"]) and place["status"] == "OPEN" and bool(place["stop_seconds"])
            and place["open_bays"] > 0 and place["valid_from"] <= begin and (place["valid_to"] is None or end <= place["valid_to"]))


def is_ready(place: Mapping | None, key: str | None, begin: datetime, end: datetime) -> bool:
    """쓸 수 있고, key를 적어 둘 때와 구역·위치·방향·정책이 같은지."""
    return place is not None and is_usable(place, begin, end) and site_map.place_key(place) == key


async def find_lost(conn: AsyncConnection, found: Mapping, offers: Sequence[dict]) -> list[str]:
    """지금 지도(found)에서 더는 쓸 수 없는 곳으로 가라는 열린 추천. 새 계획에 그 지점이 없어도 찾는다."""
    zones = {z["zone_id"] for z in await repo.rows(conn, OPEN_ZONES, [o["zone_id"] for o in offers if not o["plan_id"]])}
    by_zone = {p["zone_id"]: p for p in found["sites"] + found["curbs"]}

    def is_kept(o: dict) -> bool:
        if o["plan_id"]:
            return is_ready(site_map.find(found, o["candidate_id"]), o["place_key"], o["slot_at"], o["slot_end"])
        place = by_zone.get(o["zone_id"])
        return o["zone_id"] in zones and (place is None or is_usable(place, o["slot_at"], o["slot_end"]))
    return [o["id"] for o in offers if not is_kept(o)]
