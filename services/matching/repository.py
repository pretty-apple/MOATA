"""중형 동승 매칭의 SQL.

잠금 순서는 언제나 배차 공통 잠금(dispatch.repository.lock) → 호출 → 일행 → 참여자 → 회원 → 조건 → 제안 → 두 일행의 줄(offer_parties)
→ 칸 점유 → 할 일(dispatch_events)이고, 같은 종류는 ID 순이다. B의 load_calls, load_offers와 같다. 하나라도 거꾸로 잡으면 서로 기다리다 멈춘다.
할 일을 꺼낼 때도 먼저 잠그지 않고 읽기만 한다.
"""
import math
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import namedtuple_row
from psycopg.types.json import Jsonb

from boarding.guide import WALK_METERS_PER_SECOND
from core.http import ApiError, utc_z
from dispatch import rules, search
from dispatch.basis import canonical
from dispatch.repository import CONTROL_ENDED
from matching.engine import Candidate, PickupOption, Request, parse_utc

# DRIVER_SEARCH는 notified_at이 비어 있으면 아직 끝나지 않은 일이다. HOLD_RELEASE는 이미 푼 기록이라 바로 채운다
DRIVER_SEARCH, HOLD_RELEASE = "DRIVER_SEARCH_REQUESTED", "HOLD_RELEASE_REQUESTED"
REP_SECONDS, TOTAL_SECONDS = 45, 90  # P08: 칸을 잡은 때부터 대표 응답, 대표와 기사 응답을 합친 시간
REP_TIMEOUT, DEADLINE_PASSED = "REP_TIMEOUT", "DEADLINE_PASSED"  # 마감이 지난 까닭. 앞의 것만 대표 탓이다
GENDER_RULES = {"SAME_GENDER": "SAME", "ANY": "ANY"}
ACTIVE = "('HELD', 'REP_PENDING', 'DRIVER_PENDING')"
# 승차장을 바꾼 호출은 확정 제안이 둘 이상이다. 지금 운행이 쓰는 제안 (p: proposals, c: calls)
IN_USE = ("exists (select 1 from trip_parties y join trips t using (trip_id)"
          " where y.call_id = c.call_id and y.left_at is null and t.final_proposal_id = p.proposal_id)")
WAIT_LIMIT_AT = "coalesce(c.wait_limit_at, c.requested_at + make_interval(mins => k.wait_limit))"
# 이 제안을 확보한 이력(HELD)이 있는지 (o: offer_parties). 둘은 같은 뜻이다. 앞의 것은 제안마다 찾고, 뒤의 것은 이력을 한꺼번에 읽어 두고
# 찾으므로 제안도 호출도 지정하지 않은 정리에서만 쓴다. 목록에 null이 있으면 없는 제안도 없다고 답하지 못하므로 뺀다
_HAS_HELD = "exists (select 1 from dispatch_events v where v.proposal_id = o.proposal_id and v.kind::text = 'HELD')"
_HAS_HELD_IN_ALL = "(o.proposal_id in (select v.proposal_id from dispatch_events v where v.kind::text = 'HELD' and v.proposal_id is not null))"


def _same_seat(has_held: str) -> str:
    """B가 확보할 때 그 참여자 자리에 있던 회원이 지금도 그 자리에 있는지 (o: offer_parties, m: party_members)

    근거는 있는데 회원 기록이 없거나 다르면 제안을 받은 사람이 아니다. 근거가 사라졌어도 실제 B가 확보한 기록(HELD 이력이나 회원 점유)이
    남아 있으면 누구의 자리였는지 알 수 없으므로 모두 막는다. 그런 기록도 없는 제안(대역이거나 옛 제안)만 가리지 않는다.
    """
    return ("(exists (select 1 from dispatch_context x where x.proposal_id = o.proposal_id"
            " and (x.snapshot::jsonb -> 'calls' -> o.call_id -> 'members' ->> m.participant_id) = m.member_id)"
            " or not exists (select 1 from dispatch_context x where x.proposal_id = o.proposal_id)"
            f" and not {has_held}"
            " and not exists (select 1 from dispatch_member_holds h where h.proposal_id = o.proposal_id))")


def _current_rep(same_seat: str) -> str:
    """제안을 받은 대표가 지금도 그 일행의 대표일 때만 나온다 (c: calls, o: offer_parties)"""
    return ("select m.member_id from party_members m where m.party_id = c.party_id and m.participant_id = o.rep_id"
            f" and m.role = 'REPRESENTATIVE' and m.invite_status = 'ACCEPTED' and {same_seat}")


SAME_SEAT = _same_seat(_HAS_HELD)
CURRENT_REP, _CURRENT_REP_IN_ALL = _current_rep(SAME_SEAT), _current_rep(_same_seat(_HAS_HELD_IN_ALL))
# 요청한 사람이 지금 그 일행인지 (c: calls)
MEMBER = "select 1 from party_members m where m.party_id = c.party_id and m.member_id = %(member)s and m.invite_status = 'ACCEPTED'"
# 제안의 지금 version에 한 응답만 인정한다 (p: proposals, o: offer_parties)
DECISION = ("case when exists (select 1 from dispatch_events e where e.proposal_id = o.proposal_id and e.call_id = o.call_id"
            " and e.kind::text = 'REP_' || o.decision::text and e.version = p.version) then o.decision end")
# 대표가 응답한 이력 전부. [[종류, version], ...] (o: offer_parties)
ANSWERS = ("(select coalesce(jsonb_agg(jsonb_build_array(e.kind::text, e.version)), '[]'::jsonb) from dispatch_events e"
           " where e.proposal_id = o.proposal_id and e.call_id = o.call_id and e.kind::text in ('REP_ACCEPTED', 'REP_DECLINED'))")
# 이 제안이 지금 쥔 호출과, 점유가 풀린 채 취소된 호출 (p: proposals, c: calls). 둘 다 아니면 다른 제안의 것이거나 이미 풀려난 호출이다
OWNED = "(c.status = 'PROVISIONAL' and c.active_proposal_id is not distinct from p.proposal_id)"
CANCELED = "(c.status = 'CANCELED' and c.active_proposal_id is null)"
# B가 확보하며 남긴 동승 근거의 대표 마감과, 걸어서 승차 시각에 닿으려면 늦어도 출발해야 하는 시각 (p: proposals)
# 근거가 없는 제안이면 둘 다 null이다. 근거는 있는데 걷는 시간이 빠졌으면 확인할 수 없으므로 이미 늦은 것으로 본다
_WALK = "x.snapshot::jsonb -> 'calls' -> o.call_id -> 'walk_seconds'"
# 하루를 넘는 값은 알 수 없는 것으로 본다. 그대로 빼면 시각의 범위를 넘어 오류가 날 수 있다. _is_walk와 같은 기준이다
MAX_WALK_SECONDS = 86400
_WALK_SECONDS = (f"case when jsonb_typeof({_WALK}) = 'number' then case when ({_WALK})::numeric between 0 and {MAX_WALK_SECONDS}"
                 f" then ({_WALK})::float8 end end")
HELD_LIMITS = (f"select max(x.rep_by) as rep_by, case when count(*) = count({_WALK_SECONDS})"
               f" then p.pickup_at - make_interval(secs => max({_WALK_SECONDS})) else to_timestamp(0) end as leave_by"
               " from dispatch_context x join offer_parties o on o.proposal_id = x.proposal_id"
               " where x.proposal_id = p.proposal_id and x.rep_by is not null")
# 아래는 매칭이 닫거나 넘겨도 되는 제안을 고르는 조건 (p: proposals)
OFFERS = "select 1 from offer_parties o join calls c on c.call_id = o.call_id where o.proposal_id = p.proposal_id"
_OFFER_COUNT = "(select count(*) from offer_parties o where o.proposal_id = p.proposal_id)"
_WAS_HELD = "(p.route_plan ->> 'held_at' is not null and p.route_plan ->> 'respond_by' is not null)"
_PARTIES = "(p.route_plan -> 'parties')::jsonb"
# proposals._is_offer_lost와 같은 기준이다. 배열이 아닌 값의 길이를 재면 오류가 나므로 case로 순서를 지킨다
OFFER_LOST = (f"({_OFFER_COUNT} = 1 and {_WAS_HELD}"
              f" and case when jsonb_typeof({_PARTIES}) = 'array' then jsonb_array_length({_PARTIES}) = 2 else false end)")
# proposals._is_ours와 같은 기준이다. 두 호출이 모두 취소된 옛 제안만 아래 OLD_CANCELED로 따로 고른다
OURS = (f"(({_OFFER_COUNT} = 2 or {OFFER_LOST})"
        f" and (exists ({OFFERS} and {OWNED}) or not exists ({OFFERS} and not {CANCELED}) and {_WAS_HELD}))")
# 두 시각을 남기기 전에 확보하고 두 호출이 모두 취소돼 OURS로는 가릴 수 없는 제안. 정말 쥐었던 것인지는 B의 근거를 읽어 is_old_hold로 정한다
OLD_CANCELED = (f"({_OFFER_COUNT} = 2 and not exists ({OFFERS} and not {CANCELED}) and not {_WAS_HELD}"
                " and exists (select 1 from dispatch_context d where d.proposal_id = p.proposal_id))")
# 지금 version의 기사 찾기가 아직 B에 넘어가지 않았는지
NOT_HANDED_OVER = (f"exists (select 1 from dispatch_events e where e.proposal_id = p.proposal_id and e.kind = '{DRIVER_SEARCH}'"
                   " and e.version = p.version and e.notified_at is null)")
