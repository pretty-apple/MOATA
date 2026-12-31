"""통제를 읽어 버전을 매기고, 막힌 곳으로 가라는 추천을 닫는다. 기사 공급·길찾기·예측을 기다리지 않는다.

통제의 사실은 zone_controls와 zones.status, 지점·도로 구간의 허가다. planning_controls는 그 묶음에 버전을 매긴 사본이다.
정차 칸 부족처럼 계산하다 알게 된 사정은 통제가 아니다. 버전에 섞으면 같은 버전의 내용이 달라진다.
"""
import json
from collections.abc import Mapping

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from core.http import utc_z
from dispatch import repository as repo
from planning.contract import SLOT_SECONDS, parse, shift
from planning.spatial.curb import is_blocked, split_candidate_id

CONTROLS = """
    select k.zone_id as id, k.starts_at, k.ends_at from zone_controls k join zones z using (zone_id)
     where z.event_venue_id = %(venue)s and k.status <> all(%(ended)s) and (k.ends_at is null or k.ends_at > %(now)s)
    union all select zone_id, null, null from zones where event_venue_id = %(venue)s and status <> 'OPEN'
    union all select candidate_id, null, null from planning_sites where event_venue_id = %(venue)s and permission = 'BLOCKED'
    union all select curb_id, null, null from planning_curbs where event_venue_id = %(venue)s and permission = 'BLOCKED'"""
CURBS = """
    select curb_id, bays, bay_meters, blocked_meters from planning_curbs where event_venue_id = %s order by curb_id"""


async def lock_venue(conn: AsyncConnection, venue_id: str) -> None:
    """이 장소의 계획·통제·추천을 바꾸는 트랜잭션은 모두 이 잠금부터 잡는다. 기사·근무 행은 그 뒤에 잠근다."""
    await conn.execute("select pg_advisory_xact_lock(hashtext('planning'), hashtext(%s))", (venue_id,))


async def read_blocks(conn: AsyncConnection, venue_id: str, now) -> dict:
    found = await conn.execute(CONTROLS, {"venue": venue_id, "ended": list(repo.CONTROL_ENDED), "now": now})
    zones = {(i, utc_z(a) if a else None, utc_z(b) if b else None) for i, a, b in await found.fetchall()}
    curbs = await repo.rows(conn, CURBS, venue_id)
    return {"zones": sorted(map(list, zones), key=lambda z: [x or "" for x in z]),
            "curbs": {c["curb_id"]: {"half": float(c["bays"] * c["bay_meters"] / 2), "blocked_m": c["blocked_meters"]} for c in curbs}}


async def sync(conn: AsyncConnection, venue_id: str, now) -> dict:
    """지금의 통제를 저장하고 {control_version, blocks}를 준다. 내용이 바뀐 때만 버전을 올린다. 푼 것도 바뀐 것이다."""
    blocks = await read_blocks(conn, venue_id, now)
    saved = await repo.row(conn, "select control_version, blocks from planning_controls where event_venue_id = %s", venue_id)
    if saved and _same(saved["blocks"], blocks):
        return saved
    return await repo.row(
        conn, "insert into planning_controls (event_venue_id, control_version, blocks, changed_at) values (%s, 1, %s, %s)"
        " on conflict (event_venue_id) do update set control_version = planning_controls.control_version + 1,"
        " blocks = excluded.blocks, changed_at = excluded.changed_at returning control_version, blocks", venue_id, Jsonb(blocks), now)


def _same(a: dict, b: dict) -> bool:
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def windows(blocks: Mapping, *ids: str | None) -> list[list]:
    """이 ID들 가운데 하나라도 막힌 시간 [시작, 끝]. None은 처음부터 또는 끝없이다."""
    return [[a, b] for i, a, b in blocks["zones"] if i in ids]


def is_stopped(offer: Mapping, blocks: Mapping, at: str) -> bool:
    """추천한 차가 지금부터 그 구간이 끝날 때까지 통제에 걸리는지. offer = {zone_id, area_id, candidate_id, slot}"""
    spot = split_candidate_id(offer["candidate_id"])
    curb = blocks["curbs"].get(spot[0]) if spot else None
    if curb and is_blocked(spot[1], curb["half"], curb["blocked_m"]):
        return True
    begin, end = parse(at), max(parse(shift(offer["slot"], SLOT_SECONDS)), parse(at))
    ids = offer["zone_id"], offer["area_id"], offer["candidate_id"], spot and spot[0]
    return any((a is None or parse(a) < end) and (b is None or parse(b) > begin) for a, b in windows(blocks, *ids))
