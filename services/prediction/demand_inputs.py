"""새 호출 예측에 넣을 실제 회차와, 이미 들어와 예측에서 뺄 실제 호출을 읽는다.

기준 시각(as_of)에 유효하던 호출만 준다. 그때의 상태를 되살릴 수 없거나 어느 행사장의
호출인지 정할 수 없으면 추정하지 않고 ValueError(사유 코드)를 낸다.
"""

import re
import time
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
SLOT, LEAD, SLOT_COUNT = timedelta(minutes=5), timedelta(minutes=10), 3
CELL = 250  # 격자 한 변(m)
NEAR = 1_000  # 추천이 희망 구역 없는 호출의 행사장을 찾는 거리(m)
ACTIVE = ("REQUESTED", "PROVISIONAL", "CONFIRMED")
LETTERS = "가나다라마바사아"  # 국가지점번호 100km 문자. 가는 동 700km, 북 1300km부터다
WAIT_SECONDS, POLL_SECONDS = 5, 0.1

# 기준 시각 전에 시작해 아직 끝나지 않은 트랜잭션은 그 시각의 호출을 나중에 저장할 수
# 있다. 아직 쓰지 않은 것도 곧 쓸 수 있어 함께 기다린다. 잠그지 않고 보기만 한다
SETTLED = """
    select clock_timestamp() < %(as_of)s,
      exists (select 1 from pg_stat_activity where datname = current_database()
        and usename = current_user and backend_type = 'client backend'
        and pid <> pg_backend_pid() and xact_start <= %(as_of)s
        and state is distinct from 'idle in transaction (aborted)')"""
# 지난 행사 재생(replay_id)은 실제 회차가 아니다. 기준 시각보다 먼저 읽어 now()로 거른다
SESSIONS = """
    select event_session_id as id, kind, starts_at, expected_end_at, attendance, inning,
      score_gap, capacity, kopis_hall_id,
      case when s.source = 'KOPIS' and s.attendance is null then (
        select p.attendance from event_sessions p
        where p.event_venue_id = s.event_venue_id and p.source = 'KOPIS'
          and p.kopis_hall_id = s.kopis_hall_id and p.status = 'SCHEDULED'
          and split_part(p.source_key, ':', 1) = split_part(s.source_key, ':', 1)
          and p.attendance > 0 and p.updated_at <= now()
          and coalesce(p.expected_end_at, p.starts_at + interval '3 hours') <= now()
          and (p.starts_at at time zone 'Asia/Seoul')::date between
              (s.starts_at at time zone 'Asia/Seoul')::date - 7
              and (least(s.starts_at, now()) at time zone 'Asia/Seoul')::date - 1
        order by p.starts_at desc limit 1
      ) end as previous_attendance
    from event_sessions s
    where event_venue_id = %(venue)s and replay_id is null and status = 'SCHEDULED'
      and coalesce(expected_end_at, starts_at) >= now() - interval '1 day'
      and starts_at < now() + interval '1 day'
    order by expected_end_at, event_session_id"""
# 기준 시각의 상태를 되살릴 값. LOG와 함께 쓴다
STATE = """c.call_id, c.parent_call_id, c.requested_at, c.status,
      later.call_id is not null as is_changed, later.before_status,
      coalesce(past.after_status, 'REQUESTED') as logged_status"""
LOG = """left join lateral (select e.call_id, e.before_status from call_events e
      where e.call_id = c.call_id and e.occurred_at > %(as_of)s
      order by e.occurred_at, e.event_no limit 1) later on true
    left join lateral (select e.after_status from call_events e
      where e.call_id = c.call_id and e.occurred_at <= %(as_of)s
      order by e.occurred_at desc, e.event_no desc limit 1) past on true"""
# 예약 변경은 version만 올리고 시각을 남기지 않는다. 트랜잭션 번호로도 기준 시각 전인지
# 알 수 없어, 기준 시각 전에 본 version(known)과 같을 때만 그때의 값으로 믿는다
EDITED = """(c.version > 1 and c.scheduled_at is not null
      and coalesce(later.before_status, c.status)
        in ('REQUESTED', 'PROVISIONAL', 'CONFIRMED')
      and c.version is distinct from (%(known)s::jsonb ->> c.call_id)::int)"""