PICKED = ("(%(proposal)s::text is null or p.proposal_id = %(proposal)s::text) and (%(call)s::text is null or exists"
          " (select 1 from offer_parties o where o.proposal_id = p.proposal_id and o.call_id = %(call)s::text))")

Points = dict[str, tuple[float, float]]


async def _all(conn: AsyncConnection, query: str, values: Any = ()) -> list[Any]:
    cur = conn.cursor(row_factory=namedtuple_row)
    await cur.execute(query, values)
    return await cur.fetchall()


async def _one(conn: AsyncConnection, query: str, values: Any = ()) -> Any | None:
    rows = await _all(conn, query, values)
    return rows[0] if rows else None


async def db_now(conn: AsyncConnection) -> datetime:
    return (await _one(conn, "select clock_timestamp() as at")).at


def dispatch_unavailable() -> ApiError:
    return ApiError(503, "DISPATCH_UNAVAILABLE", "지금은 배차를 처리할 수 없습니다. 잠시 후 다시 시도해 주세요.")


KEPT_JOB = "JOB-KP-"  # B가 묶어 둔 짝을 그대로 다시 등록한 작업의 머리 (#293)


async def open_calls(conn: AsyncConnection, job_id: str | None = None) -> list[str]:
    """B가 새로 짝지어도 된다고 한 호출. 묶어 둔 짝(kept)은 B만 다시 평가하므로 그 짝의 작업(KEPT_JOB)을 확인할 때만 넣는다.

    B는 {open: [호출], kept: [(호출, 호출)]}을 준다. B의 함수가 아직 없으면 대신 고르지 않고 사용할 수 없다고 알린다.
    """
    waiting_groups = getattr(search, "waiting_groups", None)
    if waiting_groups is None:
        raise dispatch_unavailable()
    groups = await waiting_groups(conn, job_id=job_id)
    if job_id and job_id.startswith(KEPT_JOB):
        return list(dict.fromkeys(call_id for pair in groups["kept"] for call_id in pair))
    kept = {call_id for pair in groups["kept"] for call_id in pair}
    return [call_id for call_id in dict.fromkeys(groups["open"]) if call_id not in kept]


async def load_requests(conn: AsyncConnection, call_ids: list[str] | None = None, job_id: str | None = None) -> tuple[list[Request], Points]:
    """지금 상대를 찾는 중형 외부 동승 호출. DB의 분 단위 한도를 초로 바꾼다. Points는 승차·하차 지점의 위도와 경도다.

    승차 지점의 이름은 zone_id가 아니라 B의 pickup_point_id다. B가 지점을 정하지 않은 구역만 빠지고 나머지 구역은 남는다.
    """
    opened = await open_calls(conn, job_id)
    rows = await _all(
        conn,
        f"""select c.call_id, c.party_id, c.version, c.requested_at, {WAIT_LIMIT_AT} as wait_limit_at,
                   k.ready_at, k.headcount, k.taxi_type, k.gender_rule, k.max_size, k.walk_limit, k.wait_limit, k.detour_limit,
                   m.representative_id, m.genders, m.pool_consent, m.dropoffs, m.member_ids, m.eligible, z.zones
            from calls c join call_conditions k using (call_id)
            join lateral (
              select count(*) as accepted, array_agg(distinct x.gender) as genders, bool_and(p.pool_consent_at is not null) as pool_consent,
                     array_agg(p.member_id order by p.invite_seq) as member_ids,
                     bool_and(x.gender is not null and not exists (
                       select 1 from party_members y join calls d on d.party_id = y.party_id
                       where y.member_id = p.member_id and y.party_id <> p.party_id and y.invite_status = 'ACCEPTED'
                         and d.status in ('PROVISIONAL', 'CONFIRMED', 'BOARDED'))) as eligible,
                     max(p.participant_id) filter (where p.role = 'REPRESENTATIVE') as representative_id,
                     jsonb_agg(jsonb_build_array(st_y(p.dropoff::geometry), st_x(p.dropoff::geometry)) order by p.invite_seq)
                       filter (where p.dropoff is not null) as dropoffs
              from party_members p join members x using (member_id)
              where p.party_id = c.party_id and p.invite_status = 'ACCEPTED') m on m.accepted = k.headcount
            left join lateral (
              select jsonb_agg(jsonb_build_array(pickup_point_id, st_y(location::geometry), st_x(location::geometry), st_distance(location, c.origin))
                               order by pickup_point_id) as zones
              from zones join dispatch_pickup_policy using (zone_id) where status = 'OPEN' and (k.zone_id is null or zone_id = k.zone_id)
                and st_dwithin(location, c.origin, k.walk_limit * 60 * {WALK_METERS_PER_SECOND})) z on true
            where c.status = 'REQUESTED' and c.mode = 'EXTERNAL_POOL' and c.scheduled_at is null and k.taxi_type = 'MEDIUM'
              and m.representative_id is not null
              and num_nulls(k.gender_rule, k.max_size, k.walk_limit, k.wait_limit, k.detour_limit) = 0
              and c.call_id = any(%(opened)s::text[]) and (%(calls)s::text[] is null or c.call_id = any(%(calls)s::text[]))
              and not exists (select 1 from offer_parties o join proposals p using (proposal_id)
                              where o.call_id = c.call_id and p.status in {ACTIVE})
            order by c.requested_at, c.call_id""", {"calls": call_ids, "opened": opened})
    requests, points = [], {}
    for row in rows:
        dropoffs = [(f"{lat:.6f},{lng:.6f}", (lat, lng)) for lat, lng in row.dropoffs or []]
        zones = row.zones or []
        points.update(dropoffs)
        points.update({point_id: (lat, lng) for point_id, lat, lng, _ in zones})
        requests.append(Request(
            call_id=row.call_id, party_id=row.party_id, representative_id=row.representative_id, version=row.version,
            headcount=row.headcount, gender=row.genders[0] if len(row.genders) == 1 and row.genders[0] else "MIXED",
            gender_rule=GENDER_RULES[row.gender_rule], taxi_type=row.taxi_type, pool_consent=row.pool_consent, eligible=row.eligible,
            member_ids=tuple(row.member_ids), max_size=row.max_size,
            walk_limit_seconds=row.walk_limit * 60, wait_limit_seconds=row.wait_limit * 60, detour_limit_seconds=row.detour_limit * 60,
            requested_at=row.requested_at, ready_at=row.ready_at, wait_limit_at=row.wait_limit_at,
            pickups=tuple(PickupOption(pickup_point_id=point_id, walk_seconds=math.ceil(meters / WALK_METERS_PER_SECOND))
                          for point_id, _, _, meters in zones),
            dropoffs=tuple(name for name, _ in dropoffs)))
    return requests, points


async def excluded_pairs(conn: AsyncConnection, call_ids: list[str]) -> list[tuple[str, str]]:
    """대표가 거절했거나 답하지 않아 닫힌 짝과 B가 제외한 짝. 다시 제안하지 않는다."""
    rows = await _all(
        conn, "select a.call_id as one, b.call_id as other from proposals p join offer_parties a on a.proposal_id = p.proposal_id"
              " join offer_parties b on b.proposal_id = p.proposal_id and a.call_id < b.call_id"
              " where p.status = 'CLOSED' and p.kind = 'INITIAL' and p.close_reason in ('REP_REJECTED', 'REP_TIMEOUT')"
              " and a.call_id = any(%(calls)s) and b.call_id = any(%(calls)s)"
              " union select call_lo, call_hi from dispatch_exclusions where call_lo = any(%(calls)s) and call_hi = any(%(calls)s)", {"calls": call_ids})
    return sorted({(min(row), max(row)) for row in rows})  # 두 표의 정렬 기준이 달라도 같은 짝은 한 번만 준다


async def read_owners(conn: AsyncConnection, call_ids: list[str]) -> list[Any]:
    """호출을 지금 어느 매칭 작업이나 제안이 쥐고 있는지. 호출을 잠근 뒤에 읽는다."""
    return await _all(conn, "select call_id, status, dispatch_job_id, active_proposal_id, wait_limit_at from calls where call_id = any(%s) order by call_id",
                      (call_ids,))


async def read_job(conn: AsyncConnection, job_id: str) -> Any | None:
    """B가 저장한 매칭 요청과 결과."""
    return await _one(conn, "select request_body, result_body from dispatch_jobs where job_id = %s", (job_id,))


async def read_people(conn: AsyncConnection, call_ids: list[str]) -> list[Any]:
    """두 일행의 지금 참여자와 일행의 경로 version. 호출과 참여자를 잠근 뒤에 읽는다."""
    return await _all(
        conn, "select c.call_id, m.participant_id, m.pool_consent_at is not null as pool_consent, y.route_version"
              " from calls c join parties y on y.party_id = c.party_id"
              " join party_members m on m.party_id = c.party_id and m.invite_status = 'ACCEPTED' where c.call_id = any(%s)", (call_ids,))


async def read_held(conn: AsyncConnection, proposal_id: str) -> Any | None:
    """B가 이 제안을 확보하며 저장한 근거와 칸 예약의 마감. 둘 중 하나라도 없으면 None이다."""
    return await _one(
        conn, "select x.job_id, x.candidate_id, x.quote_id, x.held_at, x.rep_by, x.secure_by, x.quote_until,"
              " x.snapshot::jsonb -> 'calls' as calls, r.expires_at from dispatch_context x"
              " join reservations r on r.proposal_id = x.proposal_id and r.status = 'HELD' where x.proposal_id = %s", (proposal_id,))


