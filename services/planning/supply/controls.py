"""통제를 읽어 버전을 매기고, 막힌 곳으로 가라는 추천을 가려낸다. 기사 공급·길찾기·예측을 기다리지 않는다.

통제의 사실은 zone_controls와 zones.status, 지점의 BLOCKED다. planning_controls는 그 묶음에 버전을 매긴 사본이다.
정차 칸이나 도로 구간의 모양은 통제가 아니라 지도다. 버전에 섞으면 같은 통제에서 버전만 오른다.
"""
from collections.abc import Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from psycopg import AsyncConnection
from psycopg.errors import DeadlockDetected, LockNotAvailable
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from core.http import utc_z
from dispatch import repository as repo
from planning.contract import SLOT_SECONDS, PlanningError, parse, shift
from planning.spatial.curb import is_blocked, split_candidate_id

LOCK_WAIT = "1s"  # 배차가 쥔 행을 오래 기다리면 그동안 이 장소의 통제와 종료도 멈춘다
CONTROLS = """
    select k.zone_id, k.starts_at, k.ends_at from zone_controls k join zones z using (zone_id)
     where z.event_venue_id = %(venue)s and k.status <> all(%(ended)s) and (k.ends_at is null or k.ends_at > %(now)s)
    union all select zone_id, null, null from zones where event_venue_id = %(venue)s and status <> 'OPEN'
    union all select zone_id, null, null from planning_places where event_venue_id = %(venue)s and permission = 'BLOCKED'"""
CURBS = """
    select c.place_id, (c.bays * c.bay_meters / 2)::float as half, c.blocked_meters as blocked_m
      from planning_curbs c join planning_places p using (place_id) where p.event_venue_id = %s"""


async def lock_venue(conn: AsyncConnection, venue_id: str) -> None:
    await conn.execute("select pg_advisory_xact_lock(hashtext('planning'), hashtext(%s))", (venue_id,))


@asynccontextmanager
async def locked(conn: AsyncConnection, venue_id: str):
    """이 장소의 계획·통제·추천·약속을 바꾸는 트랜잭션. 배차와 엉키지 않게 잠금 순서는 장소 → 호출 → 기사·근무 → 구역이다.

    오래 기다리지 않고 BUSY로 물러난다. 저장한 것이 없으므로 다시 하면 된다. 이미 열린 트랜잭션 안에서는 커밋되지 않으므로 받지 않는다.
    """
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("열린 트랜잭션 밖에서 불러야 한다")
    try:
        async with conn.transaction():
            await conn.execute(f"set local lock_timeout = '{LOCK_WAIT}'")
            await lock_venue(conn, venue_id)
            yield
    except (LockNotAvailable, DeadlockDetected):
        raise PlanningError("BUSY") from None


async def lock_zones(conn: AsyncConnection, zone_ids: Sequence[str]) -> None:
    """통제를 넣는 쪽도 구역 행을 잡으므로, 잠근 뒤에 읽은 통제는 이 트랜잭션이 끝날 때까지 늘지 않는다."""
    await conn.execute("select 1 from zones where zone_id = any(%s) order by zone_id for update", (sorted(set(zone_ids)),))


def _whole_second(at: datetime | None, *, up: bool) -> str | None:
    """초 아래를 잘라 내면 아직 막힌 곳이 열린다. 시작은 내리고 끝은 올린다."""
    if at is None:
        return None
    at = at.astimezone(timezone.utc)
    return utc_z(at + timedelta(seconds=1) if up and at.microsecond else at)


async def read_blocks(conn: AsyncConnection, venue_id: str, now) -> list[list]:
    """[[구역, 시작, 끝]]. 구역마다 겹치는 시간을 합쳐, 같은 통제를 두 번 적어도 내용이 같다."""
    found: dict[str, list] = {}
    cur = await conn.execute(CONTROLS, {"venue": venue_id, "ended": list(repo.CONTROL_ENDED), "now": now})
    for zone_id, a, b in await cur.fetchall():
        found.setdefault(zone_id, []).append((_whole_second(a, up=False), _whole_second(b, up=True)))
    return [[zone_id, a, b] for zone_id in sorted(found) for a, b in _merge(found[zone_id])]


def _merge(ranges: list[tuple]) -> list[tuple]:
    """None은 처음부터 또는 끝없이다."""
    merged: list[list] = []
    for a, b in sorted(ranges, key=lambda r: r[0] or ""):
        if merged and (merged[-1][1] is None or a is None or a <= merged[-1][1]):
            merged[-1][1] = None if None in (b, merged[-1][1]) else max(b, merged[-1][1])
        else:
            merged.append([a, b])
    return [tuple(r) for r in merged]


async def read_curbs(conn: AsyncConnection, venue_id: str) -> dict[str, dict]:
    return {c["place_id"]: c for c in await repo.rows(conn, CURBS, venue_id)}


async def sync(conn: AsyncConnection, venue_id: str, now) -> dict:
    """지금의 통제를 저장하고 {control_version, blocks}를 준다. 내용이 바뀐 때만 버전을 올린다. 푼 것도 바뀐 것이다."""
    blocks = await read_blocks(conn, venue_id, now)
    saved = await repo.row(conn, "select control_version, blocks from planning_controls where event_venue_id = %s", venue_id)
    if saved and saved["blocks"] == blocks:
        return saved
    return await repo.row(
        conn, "insert into planning_controls (event_venue_id, control_version, blocks, changed_at) values (%s, 1, %s, %s)"
        " on conflict (event_venue_id) do update set control_version = planning_controls.control_version + 1,"
        " blocks = excluded.blocks, changed_at = excluded.changed_at returning control_version, blocks", venue_id, Jsonb(blocks), now)


def windows(blocks: Sequence, zone_id: str) -> list[list]:
    return [[a, b] for i, a, b in blocks if i == zone_id]


def is_stopped(zone_id: str, slot: str, blocks: Sequence, at: str) -> bool:
    """지금부터 그 구간이 끝날 때까지 통제에 걸리는지. 계획·수락·종료가 모두 이 기준을 쓴다."""
    begin, end = parse(at), max(parse(shift(slot, SLOT_SECONDS)), parse(at))
    return any((a is None or parse(a) < end) and (b is None or parse(b) > begin) for a, b in windows(blocks, zone_id))


def is_off_curb(candidate_id: str | None, curbs: Mapping[str, Mapping]) -> bool:
    """도로 구간에서 고른 자리가 지금은 정차 금지이거나 구간이 없어졌는지."""
    spot = split_candidate_id(candidate_id or "")
    curb = curbs.get(spot[0]) if spot else None
    return bool(spot) and (not curb or is_blocked(spot[1], curb["half"], curb["blocked_m"]))