VERSIONS = """
    select clock_timestamp() as at,
      coalesce(jsonb_object_agg(call_id, version), '{}') as versions
    from calls where version > 1 and scheduled_at is not null
      and status in ('REQUESTED', 'PROVISIONAL', 'CONFIRMED')"""
# 출발지와 희망 구역의 행사장. PLACED와 함께 쓴다
PLACE = """st_x(st_transform(c.origin::geometry, 5179)) as east,
      st_y(st_transform(c.origin::geometry, 5179)) as north,
      z.event_venue_id as venue_id"""
PLACED = """left join call_conditions k on k.call_id = c.call_id
    left join zones z on z.zone_id = k.zone_id"""
IN_SLOTS = """coalesce(c.scheduled_at, k.ready_at) >= %(start)s
        and coalesce(c.scheduled_at, k.ready_at) < %(end)s"""
CALLS = f"""
    select {STATE}, k.headcount, coalesce(c.scheduled_at, k.ready_at) as leaves_at,
      {EDITED} as is_edited, {PLACE},
      exists (select 1 from zones o where o.event_venue_id <> %(venue)s
        and st_dwithin(o.location, c.origin, %(near)s)) as is_near_other
    from calls c {PLACED}
    {LOG}
    where c.requested_at <= %(as_of)s
      and (coalesce(c.scheduled_at, k.ready_at) is null or {EDITED} or {IN_SLOTS})
    order by c.call_id"""
# 기준 시각 뒤에 앞 호출을 이어 들어와 지금 유효한 호출
FOLLOW_UPS = f"""
    select c.call_id, k.headcount, coalesce(c.scheduled_at, k.ready_at) as leaves_at,
      {PLACE}
    from calls c {PLACED}
    where c.requested_at > %(as_of)s and c.parent_call_id is not null
      and c.status in ('REQUESTED', 'PROVISIONAL', 'CONFIRMED') and {IN_SLOTS}
    order by c.call_id"""
# 고른 호출과 parent_call_id로 이어진, 기준 시각까지 들어온 나머지. 시각, 격자, 행사장이
# 달라도 같은 일행이다
FAMILY = f"""
    with recursive family as (
      select call_id, parent_call_id from calls where call_id = any(%(ids)s::text[])
      union
      select o.call_id, o.parent_call_id from family f join calls o
        on o.call_id = f.parent_call_id or o.parent_call_id = f.call_id)
    select {STATE}
    from family join calls c on c.call_id = family.call_id
    {LOG}
    where c.requested_at <= %(as_of)s and c.call_id <> all(%(ids)s::text[])
    order by c.call_id"""

# 앞 조회의 (시각, {바뀐 적 있는 예약: version}). 워커는 한 프로세스에서 매분 부른다.
# 다시 켠 직후나 방금 바뀐 예약은 한 번 미상이 되고 다음 분에 풀린다
_seen = None


def read_sessions(conn: psycopg.Connection, event_venue_id: str) -> list[dict]:
    """실제 회차. 기준 시각을 정하기 전에 읽어야 그 뒤에 바뀐 회차가 섞이지 않는다."""
    try:
        with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            cur.execute("set local timezone = 'UTC'")
            return cur.execute(SESSIONS, {"venue": event_venue_id}).fetchall()
    except psycopg.DataError as e:  # 파이썬으로 옮기지 못하는 값(infinity 시각 등)
        raise ValueError("INPUT_INVALID") from e