async def try_lock_dispatch(conn: AsyncConnection) -> bool:
    """dispatch.repository.lock과 같은 잠금을 기다리지 않고 얻는다. 남이 쥐고 있으면 False."""
    return (await _one(conn, "select pg_try_advisory_xact_lock(2, 1) as is_locked")).is_locked


async def _lock_rows(conn: AsyncConnection, table: str, column: str, values: list[str], order: str, picked: str, mode: str) -> list[str] | None:
    """column이 values에 드는 줄을 order 순으로 잠그고 picked 값을 준다. skip locked로 건너뛴 줄이 있으면 None이다."""
    rows = await _all(conn, f"select {picked} as picked from {table} where {column} = any(%s) order by {order} for {mode}", (values,))
    total = await _one(conn, f"select count(*) as n from {table} where {column} = any(%s)", (values,))
    return [row.picked for row in rows] if len(rows) == total.n else None


async def lock_calls(conn: AsyncConnection, call_ids: Iterable[str], skip_locked: bool = False, is_editing: bool = False) -> bool:
    """호출 → 일행 → 참여자 → 회원 → 조건을 잠근다. 이 뒤에 읽은 대표와 참여 상태는 트랜잭션이 끝날 때까지 바뀌지 않는다.

    초대 중인 사람이 수락하는 것도 막아야 하므로 참여 상태를 가리지 않고 모두 잠근다. 다음에 잠글 대상은 앞의 것을 잠근 뒤에 읽는다.
    회원과 조건은 읽기만 하므로 B처럼 함께 읽을 수 있게 잠근다. 조건을 바꿀 때(is_editing)만 조건을 혼자 잠근다.
    잠그는 사이 줄이 빠졌거나, skip_locked인데 남이 쓰는 줄이 하나라도 있으면 False다. 그때는 일부만 잠겼으므로 아무것도 하지 말고 트랜잭션을 끝낸다.
    """
    ids, skip = sorted(set(call_ids)), " skip locked" if skip_locked else ""
    parties = await _lock_rows(conn, "calls", "call_id", ids, "call_id", "party_id", f"update{skip}")
    if parties is None or await _lock_rows(conn, "parties", "party_id", parties, "party_id", "party_id", f"update{skip}") is None:
        return False
    members = await _lock_rows(conn, "party_members", "party_id", parties, "participant_id", "member_id", f"update{skip}")
    if members is None or await _lock_rows(conn, "members", "member_id", members, "member_id", "member_id", f"share{skip}") is None:
        return False
    return await _lock_rows(conn, "call_conditions", "call_id", ids, "call_id", "call_id", f"{'update' if is_editing else 'share'}{skip}") is not None


async def lock_proposal(conn: AsyncConnection, proposal_id: str, skip_locked: bool = False) -> bool:
    """두 호출과 거기 딸린 줄, 제안, 두 일행의 줄을 잠근다. 제안이 없거나, skip_locked인데 남이 쓰는 중이면 False.

    호출은 제안보다 먼저 잠그므로 어느 호출인지 잠그기 전에 읽고, 다 잠근 뒤에 다시 읽어 그사이 하나라도 끼어들거나 빠졌으면 False다.
    잠그면서 읽으면 기다리기 전의 시각으로 만료를 판단할 수 있다. 내용은 다 잠근 뒤에 따로 읽는다.
    한 일행의 줄이 사라졌으면 그 호출이 취소됐는지도 봐야 하므로 처음의 두 호출을 함께 ID 순으로 잠근다.
    """
    skip = " skip locked" if skip_locked else ""
    before = {o.call_id for o in await _all(conn, "select call_id from offer_parties where proposal_id = %s", (proposal_id,))}
    origin = await read_origin(conn, proposal_id) if len(before) == 1 else []
    if not await lock_calls(conn, before.union(origin), skip_locked):
        return False
    if not await _one(conn, f"select 1 as locked from proposals where proposal_id = %s for update{skip}", (proposal_id,)):
        return False
    offers = await _lock_rows(conn, "offer_parties", "proposal_id", [proposal_id], "call_id", "call_id", f"update{skip}")
    return offers is not None and set(offers) == before


async def read_origin(conn: AsyncConnection, proposal_id: str) -> list[str]:
    """제안을 만들 때의 두 호출. 처음 남긴 이력과 저장한 경로가 같은 두 호출을 가리킬 때만 주고, 아니면 비어 있다."""
    row = await _one(
        conn, "select p.route_plan, array(select distinct e.call_id::text from dispatch_events e where e.proposal_id = p.proposal_id"
              " and e.kind::text = 'PROPOSED') as proposed from proposals p where p.proposal_id = %s", (proposal_id,))
    parties = row.route_plan.get("parties") if row and isinstance(row.route_plan, dict) else None
    if not _list_of(_shape(call_id=_is_text))(parties):
        return []
    ids = sorted(party["call_id"] for party in parties)
    return ids if len(set(ids)) == 2 and ids == sorted(row.proposed) else []


async def is_origin_canceled(conn: AsyncConnection, proposal_id: str, call_id: str) -> bool:
    """call_id의 줄만 남은 제안에서, 처음의 두 호출 가운데 점유가 풀린 채 취소된 것이 있는지. 두 호출을 잠근 뒤에 읽는다."""
    origin = await read_origin(conn, proposal_id)
    return call_id in origin and any(c.status == "CANCELED" and c.active_proposal_id is None for c in await read_owners(conn, origin))


async def has_leftover(conn: AsyncConnection, proposal_id: str) -> bool:
    """B가 푼 뒤에도 이 제안이 쥔 칸 예약(풀리지 않은 모든 상태), 회원 점유, 호출이 남아 있는지."""
    return (await _one(
        conn, "select exists (select 1 from reservations where proposal_id = %(id)s and status::text in ('HELD', 'RESERVED', 'OCCUPIED'))"
              " or exists (select 1 from dispatch_member_holds where proposal_id = %(id)s)"
              " or exists (select 1 from calls where active_proposal_id = %(id)s) as is_left", {"id": proposal_id})).is_left


async def read_proposal(conn: AsyncConnection, proposal_id: str) -> Any | None:
    """close_detail은 제안을 닫을 때 dispatch_events에 남긴 상세 사유다.

    held_until은 풀리지 않은 칸 예약이 끝나는(이미 지났으면 끝난) 시각이다. 예약이 없거나 풀렸으면 None이다.
    rep_by와 leave_by는 HELD_LIMITS를 본다. leave_by 정각까지는 출발할 수 있다.
    """
    return await _one(
        conn, "select p.proposal_id, p.version, p.status, p.pickup_at, p.expires_at, p.entrance, p.route_plan, p.close_reason,"
              " (select e.reason from dispatch_events e where e.proposal_id = p.proposal_id and e.kind = %s"
              " order by e.created_at desc limit 1) as close_detail,"
              " p.expires_at <= clock_timestamp() as is_expired, r.expires_at as held_until,"
              " coalesce(r.expires_at > clock_timestamp(), false) as is_hold_live, h.rep_by, h.leave_by,"
              " coalesce(h.leave_by < clock_timestamp(), false) as is_walk_late"
              " from proposals p left join reservations r on r.proposal_id = p.proposal_id and r.status = 'HELD'"
              f" left join lateral ({HELD_LIMITS}) h on true where p.proposal_id = %s and p.kind = 'INITIAL'", (HOLD_RELEASE, proposal_id))


async def read_offers(conn: AsyncConnection, proposal_id: str, member_id: str | None = None) -> list[Any]:
    """rep_member_id가 None이면 제안을 받은 대표가 더는 대표가 아니다. decision은 지금 version에 한 응답만 나온다.

    is_owned는 이 제안이 호출을 쥐고 있는지, is_canceled는 점유가 풀린 채 취소됐는지다.
    is_member는 제안을 볼 수 있는 일행인지, is_in_party는 확보한 뒤 자리에 들어온 회원까지 친 지금 일행인지다.
    saved_decision과 answers는 version을 가리지 않은 응답과 그 이력이다. is_consent_right가 쓴다.
    """
    return await _all(
        conn, "select o.offer_party_id, o.call_id, o.rep_id, o.solo_est, o.pooled_est, o.cap, o.detour, o.wait, o.replied_at, o.reply_receipt,"
              f" {DECISION} as decision, o.decision as saved_decision, {ANSWERS} as answers, c.party_id, c.state_version,"
              f" {OWNED} as is_owned, {CANCELED} as is_canceled, exists ({MEMBER} and {SAME_SEAT}) as is_member, exists ({MEMBER}) as is_in_party,"
              " r.member_id as rep_member_id, coalesce(r.member_id = %(member)s, false) as is_representative"
              " from offer_parties o join proposals p on p.proposal_id = o.proposal_id join calls c on c.call_id = o.call_id"
              f" left join lateral ({CURRENT_REP}) r on true where o.proposal_id = %(proposal)s order by o.call_id",
        {"member": member_id, "proposal": proposal_id})


