"""추천이나 약속을 걸 수 있는 지점인지. 발행·수락·재동의·종료가 모두 이 기준을 쓴다."""
from collections.abc import Sequence
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from dispatch import repository as repo
from planning.contract import SLOT_SECONDS

READY = """
    select p.place_id, p.zone_id, p.policy_revision, p.waiting_people, p.lane, l.max_cars, d.stop_seconds from planning_places p
      join planning_lanes l using (event_venue_id, lane) join zones z using (zone_id) join dispatch_pickup_policy d using (zone_id)
     where p.event_venue_id = %s and p.permission = 'APPROVED' and p.policy_revision = d.revision and z.status = 'OPEN'
       and p.valid_from <= %s and (p.valid_to is null or p.valid_to >= %s)
       and exists (select 1 from bays b where b.zone_id = p.zone_id and b.status = 'OPEN')"""


async def read_ready(conn: AsyncConnection, venue_id: str, slot_at: datetime) -> dict[str, dict]:
    """{place_id: 지점}. slot_at부터 한 구간을 쓸 수 있는 지점만 준다."""
    return {p["place_id"]: p for p in await repo.rows(conn, READY, venue_id, slot_at, slot_at + timedelta(seconds=SLOT_SECONDS))}


async def is_ready(conn: AsyncConnection, venue_id: str, candidate_id: str, slot_at: datetime, policy_revision: int) -> bool:
    place = (await read_ready(conn, venue_id, slot_at)).get(place_of(candidate_id))
    return place is not None and place["policy_revision"] == policy_revision


def place_of(candidate_id: str) -> str:
    return candidate_id.partition("@")[0]


async def read_unready(conn: AsyncConnection, venue_id: str, offers: Sequence[dict]) -> list[dict]:
    """열린 추천 가운데 지점의 자격이 없어졌거나 정책이 바뀐 것. 새 계획에 그 지점이 없어도 찾는다."""
    found, ready = [], {}
    for o in offers:
        if o["slot_at"] not in ready:
            ready[o["slot_at"]] = await read_ready(conn, venue_id, o["slot_at"])
        place = ready[o["slot_at"]].get(place_of(o["candidate_id"]))
        if not place or place["policy_revision"] != o["policy_revision"]:
            found.append(o)
    return found