def read_calls(conn: psycopg.Connection, ctx: dict) -> list[dict]:
    """세 구간에 예측 격자를 나서는 유효한 실제 호출과 그 일행의 끝난 호출.

    끝난 호출은 일행을 잇는 데만 쓰므로 leaves_at, origin, size가 None이다.
    conn은 autocommit이고 트랜잭션 밖이어야 한다. 호출은 모두 한 스냅샷에서 읽는다.
    """
    global _seen
    corners = _check(ctx)
    is_usable = _seen is not None and _seen[0] <= ctx["as_of"]
    values = {
        "known": Jsonb(_seen[1] if is_usable else {}),
        "venue": ctx["event_venue_id"],
        "as_of": ctx["as_of"],
        "start": ctx["starts"][0],
        "end": ctx["starts"][-1] + SLOT,
        "near": NEAR,
    }
    try:
        _settle(conn, ctx["as_of"])
        with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            cur.execute("set transaction isolation level repeatable read, read only")
            cur.execute("set local timezone = 'UTC'")
            rows =cur.execute(CALLS, values).fetchall()
            seen = cur.execute(VERSIONS).fetchone()
            _seen = seen["at"], seen["versions"]  # 아래에서 미상이 되어도 남겨야 풀린다
            calls = _pick_calls(rows, corners, ctx["event_venue_id"])
            values["ids"] = [c["call_id"] for c in calls]
            family = cur.execute(FAMILY, values).fetchall()
            _check_rebooked(cur, values, corners, calls)
    except psycopg.DataError as e:
        raise ValueError("INPUT_INVALID") from e
    return _join_family(calls, family)


def _check(ctx: dict) -> dict[tuple[int, int], str]:
    """기준 시각과 구간, 격자가 규격에 맞으면 {좌하단: 격자}를 준다."""
    as_of, origins = ctx["as_of"], ctx["origins"]
    if as_of.utcoffset() is None:
        raise ValueError("AS_OF_INVALID")
    first = EPOCH - (EPOCH - as_of - LEAD) // SLOT * SLOT  # 5분 경계로 올림
    if list(ctx["starts"]) != [first + SLOT * n for n in range(SLOT_COUNT)]:
        raise ValueError("STARTS_INVALID")
    corners = {_corner(origin): origin for origin in origins}
    if not corners or len(corners) != len(origins):
        raise ValueError("ORIGINS_INVALID")
    return corners


def _corner(origin: str) -> tuple[int, int]:
    """국가지점번호 10m 표기의 좌하단 (동, 북) m, EPSG:5179."""
    found = re.fullmatch(f"([{LETTERS}])([{LETTERS}])([0-9]{{4}})([0-9]{{4}})", origin)
    if not found:
        raise ValueError("ORIGINS_INVALID")
    east = 700_000 + LETTERS.index(found[1]) * 100_000 + int(found[3]) * 10
    north = 1_300_000 + LETTERS.index(found[2]) * 100_000 + int(found[4]) * 10
    if east % CELL or north % CELL:
        raise ValueError("ORIGINS_INVALID")
    return east, north