async def ended_proposals(conn: AsyncConnection, proposal_id: str | None, call_id: str | None, limit: int, is_live_included: bool = False) -> list[str]:
    """대표 응답을 기다리거나 전원이 동의했지만 B에 넘기기 전인 제안 가운데, 시간이 지났거나 마감이 앞당겨졌거나 걸어서 닿을 수 없거나
    호출이나 칸이나 한 일행의 줄을 잃었거나 대표가 바뀐 것. 마감만 앞당겨졌으면 닫지 않고 제안의 마감을 줄이는 데 쓴다.

    B의 단독 제안이거나 호출을 쥔 근거가 없는 옛 제안은 닫지 않으므로 여기서 뺀다. 넣으면 매번 limit을 차지한다.
    is_live_included면 두 호출을 쥔 멀쩡한 제안도 준다. B에 점유를 물어야 하는 단건 확인에서만 쓴다.
    아니면 응답 기록이나 B의 확보 근거가 지금 DB와 어긋난 것도 잠그지 않고 읽어 함께 고른다. 잃었는지는 잠근 뒤 같은 판정(judge_basis)으로 다시 정한다.
    두 호출이 모두 취소된 옛 제안은 어느 쪽이든 B의 근거로 확보한 것이 확인될 때만(is_old_hold) 준다. 잠근 뒤에도 같은 판정을 쓴다.
    """
    # 칸 예약이 제안의 마감까지 가고, B가 남긴 근거가 있으면 확보한 뒤 앞당겨진 한도도 없는지
    held = ("exists (select 1 from reservations r left join dispatch_context x on x.proposal_id = r.proposal_id"
            " where r.proposal_id = p.proposal_id and r.status = 'HELD' and r.expires_at >= p.expires_at"
            " and (p.status <> 'REP_PENDING' or coalesce(x.rep_by >= p.expires_at, true)) and (x.proposal_id is null or r.expires_at <= least("
            "x.secure_by, x.quote_until, p.pickup_at, (select min(c.wait_limit_at) from offer_parties o join calls c on c.call_id = o.call_id"
            " where o.proposal_id = p.proposal_id))))")
    is_walk_late = f"(select h.leave_by from ({HELD_LIMITS}) h) < clock_timestamp()"
    current_rep = _CURRENT_REP_IN_ALL if proposal_id is None and call_id is None else CURRENT_REP
    broken = (f"(p.expires_at <= clock_timestamp() or not {held} or {OFFER_LOST} or {is_walk_late}"
              f" or exists ({OFFERS} and (not {OWNED} or not exists ({current_rep}))) or %(live)s::boolean)")
    rows = await _all(
        conn, f"select p.proposal_id, p.expires_at from proposals p where (p.status = 'REP_PENDING' and {OURS} and {broken}"
              f" or p.status = 'DRIVER_PENDING' and (p.expires_at <= clock_timestamp() or exists ({OFFERS} and {CANCELED})"
              f" or {OURS} and ({broken} or exists ({OFFERS} and ({DECISION})::text is distinct from 'ACCEPTED')))"
              f" and {NOT_HANDED_OVER}) and {PICKED} order by p.expires_at, p.proposal_id limit %(limit)s",
        {"proposal": proposal_id, "call": call_id, "limit": limit, "live": is_live_included})
    due = {row.proposal_id: row.expires_at for row in rows}
    for e in await read_basis(conn, proposal_id, call_id):
        if (not is_live_included and is_broken(e)) if e.is_ours else is_old_hold(e):  # 멀쩡한 것까지 포함했으면 쥔 제안은 이미 모두 골랐다
            due[e.proposal_id] = e.expires_at
    return sorted(due, key=lambda found: (due[found], found))[:limit]


async def read_basis(conn: AsyncConnection, proposal_id: str | None = None, call_id: str | None = None) -> list[Any]:
    """매칭이 맡고 있는 제안마다 응답 기록, B가 확보하며 남긴 근거, 그 근거와 대조할 지금 값. 한 번에 읽고 아무것도 잠그지 않는다.

    통제는 마감이 지난 뒤에 생긴 것을 빼려고 마감과 지금 가운데 이른 때로 본다. 나머지 기준은 dispatch.repository.find_block과 같다.
    is_riding은 두 일행의 회원이 다른 운행의 유효한 승객인지다. dispatch.repository.is_double_booked와 같은 기준이다.
    is_ours가 False인 줄은 두 호출이 모두 취소된 옛 제안이다. is_old_hold로 확인하기 전에는 매칭의 것으로 보지 않는다.
    제안도 호출도 지정하지 않으면 HELD 이력을 제안마다 찾지 않고 한 번에 모아 붙인다. 겹친 이력도 줄이지 않으므로 held_events는 어느 쪽이든 같다.
    """
    at = "least(clock_timestamp(), p.expires_at)"
    events, gathered, joined = "jsonb_agg(jsonb_build_array(v.call_id, v.created_at))", "", ""
    held_events = (f"(select coalesce({events}, '[]'::jsonb) from dispatch_events v"
                   " where v.proposal_id = p.proposal_id and v.kind::text = 'HELD')")
    if proposal_id is None and call_id is None:  # materialized가 없으면 계획에 따라 바깥 줄마다 다시 모을 수 있다
        gathered = (f"with held as materialized (select v.proposal_id, {events} as events from dispatch_events v"
                    " where v.kind::text = 'HELD' group by v.proposal_id) ")
        held_events, joined = "coalesce(held.events, '[]'::jsonb)", "left join held on held.proposal_id = p.proposal_id"
    rows = await _all(
        conn, f"""{gathered}select p.proposal_id, p.version, p.status, p.pickup_at, p.expires_at, p.route_plan, {OURS} as is_ours,
                   x.proposal_id is not null as has_context, x.rep_by,
                   x.snapshot, x.candidate_id, x.quote_id, x.zone_id, x.held_at, x.secure_by, x.quote_until, r.expires_at as held_until,
                   r.bay_id, r.start_at, r.end_at, r.seat_count, z.status as zone_status, z.location::text as location, y.revision, y.stop_seconds,
                   y.pickup_point_id, y.cutoff_lead_seconds, b.status as bay_status, q.quote_body,
                   {held_events} as held_events,
                   (select j.request_body -> 'calls' from dispatch_jobs j where j.job_id = x.job_id) as sent_calls,
                   (select a.candidate from dispatch_jobs j cross join lateral jsonb_array_elements(
                      case when jsonb_typeof(j.result_body -> 'candidates') = 'array' then j.result_body -> 'candidates' else '[]'::jsonb end) a(candidate)
                    where j.job_id = x.job_id and a.candidate ->> 'candidate_id' = x.candidate_id limit 1) as job_candidate,
                   exists (select 1 from zone_controls g where g.zone_id = x.zone_id and g.status <> all(%(ended)s::text[])
                     and (g.ends_at is null or g.ends_at > {at})
                     and (g.starts_at <= {at} or tstzrange(g.starts_at, g.ends_at) && tstzrange(r.start_at, r.end_at))) as is_blocked,
                   exists (select 1 from offer_parties o join calls c on c.call_id = o.call_id
                     join party_members n on n.party_id = c.party_id and n.invite_status = 'ACCEPTED'
                     join party_members m on m.member_id = n.member_id join trip_passengers w on w.participant_id = m.participant_id
                     join trip_parties l on l.trip_party_id = w.trip_party_id join trips t on t.trip_id = l.trip_id
                     where o.proposal_id = p.proposal_id and l.left_at is null and t.status in ('ASSIGNED', 'IN_PROGRESS')
                       and w.status not in ('ALIGHTED', 'NO_SHOW')) as is_riding,
                   (select coalesce(jsonb_agg(jsonb_build_array(h.member_id, h.call_id)), '[]'::jsonb)
                    from dispatch_member_holds h where h.proposal_id = p.proposal_id) as holds,
                   (select coalesce(jsonb_agg(jsonb_build_object(
                      'call_id', o.call_id, 'rep_id', o.rep_id, 'solo_est', o.solo_est, 'pooled_est', o.pooled_est, 'cap', o.cap,
                      'detour', o.detour, 'wait', o.wait, 'saved_decision', o.decision, 'replied_at', o.replied_at,
                      'reply_receipt', o.reply_receipt, 'answers', {ANSWERS},
                      'is_owned', {OWNED}, 'is_canceled', {CANCELED}, 'agreed_cap', c.agreed_cap,
                      'version', c.version, 'policy_id', c.policy_id, 'party_id', c.party_id, 'mode', c.mode, 'requested_at', c.requested_at,
                      'wait_limit_at', c.wait_limit_at, 'waited', trunc(extract(epoch from p.pickup_at - c.requested_at))::bigint,
                      'route_version', t.route_version, 'limits', to_jsonb(k), 'people', (
                        select coalesce(jsonb_agg(jsonb_build_object(
                          'participant_id', m.participant_id, 'member_id', m.member_id, 'role', m.role, 'pool_consent_at', m.pool_consent_at,
                          'dropoff', m.dropoff::text, 'status', u.status, 'phone_verified', u.phone_verified, 'gender', u.gender)
                          order by m.participant_id), '[]'::jsonb)
                        from party_members m join members u on u.member_id = m.member_id
                        where m.party_id = c.party_id and m.invite_status = 'ACCEPTED'))), '[]'::jsonb)
                    from offer_parties o join calls c on c.call_id = o.call_id join parties t on t.party_id = c.party_id
                    left join call_conditions k on k.call_id = c.call_id where o.proposal_id = p.proposal_id) as offers
            from proposals p left join dispatch_context x on x.proposal_id = p.proposal_id
            left join reservations r on r.proposal_id = p.proposal_id and r.status = 'HELD'
            left join zones z on z.zone_id = x.zone_id left join dispatch_pickup_policy y on y.zone_id = x.zone_id
            left join bays b on b.bay_id = r.bay_id and b.zone_id = x.zone_id
            left join dispatch_quotes q on q.quote_id = x.quote_id {joined}
            where (p.status = 'REP_PENDING' or p.status = 'DRIVER_PENDING' and {NOT_HANDED_OVER}) and ({OURS} or {OLD_CANCELED}) and {PICKED}""",
        {"proposal": proposal_id, "call": call_id, "ended": list(CONTROL_ENDED)})
    return [row._replace(offers=[SimpleNamespace(**o) for o in row.offers]) for row in rows]


