"""통제를 읽어 버전을 매기고, 이 장소의 기록을 바꾸는 트랜잭션의 잠금을 정한다. 기사 공급·길찾기·예측을 기다리지 않는다.

통제의 사실은 zone_controls와 zones.status, 지점의 BLOCKED다. planning_controls는 그 묶음에 버전을 매긴 사본이다.
정차 칸이나 도로 구간의 모양은 통제가 아니라 지도다. 버전에 섞으면 같은 통제에서 버전만 오른다.
"""
import asyncio
from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from psycopg import AsyncConnection
from psycopg.errors import DeadlockDetected, LockNotAvailable
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from core.http import utc_z
from dispatch import repository as repo
from planning.contract import PlanningError

LOCK_WAIT = "1s"  # 배차가 쥔 행을 오래 기다리지 않는다
HOLD_SECONDS = 5  # 잠금을 쥔 트랜잭션 전체의 한도
# 끝없는 시각은 파이썬의 날짜로 읽을 수 없다. 아주 먼 시각은 모두 끝없음으로 본다
CONTROLS = """
    select k.zone_id, case when k.starts_at > '2000-01-01' then k.starts_at end, case when k.ends_at < '2200-01-01' then k.ends_at end
      from zone_controls k join zones z using (zone_id)
     where z.event_venue_id = %(venue)s and k.status <> all(%(ended)s) and k.starts_at < '2200-01-01' and (k.ends_at is null or k.ends_at > %(now)s)
    union all select zone_id, null, null from zones where event_venue_id = %(venue)s and status <> 'OPEN'
    union all select zone_id, null, null from planning_places where event_venue_id = %(venue)s and permission = 'BLOCKED'"""
# 통제를 넣는 쪽도 구역 행을 잡는다. 나머지는 구역을 잡지 않고 바꾸는 쪽까지 막기 위해서다. 순서는 배차의 load_place와 같다
ZONE_ROWS = (
    "select 1 from zones where zone_id = any(%s) order by zone_id for update",
    "select 1 from dispatch_pickup_policy where zone_id = any(%s) order by zone_id for share",
    "select 1 from bays where zone_id = any(%s) order by bay_id for share",
    "select 1 from zone_controls where zone_id = any(%s) order by zone_id, starts_at for share")


@asynccontextmanager
async def locked(conn: AsyncConnection):
    """이 장소의 계획·통제·추천·약속을 바꾸는 트랜잭션. 잠금 순서는 계획 → 지도 → 호출 → 기사·근무 → 구역 → 장소다. 호출부터 구역까지는 배차와 같다.

    장소 잠금을 마지막에 잡아야, 배차가 쥔 행을 기다리는 동안 통제 반영이 멈추지 않는다.
    오래 기다리지 않고 BUSY로 물러난다. 저장한 것이 없으므로 다시 하면 된다. 이미 열린 트랜잭션 안에서는 커밋되지 않으므로 받지 않는다.
    """
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("열린 트랜잭션 밖에서 불러야 한다")
    try:
        async with asyncio.timeout(HOLD_SECONDS), conn.transaction():
            # 잠근 뒤에 다시 읽어도 처음 시점의 값만 보이는 격리 수준에서는 새 통제를 놓친다
            await conn.execute("set transaction isolation level read committed")
            await conn.execute(f"set local lock_timeout = '{LOCK_WAIT}'")
            yield
    except (LockNotAvailable, DeadlockDetected, TimeoutError):
        raise PlanningError("BUSY") from None


async def lock_plans(conn: AsyncConnection, venue_id: str) -> None:
    """한 장소의 계획은 한 번에 하나만 저장한다. 통제와 응답은 이 잠금을 기다리지 않는다."""
    await conn.execute("select pg_advisory_xact_lock(hashtext('planning-run'), hashtext(%s))", (venue_id,))


async def lock_map(conn: AsyncConnection) -> None:
    """끝날 때까지 어느 행사장의 지도도 바뀌지 않게 한다. 함께 쥘 수 있어 수락끼리는 기다리지 않는다. 지도를 고치는 문장은 DB의 트리거가 이 잠금을 잡는다."""
    await conn.execute("select pg_advisory_xact_lock_shared(hashtext('planning-map'), 0)")


async def lock_venue(conn: AsyncConnection, venue_id: str) -> None:
    """추천·약속·통제 버전을 바꾸기 직전에 잡는다. 잡은 뒤에는 다른 행 잠금을 기다리지 않는다."""
    await conn.execute("select pg_advisory_xact_lock(hashtext('planning'), hashtext(%s))", (venue_id,))


async def lock_zones(conn: AsyncConnection, zone_ids: Sequence[str]) -> None:
    for query in ZONE_ROWS:
        await conn.execute(query, (sorted(set(zone_ids)),))


async def read_blocks(conn: AsyncConnection, venue_id: str, now: datetime) -> list[list]:
    """[[구역, 시작, 끝]]. 구역마다 겹치는 시간을 합쳐, 같은 통제를 두 번 적어도 내용이 같다. 초 아래도 그대로 둔다."""
    found: dict[str, list] = {}
    cur = await conn.execute(CONTROLS, {"venue": venue_id, "ended": list(repo.CONTROL_ENDED), "now": now})
    for zone_id, a, b in await cur.fetchall():
        found.setdefault(zone_id, []).append((a, b))
    return [[zone_id, *(t and t.astimezone(timezone.utc).isoformat() for t in r)] for zone_id in sorted(found) for r in _merge(found[zone_id])]


def _merge(ranges: list[tuple]) -> list[list]:
    """None은 처음부터 또는 끝없이다."""
    merged: list[list] = []
    for a, b in sorted(ranges, key=lambda r: (r[0] is not None, r[0])):
        if merged and (merged[-1][1] is None or a is None or a <= merged[-1][1]):
            merged[-1][1] = None if None in (b, merged[-1][1]) else max(b, merged[-1][1])
        else:
            merged.append([a, b])
    return merged


async def sync(conn: AsyncConnection, venue_id: str, now: datetime) -> dict:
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


def whole_windows(blocks: Sequence, zone_id: str) -> list[list]:
    """초 단위로 적는 문서에 실을 통제. 초 아래를 잘라 내면 아직 막힌 곳이 열리므로 시작은 내리고 끝은 올린다."""
    def whole(at: str | None, *, up: bool) -> str | None:
        at = at and datetime.fromisoformat(at)
        return at and utc_z(at + timedelta(seconds=1) if up and at.microsecond else at)
    return [[whole(a, up=False), whole(b, up=True)] for a, b in windows(blocks, zone_id)]


def is_stopped(ranges: Sequence, end: datetime, now: datetime) -> bool:
    """지금부터 승차 구간이 끝날 때까지 통제에 걸리는지. 구간이 지났으면 지금만 본다. 계획·수락·종료가 모두 이 기준을 쓴다."""
    times = [[t and datetime.fromisoformat(t) for t in r] for r in ranges]
    return any((b is None or b > now) and (a is None or a < end or a <= now) for a, b in times)