def _floor(meters: float) -> int:
    return int(meters // CELL) * CELL


def _settle(conn: psycopg.Connection, as_of: datetime) -> None:
    """늦은 커밋을 기다린다."""
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        # 트랜잭션 밖이라 부를 때마다 지금의 활동을 본다
        is_future, is_pending = conn.execute(SETTLED, {"as_of": as_of}).fetchone()
        if is_future:
            raise ValueError("AS_OF_IN_FUTURE")
        if not is_pending:
            return
        if time.monotonic() >= deadline:
            raise ValueError("CALL_WRITES_PENDING")
        time.sleep(POLL_SECONDS)


def _get_status(r: dict) -> str:
    """기준 시각의 상태. 그 뒤의 변화는 되돌린다."""
    status = r["before_status"] if r["is_changed"] else r["status"]
    if (status in ACTIVE) != (r["logged_status"] in ACTIVE):
        raise ValueError("CALL_HISTORY_MISMATCH")
    return status


def _find_cell(r: dict, corners: dict, venue_id: str) -> str | None:
    """출발지가 있는 예측 격자. 격자 밖이거나 다른 행사장의 호출이면 None."""
    if r["venue_id"] not in (None, venue_id):
        return None
    return corners.get((_floor(r["east"]), _floor(r["north"])))


def _check_rebooked(
    cur: psycopg.Cursor, values: dict, corners: dict, calls: list[dict]
) -> None:
    """기존 일행이 기준 시각 뒤 예측 칸에서 다시 불렀는데 그 칸에서 뺀 적이 없으면 거부한다.

    읽는 쪽은 최초 요청이 기준 시각 전이면 여기서 뺐다고 보고 빼지 않는다. calls(여기서 뺀
    호출)를 같은 격자, 구간, 인원으로 이은 것만 정상 전환이다. 기준 시각에 모두 끝나 있었거나
    유효한 호출이 예측 칸, 구간, 행사장 밖이었으면 뺀 적이 없고, 격자나 구간, 인원이 바뀌었으면
    다른 곳에서 뺐다. 예측 칸이나 구간 밖으로 옮긴 호출은 뺄 예측이 없어 보지 않는다.

    다른 행사장의 구역을 희망했어도 거르지 않는다. 추천은 그 구역이 승차 지점으로 등록돼
    있지 않으면 이 행사장의 호출로 셀 수 있는데, 등록 여부를 여기서는 모른다.
    """

    def get_place(origin, leaves_at, size):
        return origin, (leaves_at - values["start"]) // SLOT, size

    subtracted = {
        c["call_id"]: get_place(c["origin"], c["leaves_at"], c["size"]) for c in calls
    }
    for r in cur.execute(FOLLOW_UPS, values).fetchall():
        origin = corners.get((_floor(r["east"]), _floor(r["north"])))
        if origin is None:
            continue
        family = cur.execute(FAMILY, {**values, "ids": [r["call_id"]]}).fetchall()
        place = get_place(origin, r["leaves_at"], r["headcount"])
        # 비어 있으면 기준 시각 뒤에 시작한 일행이라 읽는 쪽이 뺀다
        if family and all(subtracted.get(f["call_id"]) != place for f in family):
            raise ValueError("CALL_REBOOKED_AFTER_AS_OF")


def _pick_calls(rows: list[dict], corners: dict, venue_id: str) -> list[dict]:
    calls = []
    for r in rows:
        if r["is_edited"]:  # 옛 시각과 출발지를 몰라 어느 칸에서 뺄지 정할 수 없다
            raise ValueError("CALL_CHANGED_AFTER_AS_OF")
        origin = _find_cell(r, corners, venue_id)
        if origin is None:
            continue
        status = _get_status(r)
        if status not in ACTIVE:
            continue
        if r["venue_id"] is None and r["is_near_other"]:
            raise ValueError("CALL_VENUE_AMBIGUOUS")
        if r["headcount"] not in range(1, 5):  # 조건이 없는 호출은 None이다
            raise ValueError("CALL_INVALID")
        calls.append(
            {
                "call_id": r["call_id"],
                "parent_call_id": r["parent_call_id"],
                "requested_at": r["requested_at"],
                "leaves_at": r["leaves_at"],
                "origin": origin,
                "size": r["headcount"],
                "status": status,
            }
        )
    return calls


def _join_family(calls: list[dict], family: list[dict]) -> list[dict]:
    """같은 일행의 나머지 호출을 더하고 모두에 최초 요청 시각을 적는다."""
    by_id = {c["call_id"]: c for c in calls}
    for r in family:
        by_id[r["call_id"]] = {
            **{k: r[k] for k in ("call_id", "parent_call_id", "requested_at")},
            **dict.fromkeys(("leaves_at", "origin", "size")),
            "status": _get_status(r),
        }
    active_roots = set()
    for call in by_id.values():
        root, passed = call, {call["call_id"]}
        while (parent := root["parent_call_id"]) is not None:
            if parent in passed:
                raise ValueError("CALL_CHAIN_CYCLE")
            if parent not in by_id:
                raise ValueError("CALL_CHAIN_MISSING")
            passed.add(parent)
            root = by_id[parent]
        call["first_requested_at"] = root["requested_at"]
        if call["status"] in ACTIVE:
            # 앞 호출이 끝나야 다음 호출이 이어진다. 둘 다 유효하면 두 번 빼게 된다
            if root["call_id"] in active_roots:
                raise ValueError("CALL_CHAIN_CONFLICT")
            active_roots.add(root["call_id"])
    return list(by_id.values())