# 아래는 read_basis와 read_offers가 읽은 값만 보는 판정이다. 저장된 JSON은 어떤 모양이든 올 수 있으므로 모양부터 확인하고 값을 꺼낸다

UNREADABLE, DAMAGED = "UNREADABLE", "DAMAGED"
# create가 후보에 덧붙여 저장하는 것. 나머지는 B가 확보하며 남긴 후보(shown)와 같아야 한다
PLAN_META = {"pickup_at", "held_at", "respond_by", "total_expires_at", "deadline_reason", "conditions"}
# 실제 B의 근거에만 있는 것. calls만 있으면 시험용 대역이다
REAL_KEYS = {"quote", "route_plan", "shown", "policy_revision", "stop_seconds", "bay_id", "seat_count", "as_of", "location", "pickup_point_id"}
# B가 확보하며 작업의 경로에 덧붙이는 것. 작업의 경로 안에 같은 이름이 있으면 후보의 식별자를 덮어쓰므로 받아들이지 않는다
ROUTE_IDS = {"candidate_id", "route_plan_id", "version"}
Check = Callable[[Any], Any]


def _at(value: Any) -> datetime | None:
    """시간대가 있는 시각을 UTC로 준다. 읽을 수 없거나 UTC로 나타낼 수 없으면 None."""
    try:
        at = datetime.fromisoformat(value)
        return at.astimezone(timezone.utc) if at.utcoffset() is not None else None
    except (OverflowError, TypeError, ValueError):
        return None


def _is_same(one: Any, other: Any) -> bool:
    """순서와 자료형까지 같은 내용인지. JSON으로 나타낼 수 없는 값끼리는 같다고 보지 않는다."""
    text = canonical(one)
    return text is not None and text == canonical(other)


def is_count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _is_walk(value: Any) -> bool:
    """시각에서 빼도 되는 도보 시간인지. B도 이 값을 시각에 더하고 뺀다."""
    return is_count(value) and value <= MAX_WALK_SECONDS


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and value != ""


def _shape(**checks: Check) -> Check:
    return lambda body: isinstance(body, dict) and all(check(body.get(name)) for name, check in checks.items())


def _list_of(check: Check) -> Check:
    return lambda body: isinstance(body, list) and bool(body) and all(check(x) for x in body)


_is_plan = _shape(held_at=_at, respond_by=_at, total_expires_at=_at, parties=_list_of(_shape(call_id=_is_text, headcount=is_count)),
                  stops=_list_of(_shape(sequence=is_count, arrival_seconds=is_count, call_ids=_list_of(_is_text))))


def _is_texts(body: Any) -> bool:
    return isinstance(body, dict) and bool(body) and all(map(_is_text, body.values()))


_is_held_call = _shape(walk_seconds=_is_walk, members=_is_texts)
_is_real_call = _shape(version=is_count, policy_id=_is_text, party_route_version=is_count, party_id=_is_text, rep_id=_is_text,
                       participants=_list_of(_is_text), requested_at=_at, wait_limit=is_count, dropoffs=_is_texts)
_is_real_snapshot = _shape(
    quote=_shape(quote_id=_is_text, valid_until=_at,
                 parties=_list_of(_shape(call_id=_is_text, solo_estimate_krw=is_count, pooled_estimate_krw=is_count, offered_cap_krw=is_count))),
    route_plan=_shape(candidate_id=_is_text, route_plan_id=_is_text, version=is_count, pickup_at=_at,
                      stops=_list_of(_shape(stop_id=_is_text, alight=_list_of(_is_text))), legs=_list_of(_shape()),
                      passenger_times=_list_of(_shape(participant_id=_is_text, detour_seconds=is_count))),
    shown=_shape(pickup_at=_at), policy_revision=is_count, stop_seconds=is_count, seat_count=is_count,
    bay_id=_is_text, pickup_point_id=_is_text, location=_is_text, as_of=_at)


def _is_plan_right(e: Any) -> bool:
    """create가 남긴 경로와 시각을 읽을 수 있고 시각의 순서가 맞는지.

    전원이 동의한 뒤에는 지난 대표 마감을 그대로 둔 채 전체 마감만 더 앞당겨질 수 있으므로 순서를 보지 않는다.
    """
    plan = e.route_plan
    return bool(_is_plan(plan)) and (e.status != "REP_PENDING" or _at(plan["held_at"]) < _at(plan["respond_by"]) <= _at(plan["total_expires_at"]))


def judge_basis(e: Any, is_followed: bool = False) -> str | None:
    """확보 근거를 읽을 수 없으면 UNREADABLE, 읽을 수는 있는데 지금 DB와 어긋나면 DAMAGED, 멀쩡하면 None.

    B의 is_held는 근거의 모양이 온전하다고 보고 읽으며, 원래 작업의 경로나 지금 조건과 어긋난 것을 모두 보지는 않는다.
    그래서 둘 중 하나면 B에 묻지 않고 잃은 것으로 정한다. 정리할 제안을 고를 때와 잠근 뒤에 같은 이 판정을 쓴다.
    is_followed는 B가 is_held에서 예약을 잠그고 지금 한도까지 앞당긴 뒤인지다. 그때는 아직 앞당기지 않은 예약을 봐주지 않는다.
    """
    plan, snapshot = e.route_plan, e.snapshot
    if not isinstance(plan, dict):
        return UNREADABLE
    # 회원 점유와 HELD 이력은 실제 B가 근거와 함께만 남긴다. 셋 다 없으면 대역이거나 근거를 남기기 전의 제안이다
    is_real = bool(e.holds) or bool(e.held_events)
    if not e.has_context:
        return UNREADABLE if is_real or plan.get("held_at") is not None and not _is_plan_right(e) else None
    is_old = is_real and _is_old_plan(plan) and e.rep_by is not None
    if is_old:  # 두 시각을 남기기 전의 제안이다. B의 근거로 채워 보고, 아래를 모두 지킬 때만 받아들인다
        e = _fill_old_plan(e)
    if not _is_basis_readable(e):
        return UNREADABLE
    is_real = is_real or not REAL_KEYS.isdisjoint(snapshot)
    if is_real and not _is_real_basis(snapshot):
        return UNREADABLE
    if _is_seat_changed(e):
        return DAMAGED
    if is_old and not all(o.is_owned for o in e.offers):
        return DAMAGED
    # 마감은 나머지가 모두 맞을 때만 계산할 수 있으므로 끝에 본다
    is_changed = is_real and (_is_plan_changed(e) or _is_place_changed(e) or _is_party_changed(e) or _is_deadline_changed(e, is_old, is_followed))
    return DAMAGED if is_changed else None


def _is_old_plan(plan: dict) -> bool:
    """칸을 잡은 시각과 대표 마감을 경로에 남기기 전에 만든 것인지. 하나만 없으면 옛것이 아니라 잃은 것이다."""
    return "held_at" not in plan and "respond_by" not in plan


def _fill_old_plan(e: Any) -> Any:
    respond_by = e.expires_at if e.status == "REP_PENDING" else e.rep_by
    return e._replace(route_plan={**e.route_plan, "held_at": e.held_at.isoformat(), "respond_by": respond_by.isoformat()})


def _is_basis_readable(e: Any) -> bool:
    """경로와 두 호출의 확보 근거를 읽을 수 있는지. 시험용 대역의 근거도 여기까지는 갖춘다."""
    calls = e.snapshot.get("calls") if isinstance(e.snapshot, dict) else None
    return (e.rep_by is not None and _is_plan_right(e) and isinstance(calls, dict) and set(calls) == {o.call_id for o in e.offers}
            and all(map(_is_held_call, calls.values())))


def _is_real_basis(snapshot: dict) -> bool:
    return bool(_is_real_snapshot(snapshot)) and all(map(_is_real_call, snapshot["calls"].values()))


def _is_seat_changed(e: Any) -> bool:
    return any({m["participant_id"]: m["member_id"] for m in o.people} != e.snapshot["calls"][o.call_id]["members"] for o in e.offers)


def is_old_hold(e: Any) -> bool:
    """두 시각을 남기기 전의 제안이고 두 호출이 모두 취소됐지만, 매칭의 제안으로 실제 B가 확보했다는 근거가 모두 맞는지.

    소유자가 지워졌으므로 B가 남긴 기록(HELD 이력, 자리, 경로, 견적, 예약, 마감)으로만 확인하고 하나라도 어긋나면 False다.
    확보한 뒤 구역이 닫혔거나 자격이나 한도가 바뀐 것은 누가 쥐었는지와 상관없으므로 보지 않는다. 보면 칸이 묶인 채 남는다.
    회원 점유는 취소하며 먼저 풀렸을 수 있으므로 남은 것이 두 일행의 것이기만 하면 된다.
    """
    if not isinstance(e.route_plan, dict) or not _is_old_plan(e.route_plan) or not e.has_context or e.rep_by is None:
        return False
    if len(e.offers) != 2 or not all(o.is_canceled for o in e.offers):
        return False
    e = _fill_old_plan(e)
    if not _is_basis_readable(e) or not _is_real_basis(e.snapshot) or _is_seat_changed(e):
        return False
    members = [[m["member_id"], o.call_id] for o in e.offers for m in o.people]
    return (all(held in members for held in e.holds)
            and not (_is_plan_changed(e) or _is_reservation_changed(e) or _is_record_changed(e) or _is_deadline_changed(e, True, False)))


def _hold_limits(e: Any) -> tuple[datetime, datetime] | None:
    """B가 확보할 때 정했어야 하는 전체 마감과, 지금 두 호출의 대기 한도까지 넣어 앞당길 마감. 계산할 수 없으면 None.

    B의 예약을 읽지 않고 따로 계산한다. B는 확보한 시각보다 1마이크로초 뒤까지만 앞당긴다.
    """
    held, sent = e.snapshot["calls"], e.sent_calls if isinstance(e.sent_calls, list) else []
    sent = [c for c in sent if isinstance(c, dict) and c.get("call_id") in list(held)]
    asked, current = [_at(c.get("wait_limit_at")) for c in sent], [_at(o.wait_limit_at) for o in e.offers]
    if sorted(c["call_id"] for c in sent) != sorted(held) or None in asked or None in current:
        return None
    try:
        first_waits = [_at(c["requested_at"]) + timedelta(minutes=c["wait_limit"]) for c in held.values()]
    except OverflowError:
        return None
    first = min(e.held_at + timedelta(seconds=TOTAL_SECONDS), *asked, *first_waits, e.quote_until, e.secure_by, e.pickup_at)
    return first, max(e.held_at + timedelta(microseconds=1), min(first, *current))


def _is_deadline_changed(e: Any, is_old: bool, is_followed: bool) -> bool:
    """확보한 시각과 예약, 대표, 제안의 마감이 원래 한도와 지금 한도로 설명되는지.

    B가 앞당긴 것을 제안이 아직 옮기지 않은 것은 맞는 것으로 본다. 경로에 남긴 전체 마감은 사본이라 여기서 보지 않고 예약에 맞춰 고친다.
    """
    plan, calls, until = e.route_plan, e.snapshot["calls"], e.held_until
    if (len(e.held_events) != len(calls) or {call_id for call_id, _ in e.held_events} != set(calls)
            or any(_at(at) != e.held_at for _, at in e.held_events) or _at(plan["held_at"]) != e.held_at):
        return True
    if e.quote_until != _at(e.snapshot["quote"]["valid_until"]) or (limits := _hold_limits(e)) is None:
        return True
    first, target = limits
    if not target <= until <= first or is_followed and until != target:
        return True
    if e.status != "REP_PENDING":  # 전원이 동의했으면 지난 대표 마감은 상관없다
        return not until <= e.expires_at <= first
    rep_until = e.held_at + timedelta(seconds=REP_SECONDS)
    latest = min(rep_until, first)
    if e.rep_by != min(rep_until, until) or not e.rep_by <= e.expires_at <= latest or _at(plan["respond_by"]) != e.expires_at:
        return True
    if is_old:  # 옛 제안은 마감을 앞당기며 까닭을 고치지 않았다. 근거가 모두 맞으므로 예약에 맞출 때 다시 정한다
        return plan.get("deadline_reason", REP_TIMEOUT) not in (REP_TIMEOUT, DEADLINE_PASSED)
    reasons = [deadline_reason(e.expires_at, until)]
    if until < first and e.expires_at == latest:  # B만 앞당겼으면 까닭은 아직 원래 마감의 것이다
        reasons.append(deadline_reason(e.expires_at, first))
    return plan.get("deadline_reason") not in reasons


def deadline_reason(respond_by: datetime, until: datetime) -> str:
    """전체 마감과 함께 끝나는 까닭은 자원이나 한도이므로 대표가 답하지 않은 것으로 보지 않는다."""
    return REP_TIMEOUT if respond_by < until else DEADLINE_PASSED


def is_held_by_dispatch(e: Any) -> bool:
    """실제 B가 확보한 제안인지. judge_basis가 멀쩡하다고 한 것에만 쓴다. 그러면 모든 마감을 B의 예약에 맞춰도 된다."""
    return e.has_context and bool(e.held_events)


def _pickup_of(shown: dict) -> datetime | None:
    """대표에게 보인 후보의 승차 시각. B처럼 Candidate로 읽으며, 읽을 수 없으면 None.

    _at은 날짜와 시각 사이에 어떤 글자가 와도 받아들여 B가 읽지 못하는 후보를 멀쩡하다고 보게 된다.
    """
    try:
        return Candidate.model_validate(shown).pickup_at
    except ValueError:
        return None


def _is_plan_changed(e: Any) -> bool:
    """대표에게 보인 경로와 승차 시각, 원래 작업의 경로와 견적이 확보할 때 그대로인지. 배열의 순서와 값의 자료형까지 본다.

    B는 저장한 작업의 후보와 견적으로만 확보하므로, 작업이나 견적의 본문이 없어 대조할 수 없는 것도 바뀐 것이다.
    """
    plan, snapshot, route, job = e.route_plan, e.snapshot, e.snapshot["route_plan"], e.job_candidate
    if not _is_same({k: v for k, v in plan.items() if k not in PLAN_META}, {k: v for k, v in snapshot["shown"].items() if k != "pickup_at"}):
        return True
    # 나머지 항목은 위에서 같다고 보았으므로 경로의 후보는 승차 시각만 바꿔 읽는다
    shown = snapshot["shown"]
    if not _at(route["pickup_at"]) == _pickup_of(shown) == e.pickup_at == _pickup_of({**shown, "pickup_at": plan.get("pickup_at")}):
        return True
    if not isinstance(job, dict) or not isinstance(job.get("route_plan"), dict) or not ROUTE_IDS.isdisjoint(job["route_plan"]):
        return True
    # 일행 안에서 내리는 곳이 바뀌거나 빠진 것은 대표에게 보인 경로에 없으므로 여기서만 걸린다.
    # 한쪽에만 있는 항목도 걸리게 통째로 비교한다. 근거의 필수 항목과 자료형은 _is_real_snapshot이 이미 보았으므로, 같으면 작업의 것도 온전하다
    first = {"candidate_id": e.candidate_id, "route_plan_id": job.get("route_plan_id"), "version": job.get("route_plan_version"), **job["route_plan"]}
    if not _is_same(route, first):
        return True
    # 개인별 금액이 바뀐 것은 여기서 걸린다
    return snapshot["quote"]["quote_id"] != e.quote_id or not _is_same(e.quote_body, snapshot["quote"])


def _is_reservation_changed(e: Any) -> bool:
    """칸 예약이 없거나 확보할 때의 칸, 인원, 시간과 다른지."""
    snapshot = e.snapshot
    return ((e.bay_id, e.seat_count, e.start_at) != (snapshot["bay_id"], snapshot["seat_count"], e.pickup_at)
            or (e.end_at - e.start_at).total_seconds() != snapshot["stop_seconds"])


def _is_place_changed(e: Any) -> bool:
    """구역, 정책, 칸과 예약이 확보할 때와 달라졌거나 닫혔는지."""
    snapshot = e.snapshot
    if _is_reservation_changed(e):
        return True
    if ((e.zone_status, e.bay_status, e.location, e.pickup_point_id, e.revision, e.stop_seconds)
            != ("OPEN", "OPEN", snapshot["location"], snapshot["pickup_point_id"], snapshot["policy_revision"], snapshot["stop_seconds"])):
        return True
    return e.secure_by != e.pickup_at - timedelta(seconds=e.cutoff_lead_seconds) or e.is_blocked


def _is_party_changed(e: Any) -> bool:
    """두 일행의 자격, 회원 점유, 조건이나 대표에게 보인 값이 확보할 때와 다르거나, 도보, 우회, 요금이 지금 한도를 넘는지."""
    snapshot, calls, route = e.snapshot, e.snapshot["calls"], e.snapshot["route_plan"]
    now_calls = {o.call_id: {"people": o.people, "limits": o.limits, "mode": o.mode} for o in e.offers}
    if rules.check_group(now_calls, snapshot["seat_count"]):
        return True
    if any(o.limits["zone_id"] not in (None, e.zone_id) for o in e.offers):  # 승차 구역을 정해 둔 일행은 그 구역에서만 탄다
        return True
    members = [m["member_id"] for o in e.offers for m in o.people]
    if e.is_riding or len(set(members)) != len(members):  # 같은 회원이 두 자리에 있거나 이미 다른 차를 탄다
        return True
    if _is_record_changed(e) or sorted(e.holds) != sorted([m["member_id"], o.call_id] for o in e.offers for m in o.people):
        return True
    # 동의한 상한을 넘는 견적은 B도 REQUOTE로 막는다(rules.check_quote). 상한을 정하지 않았으면 보지 않는다
    caps = {f["call_id"]: f["offered_cap_krw"] for f in snapshot["quote"]["parties"]}
    if any(o.agreed_cap is not None and caps[o.call_id] > o.agreed_cap for o in e.offers):
        return True
    # 늦었는지는 leave_by로 따로 보므로, 여기서는 제때 출발한다고 치고 B와 같은 규칙으로 한도만 본다
    walks = {call_id: held["walk_seconds"] for call_id, held in calls.items()}
    return rules.check_limits(now_calls, walks, route, e.pickup_at - timedelta(seconds=max(walks.values()))) is not None


def _is_record_changed(e: Any) -> bool:
    """두 일행과 대표에게 보인 값이 B가 남긴 견적, 경로, 확보 근거와 다른지. 지금 자격이나 한도는 보지 않는다."""
    snapshot, calls, route = e.snapshot, e.snapshot["calls"], e.snapshot["route_plan"]
    detours = {x["participant_id"]: x["detour_seconds"] for x in route["passenger_times"]}
    fares = {f["call_id"]: f for f in snapshot["quote"]["parties"]}
    # 모두 한 번씩만 나와야 한다
    if len(fares) != len(snapshot["quote"]["parties"]) or len(detours) != len(route["passenger_times"]):
        return True
    if set(fares) != set(calls) or set(detours) != {m["participant_id"] for o in e.offers for m in o.people}:
        return True
    if sorted(who for stop in route["stops"] for who in stop["alight"]) != sorted(detours):
        return True
    return any(_is_offer_changed(o, calls[o.call_id], fares[o.call_id], detours, _at(snapshot["as_of"])) for o in e.offers)


def _is_offer_changed(o: Any, held: dict, fare: dict, detours: dict[str, int], as_of: datetime) -> bool:
    if not o.limits:
        return True
    who = {m["participant_id"]: m for m in o.people}
    ready_at = _at(o.limits["ready_at"])
    return (o.wait_limit_at is None or ready_at is None or ready_at > as_of
            or (o.version, o.policy_id, o.route_version, o.party_id, o.limits["wait_limit"], _at(o.requested_at))
            != (held["version"], held["policy_id"], held["party_route_version"], held["party_id"], held["wait_limit"], _at(held["requested_at"]))
            or list(who) != held["participants"] or held["rep_id"] != o.rep_id  # 둘 다 DB의 participant_id 순서다
            or [i for i, m in who.items() if m["role"] == "REPRESENTATIVE"] != [o.rep_id]
            or held["dropoffs"] != {i: m["dropoff"] for i, m in who.items()}
            or (o.solo_est, o.pooled_est, o.cap) != (fare["solo_estimate_krw"], fare["pooled_estimate_krw"], fare["offered_cap_krw"])
            or (o.wait, o.detour) != (o.waited, max(detours[i] for i in who)))


def is_consent_right(proposal_id: str, version: int, o: Any) -> bool:
    """저장한 응답과 그 시각, 이력, 영수증이 서로 맞는지. 하나만 사라지거나 하나만 남아도 틀린 것이다.

    제안의 version이 오른 뒤 남은 옛 응답은 아직 답하지 않은 것일 뿐이므로, 그 version의 이력이 있으면 맞는 것으로 본다.
    """
    receipt, current = o.reply_receipt, {kind for kind, at in o.answers if at == version}
    if o.saved_decision is None:
        return receipt is None and o.replied_at is None and not current
    if current:
        return current == {f"REP_{o.saved_decision}"} and is_answer_right(proposal_id, version, o)
    was = receipt.get("version") if isinstance(receipt, dict) else None
    return type(was) is int and was < version and [f"REP_{o.saved_decision}", was] in o.answers


def is_answer_right(proposal_id: str, version: int, o: Any) -> bool:
    """이 version에 한 응답의 영수증과 응답 시각이 모두 온전한지."""
    return is_receipt_right(o.reply_receipt, proposal_id, o.call_id, version, o.rep_id, o.saved_decision) and is_reply_time_right(o)


def is_reply_time_right(o: Any) -> bool:
    """저장한 응답 시각이 영수증에 남긴 처음 응답의 시각과 초까지 같은지. 시각이 사라졌으면 틀린 것이다."""
    at = o.replied_at if isinstance(o.replied_at, datetime) else _at(o.replied_at)
    first = o.reply_receipt.get("response") if isinstance(o.reply_receipt, dict) else None
    return at is not None and isinstance(first, dict) and first.get("replied_at") == utc_z(at)


RECEIPT_KEYS = {"proposal_id", "call_id", "version", "decision", "replied_at", "status", "is_all_accepted", "expires_at", "close_reason"}
# 결정마다 처음 줄 수 있었던 (제안의 상태, 모두 수락했는지, 닫은 이유)
FIRST_RESULTS = {"ACCEPTED": [("REP_PENDING", False, None), ("DRIVER_PENDING", True, None)], "DECLINED": [("CLOSED", False, "REP_REJECTED")]}


def is_receipt_right(receipt: Any, proposal_id: str, call_id: str, version: int, rep_id: str, decision: str) -> bool:
    """남긴 응답 기록이 이 제안의 이 version에 이 대표가 한 결정과 맞는지. B에 검사가 있으면 B의 것을 쓰고, 없으면 같은 기준으로 본다."""
    judge = getattr(rules, "is_receipt", None)
    if judge is not None:
        return judge(receipt, proposal_id, call_id, version, rep_id, decision)
    first = receipt.get("response") if isinstance(receipt, dict) else None
    if not isinstance(first, dict) or set(first) != RECEIPT_KEYS:
        return False
    # 파이썬에서는 True == 1 == 1.0이므로 글로 바꿔 자료형까지 비교한다
    if (canonical([receipt.get(name) for name in ("version", "rep_id", "decision")]) != canonical([version, rep_id, decision])
            or canonical([first[name] for name in ("proposal_id", "call_id", "version", "decision")]) != canonical([proposal_id, call_id, version, decision])):
        return False
    return (_is_whole_second(first["replied_at"]) and _is_whole_second(first["expires_at"]) and type(first["is_all_accepted"]) is bool
            and (first["status"], first["is_all_accepted"], first["close_reason"]) in FIRST_RESULTS.get(decision, []))


def _is_whole_second(value: Any) -> bool:
    """2026-12-24T13:04:01Z 꼴의 실제로 있는 시각인지."""
    try:
        return isinstance(value, str) and utc_z(parse_utc(value)) == value
    except ValueError:
        return False


def is_broken(e: Any) -> bool:
    """잠그고 다시 볼 제안인지. 전체 마감의 사본이 B의 예약과 다른 것도 고르지만, 그것만으로는 닫지 않고 예약에 맞춰 고친다."""
    return judge_basis(e) is not None or _is_copy_wrong(e) or not all(is_consent_right(e.proposal_id, e.version, o) for o in e.offers)


def _is_copy_wrong(e: Any) -> bool:
    """judge_basis가 멀쩡하다고 한 실제 제안의 경로에 남긴 전체 마감이 예약과 다른지. 두 시각이 없는 옛 제안은 잠글 때 함께 고친다."""
    return is_held_by_dispatch(e) and not _is_old_plan(e.route_plan) and _at(e.route_plan["total_expires_at"]) != e.held_until


async def insert_proposal(conn: AsyncConnection, pickup_at: datetime, expires_at: datetime, route_plan: dict, entrance: str) -> tuple[str, int]:
    row = await _one(
        conn, "insert into proposals (pickup_at, expires_at, status, route_plan, entrance) values (%s, %s, 'REP_PENDING', %s, %s)"
              " returning proposal_id, version", (pickup_at, expires_at, Jsonb(route_plan), entrance))
    return row.proposal_id, row.version


async def set_plan(conn: AsyncConnection, proposal_id: str, expires_at: datetime, route_plan: dict) -> None:
    await conn.execute("update proposals set expires_at = %s, route_plan = %s where proposal_id = %s", (expires_at, Jsonb(route_plan), proposal_id))


async def insert_offer(conn: AsyncConnection, proposal_id: str, call_id: str, rep_id: str, solo_est: int, pooled_est: int,
                       cap: int | None, detour: int, wait: int) -> None:
    await conn.execute(
        "insert into offer_parties (proposal_id, call_id, rep_id, solo_est, pooled_est, cap, detour, wait) values (%s, %s, %s, %s, %s, %s, %s, %s)",
        (proposal_id, call_id, rep_id, solo_est, pooled_est, cap, detour, wait))


async def save_decision(conn: AsyncConnection, offer_party_id: str, decision: str) -> datetime:
    return (await _one(conn, "update offer_parties set decision = %s, replied_at = clock_timestamp() where offer_party_id = %s returning replied_at",
                       (decision, offer_party_id))).replied_at


async def save_receipt(conn: AsyncConnection, offer_party_id: str, receipt: dict) -> None:
    """어느 version에 어느 대표가 어떻게 답해 무엇을 받았는지. 다른 멱등 키로 같은 답을 다시 보내면 저장한 응답과 맞는지 이것으로 확인한다."""
    await conn.execute("update offer_parties set reply_receipt = %s where offer_party_id = %s", (Jsonb(receipt), offer_party_id))


async def set_status(conn: AsyncConnection, proposal_id: str, status: str, expires_at: datetime | None = None, close_reason: str | None = None) -> None:
    await conn.execute("update proposals set status = %s, expires_at = coalesce(%s, expires_at), close_reason = %s where proposal_id = %s",
                       (status, expires_at, close_reason, proposal_id))


async def bump_state(conn: AsyncConnection, call_id: str) -> int:
    """앱이 이벤트와 조회의 순서를 가릴 번호만 올린다. calls.version은 후보를 다시 확인할 번호라 조건이 바뀔 때만 올린다."""
    return (await _one(conn, "update calls set state_version = state_version + 1 where call_id = %s returning state_version", (call_id,))).state_version


async def record(conn: AsyncConnection, proposal_id: str, call_id: str, kind: str, actor: str, version: int, reason: str | None = None,
                 is_done: bool = False) -> None:
    await conn.execute(
        "insert into dispatch_events (proposal_id, call_id, kind, actor, version, reason, created_at, notified_at)"
        " values (%s, %s, %s, %s, %s, %s, clock_timestamp(), case when %s::boolean then clock_timestamp() end)",
        (proposal_id, call_id, kind, actor, version, reason, is_done))


async def has_handoff(conn: AsyncConnection, proposal_id: str, version: int | None = None) -> bool:
    """아직 끝나지 않은 기사 찾기가 있는지. version을 주면 그 version의 것만 본다. 잠그지 않으므로 제안부터 잠근 뒤 lock_handoffs로 다시 확인한다."""
    return await _one(conn, "select 1 as found from dispatch_events where proposal_id = %s and kind = %s and notified_at is null"
                            " and (%s::int is null or version = %s::int) limit 1", (proposal_id, DRIVER_SEARCH, version, version)) is not None


async def waiting_handoffs(conn: AsyncConnection) -> list[str]:
    """끝나지 않은 기사 찾기가 있는 제안을 오래 기다린 순으로 한 번씩. 잠그지 않는다."""
    rows = await _all(conn, "select proposal_id from dispatch_events where kind = %s and notified_at is null"
                            " group by proposal_id order by min(created_at), proposal_id", (DRIVER_SEARCH,))
    return [row.proposal_id for row in rows]


async def set_lock_timeout(conn: AsyncConnection, value: str) -> str:
    """이 트랜잭션에서만 잠금을 기다릴 시간을 바꾸고 전의 값을 준다. 저장점이 되돌아가면 함께 되돌아간다."""
    before = (await _one(conn, "select current_setting('lock_timeout') as value")).value
    await conn.execute("select set_config('lock_timeout', %s, true)", (value,))
    return before


async def lock_handoffs(conn: AsyncConnection, proposal_id: str) -> list[Any]:
    """이 제안의 끝나지 않은 기사 찾기를 ID 순으로 모두 잠근다. 옛 version의 것도 준다. 제안부터 잠근 뒤에 부른다.

    같은 version의 일은 함께 끝나야 하므로, 하나라도 남이 쥐고 있으면 그 version의 것은 하나도 주지 않는다.
    """
    found = await _all(conn, "select dispatch_event_id, version from dispatch_events where proposal_id = %s and kind = %s and notified_at is null"
                             " order by dispatch_event_id", (proposal_id, DRIVER_SEARCH))
    locked = [row for row in found if await lock_handoff(conn, row.dispatch_event_id)]
    missed = {row.version for row in found if row not in locked}
    return [row for row in locked if row.version not in missed]


async def lock_handoff(conn: AsyncConnection, dispatch_event_id: str) -> bool:
    """기사 찾기 하나를 기다리지 않고 잠근다. 남이 쥐고 있거나 이미 끝났으면 False."""
    return await _one(conn, "select 1 as locked from dispatch_events where dispatch_event_id = %s and notified_at is null for update skip locked",
                      (dispatch_event_id,)) is not None


async def complete_handoff(conn: AsyncConnection, dispatch_event_id: str) -> None:
    await conn.execute("update dispatch_events set notified_at = clock_timestamp() where dispatch_event_id = %s and notified_at is null",
                       (dispatch_event_id,))


async def read_call(conn: AsyncConnection, call_id: str, member_id: str) -> Any | None:
    """is_representative가 None이면 이 호출의 일행이 아니다.

    is_sole_representative는 수락한 대표가 이 사람 하나뿐인지다. 조건을 바꿀 권한은 이것으로 보고, is_representative는 역할을 보여 줄 때만 쓴다.
    """
    return await _one(
        conn, f"select c.call_id, c.party_id, c.status, c.mode, c.state_version, c.requested_at, {WAIT_LIMIT_AT} as wait_limit_at,"
              " k.taxi_type, k.headcount, k.gender_rule, k.max_size, k.walk_limit, k.wait_limit, k.detour_limit, clock_timestamp() as now,"
              " m.role = 'REPRESENTATIVE' as is_representative,"
              " coalesce(m.role = 'REPRESENTATIVE', false) and (select count(*) from party_members x where x.party_id = c.party_id"
              " and x.role = 'REPRESENTATIVE' and x.invite_status = 'ACCEPTED') = 1 as is_sole_representative,"
              " (select bool_and(x.mixed_consent_at is not null) from party_members x where x.party_id = c.party_id and x.invite_status = 'ACCEPTED')"
              " as is_mixed_agreed"
              " from calls c left join call_conditions k using (call_id)"
              " left join party_members m on m.party_id = c.party_id and m.member_id = %s and m.invite_status = 'ACCEPTED' where c.call_id = %s",
        (member_id, call_id))


async def latest_proposal(conn: AsyncConnection, call_id: str, member_id: str) -> Any | None:
    """호출을 쥔 제안. 없으면 확정된 제안, 그다음은 가장 늦게 끝난 제안. 상대를 찾는 호출에는 끝난 제안만 준다.

    is_visible이 False면 확보한 뒤 자리에 들어온 회원이라 이 제안의 내용을 볼 수 없다.
    호출을 쥐지 않은 채 끝나지 않은 옛 제안을 진행 중인 것으로 보여 주지 않는다.
    끝난 시각은 HOLD_RELEASE 기록으로 본다. 예정 마감은 먼저 거절된 제안이 더 늦을 수 있다. 그 기록이 없으면 제안의 마지막 기록,
    그것도 없으면 예정 마감을 쓴다.
    """
    return await _one(
        conn, f"select p.proposal_id, p.status, p.expires_at, p.close_reason, {DECISION} as decision, exists ({MEMBER} and {SAME_SEAT}) as is_visible"
              " from offer_parties o join proposals p on p.proposal_id = o.proposal_id join calls c on c.call_id = o.call_id"
              " left join lateral (select coalesce(max(e.created_at) filter (where e.kind = %(kind)s), max(e.created_at)) as ended_at"
              " from dispatch_events e where e.proposal_id = p.proposal_id and p.status = 'CLOSED') h on true"
              " where o.call_id = %(call)s and (c.status <> 'REQUESTED' or p.status = 'CLOSED')"
              " and (p.kind = 'INITIAL' or p.status = 'CONFIRMED')"
              f" order by case when {OWNED} then 0 when p.status = 'CONFIRMED' and c.status <> 'PROVISIONAL' then 1 when p.status = 'CLOSED' then 2 else 3 end,"
              f" {IN_USE} desc, coalesce(h.ended_at, p.expires_at) desc, p.proposal_id limit 1",
        {"kind": HOLD_RELEASE, "call": call_id, "member": member_id})


async def read_peers(conn: AsyncConnection, call_id: str) -> list[str]:
    """이 호출과 같은 매칭 작업에서 아직 답을 기다리는 다른 호출. 답을 이미 받은 작업이면 없다."""
    rows = await _all(
        conn, "select d.call_id from calls c join dispatch_jobs j on j.job_id = c.dispatch_job_id and j.result_body is null"
              " join calls d on d.dispatch_job_id = j.job_id and d.call_id <> c.call_id and d.status = 'REQUESTED'"
              " where c.call_id = %s order by d.call_id", (call_id,))
    return [row.call_id for row in rows]


async def release_peers(conn: AsyncConnection, call_ids: list[str]) -> None:
    """옛 조건으로 계산하는 작업을 기다리지 않고 새 작업에 들어갈 수 있게 한다. 동료의 조건은 그대로라 version과 state_version은 두고 알리지 않는다."""
    await conn.execute("update calls set dispatch_job_id = null, dispatch_generation = dispatch_generation + 1 where call_id = any(%s)", (call_ids,))


async def save_preferences(conn: AsyncConnection, call: Any, chosen: dict, wait_limit_at: datetime | None) -> int:
    """바뀐 조건을 저장하고 매칭 작업에서 뺀다. 옛 조건으로 낸 답이 늦게 와도 B가 작업 소유와 version으로 거른다."""
    await conn.execute(
        "update call_conditions set gender_rule = %(gender_rule)s, max_size = %(max_size)s, walk_limit = %(walk_limit)s,"
        " wait_limit = %(wait_limit)s, detour_limit = %(detour_limit)s where call_id = %(call_id)s", {**chosen, "call_id": call.call_id})
    changed = await _one(conn, "update calls set wait_limit_at = %s, version = version + 1, state_version = state_version + 1, dispatch_job_id = null,"
                               " dispatch_generation = dispatch_generation + 1 where call_id = %s returning state_version", (wait_limit_at, call.call_id))
    await conn.execute("insert into call_events (call_id, before_status, after_status, reason, actor) values (%s, %s, %s, 'PREFERENCES_CHANGED', 'CUSTOMER')",
                       (call.call_id, call.status, call.status))
    return changed.state_version


async def read_trip(conn: AsyncConnection, call_id: str) -> Any | None:
    return await _one(
        conn, "select t.trip_id, t.status, t.assigned_at, t.plate_shown, v.model, v.color, v.taxi_type, d.name as driver_name, q.pickup_at, q.entrance"
              " from trip_parties p join trips t using (trip_id) join shifts s using (shift_id) join vehicles v using (vehicle_id)"
              " join drivers d on d.driver_id = s.driver_id join proposals q on q.proposal_id = t.final_proposal_id"
              " where p.call_id = %s and p.left_at is null", (call_id,))
