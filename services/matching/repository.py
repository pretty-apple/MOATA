"""중형 동승 매칭의 SQL.

잠금 순서는 언제나 배차 공통 잠금(dispatch.repository.lock) → 제안 → 두 호출(call_id 순) → 두 일행의 구성원(party_id, participant_id 순)
→ 칸 점유 → 할 일(dispatch_events)이다. 하나라도 거꾸로 잡으면 서로 기다리다 멈춘다. 할 일을 꺼낼 때도 먼저 잠그지 않고 읽기만 한다.
"""
import math
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import namedtuple_row
from psycopg.types.json import Jsonb

from boarding.guide import WALK_METERS_PER_SECOND
from core.http import ApiError
from dispatch import search
from matching.engine import PickupOption, Request

# DRIVER_SEARCH는 notified_at이 비어 있으면 아직 끝나지 않은 일이다. HOLD_RELEASE는 이미 푼 기록이라 바로 채운다
DRIVER_SEARCH, HOLD_RELEASE = "DRIVER_SEARCH_REQUESTED", "HOLD_RELEASE_REQUESTED"
GENDER_RULES = {"SAME_GENDER": "SAME", "ANY": "ANY"}
ACTIVE = "('HELD', 'REP_PENDING', 'DRIVER_PENDING')"
WAIT_LIMIT_AT = "coalesce(c.wait_limit_at, c.requested_at + make_interval(mins => k.wait_limit))"
# 제안을 받은 대표가 지금도 그 일행의 대표일 때만 나온다 (c: calls, o: offer_parties)
CURRENT_REP = ("select m.member_id from party_members m where m.party_id = c.party_id and m.participant_id = o.rep_id"
               " and m.role = 'REPRESENTATIVE' and m.invite_status = 'ACCEPTED'")
# 제안의 지금 version에 한 응답만 인정한다 (p: proposals, o: offer_parties)
DECISION = ("case when exists (select 1 from dispatch_events e where e.proposal_id = o.proposal_id and e.call_id = o.call_id"
            " and e.kind::text = 'REP_' || o.decision::text and e.version = p.version) then o.decision end")
# 이 제안이 지금 쥔 호출과, 점유가 풀린 채 취소된 호출 (p: proposals, c: calls). 둘 다 아니면 다른 제안의 것이거나 이미 풀려난 호출이다
OWNED = "(c.status = 'PROVISIONAL' and c.active_proposal_id is not distinct from p.proposal_id)"
CANCELED = "(c.status = 'CANCELED' and c.active_proposal_id is null)"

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


async def open_calls(conn: AsyncConnection, job_id: str | None = None) -> list[str]:
    """B가 새로 짝지어도 된다고 한 호출. 묶어 둔 짝(kept)은 B만 다시 평가하므로 여기서 쓰지 않는다.

    B의 함수가 아직 없으면 대신 고르지 않고 사용할 수 없다고 알린다.
    """
    waiting_groups = getattr(search, "waiting_groups", None)
    if waiting_groups is None:
        raise dispatch_unavailable()
    return list((await waiting_groups(conn, job_id=job_id)).open)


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
              " where p.status = 'CLOSED' and p.close_reason in ('REP_REJECTED', 'REP_TIMEOUT')"
              " and a.call_id = any(%(calls)s) and b.call_id = any(%(calls)s)"
              " union select call_lo, call_hi from dispatch_exclusions where call_lo = any(%(calls)s) and call_hi = any(%(calls)s)", {"calls": call_ids})
    return sorted({(min(row), max(row)) for row in rows})  # 두 표의 정렬 기준이 달라도 같은 짝은 한 번만 준다


async def read_owners(conn: AsyncConnection, call_ids: list[str]) -> list[Any]:
    """호출을 지금 어느 매칭 작업이나 제안이 쥐고 있는지. 호출을 잠근 뒤에 읽는다."""
    return await _all(conn, "select call_id, status, dispatch_job_id, active_proposal_id, wait_limit_at from calls where call_id = any(%s) order by call_id",
                      (call_ids,))


async def lock_calls(conn: AsyncConnection, call_ids: Iterable[str]) -> None:
    """호출을 잠근 다음 그 일행의 구성원을 잠근다. 이 뒤에 읽은 대표와 참여 상태는 트랜잭션이 끝날 때까지 바뀌지 않는다.

    초대 중인 사람이 수락하는 것도 막아야 하므로 참여 상태를 가리지 않고 모두 잠근다.
    """
    ids = list(call_ids)
    await conn.execute("select 1 from calls where call_id = any(%s) order by call_id for update", (ids,))
    await conn.execute("select 1 from party_members where party_id in (select party_id from calls where call_id = any(%s))"
                       " order by party_id, participant_id for update", (ids,))


async def lock_proposal(conn: AsyncConnection, proposal_id: str, skip_locked: bool = False) -> bool:
    """제안, 두 호출, 두 일행의 구성원을 잠근다. 제안이 없거나, skip_locked인데 남이 쓰는 중이면 False.

    잠그면서 읽으면 기다리기 전의 시각으로 만료를 판단할 수 있다. 내용은 다 잠근 뒤에 따로 읽는다.
    """
    mode = "for update skip locked" if skip_locked else "for update"
    if not await _one(conn, f"select 1 as locked from proposals where proposal_id = %s {mode}", (proposal_id,)):
        return False
    offers = await _all(conn, "select call_id from offer_parties where proposal_id = %s", (proposal_id,))
    await lock_calls(conn, [o.call_id for o in offers])
    return True


async def read_proposal(conn: AsyncConnection, proposal_id: str) -> Any | None:
    """close_detail은 제안을 닫을 때 dispatch_events에 남긴 상세 사유다.

    held_until은 풀리지 않은 칸 예약이 끝나는(이미 지났으면 끝난) 시각이다. 예약이 없거나 풀렸으면 None이다.
    """
    return await _one(
        conn, "select p.proposal_id, p.version, p.status, p.pickup_at, p.expires_at, p.entrance, p.route_plan, p.close_reason,"
              " (select e.reason from dispatch_events e where e.proposal_id = p.proposal_id and e.kind = %s"
              " order by e.created_at desc limit 1) as close_detail,"
              " p.expires_at <= clock_timestamp() as is_expired, r.expires_at as held_until,"
              " coalesce(r.expires_at > clock_timestamp(), false) as is_hold_live"
              " from proposals p left join reservations r on r.proposal_id = p.proposal_id and r.status = 'HELD'"
              " where p.proposal_id = %s", (HOLD_RELEASE, proposal_id))


async def read_offers(conn: AsyncConnection, proposal_id: str, member_id: str | None = None) -> list[Any]:
    """rep_member_id가 None이면 제안을 받은 대표가 더는 대표가 아니다. decision은 지금 version에 한 응답만 나온다.

    is_owned는 이 제안이 호출을 쥐고 있는지, is_canceled는 점유가 풀린 채 취소됐는지다.
    """
    member = "select 1 from party_members m where m.party_id = c.party_id and m.member_id = %(member)s and m.invite_status = 'ACCEPTED'"
    return await _all(
        conn, "select o.offer_party_id, o.call_id, o.solo_est, o.pooled_est, o.cap, o.detour, o.replied_at, o.reply_receipt,"
              f" {DECISION} as decision, c.party_id, c.state_version, {OWNED} as is_owned, {CANCELED} as is_canceled, exists ({member}) as is_member,"
              " r.member_id as rep_member_id, coalesce(r.member_id = %(member)s, false) as is_representative"
              " from offer_parties o join proposals p on p.proposal_id = o.proposal_id join calls c on c.call_id = o.call_id"
              f" left join lateral ({CURRENT_REP}) r on true where o.proposal_id = %(proposal)s order by o.call_id",
        {"member": member_id, "proposal": proposal_id})


async def ended_proposals(conn: AsyncConnection, proposal_id: str | None, call_id: str | None, limit: int, is_live_included: bool = False) -> list[str]:
    """대표 응답을 기다리지만 시간이 지났거나, 호출이나 칸이나 한 일행의 줄을 잃었거나, 대표가 바뀐 제안. 전원이 동의했지만 B에 넘기기 전에 시간이 지났거나 취소된 제안도 준다.

    대표 응답을 기다려도 B의 단독 제안이거나 호출을 쥔 근거가 없는 옛 제안은 닫지 않으므로 여기서 뺀다. 넣으면 매번 limit을 차지한다.
    is_live_included면 두 호출을 쥐고 응답을 기다리는 멀쩡한 제안도 준다. B에 점유를 물어야 하는 단건 조회에서만 쓴다.
    """
    offers = "select 1 from offer_parties o join calls c on c.call_id = o.call_id where o.proposal_id = p.proposal_id"
    offer_count = "(select count(*) from offer_parties o where o.proposal_id = p.proposal_id)"
    was_held = "(p.route_plan ->> 'held_at' is not null and p.route_plan ->> 'respond_by' is not null)"
    # proposals._is_offer_lost와 같은 기준이다. 배열이 아닌 값의 길이를 재면 오류가 나므로 case로 순서를 지킨다
    parties = "(p.route_plan -> 'parties')::jsonb"
    offer_lost = (f"({offer_count} = 1 and {was_held}"
                  f" and case when jsonb_typeof({parties}) = 'array' then jsonb_array_length({parties}) = 2 else false end)")
    # proposals._is_ours와 같은 기준이다
    ours = (f"(({offer_count} = 2 or {offer_lost})"
            f" and (exists ({offers} and {OWNED}) or not exists ({offers} and not {CANCELED}) and {was_held}))")
    # proposals._is_hold_lost와 같은 기준이다
    held = ("exists (select 1 from reservations r where r.proposal_id = p.proposal_id and r.status = 'HELD'"
            " and r.expires_at >= least(p.expires_at, clock_timestamp()))")
    rows = await _all(
        conn, f"select p.proposal_id from proposals p where (p.status = 'REP_PENDING' and {ours} and (p.expires_at <= clock_timestamp()"
              f" or not {held} or {offer_lost} or exists ({offers} and (not {OWNED} or not exists ({CURRENT_REP}))) or %(live)s::boolean)"
              f" or p.status = 'DRIVER_PENDING' and (p.expires_at <= clock_timestamp() or exists ({offers} and {CANCELED}))"
              " and exists (select 1 from dispatch_events e"
              " where e.proposal_id = p.proposal_id and e.kind = %(kind)s and e.version = p.version and e.notified_at is null))"
              " and (%(proposal)s::text is null or p.proposal_id = %(proposal)s::text) and (%(call)s::text is null or exists"
              " (select 1 from offer_parties o where o.proposal_id = p.proposal_id and o.call_id = %(call)s::text))"
              " order by p.expires_at, p.proposal_id limit %(limit)s",
        {"kind": DRIVER_SEARCH, "proposal": proposal_id, "call": call_id, "limit": limit, "live": is_live_included})
    return [row.proposal_id for row in rows]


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
    """대표에게 준 응답 그대로. 다른 멱등 키로 같은 답을 다시 보내면 이것을 준다."""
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


async def has_handoff(conn: AsyncConnection, proposal_id: str) -> bool:
    """아직 끝나지 않은 기사 찾기가 있는지. 잠그지 않으므로 제안부터 잠근 뒤 lock_handoffs로 다시 확인한다."""
    return await _one(conn, "select 1 as found from dispatch_events where proposal_id = %s and kind = %s and notified_at is null limit 1",
                      (proposal_id, DRIVER_SEARCH)) is not None


async def lock_handoffs(conn: AsyncConnection, proposal_id: str) -> list[Any]:
    """이 제안의 끝나지 않은 기사 찾기를 모두 잠근다. 옛 version의 것도 준다. 제안부터 잠근 뒤에 부른다."""
    return await _all(conn, "select dispatch_event_id, version from dispatch_events where proposal_id = %s and kind = %s and notified_at is null"
                            " order by dispatch_event_id for update skip locked", (proposal_id, DRIVER_SEARCH))


async def complete_handoff(conn: AsyncConnection, dispatch_event_id: str) -> None:
    await conn.execute("update dispatch_events set notified_at = clock_timestamp() where dispatch_event_id = %s and notified_at is null",
                       (dispatch_event_id,))


async def read_call(conn: AsyncConnection, call_id: str, member_id: str) -> Any | None:
    """is_representative가 None이면 이 호출의 일행이 아니다."""
    return await _one(
        conn, f"select c.call_id, c.party_id, c.status, c.mode, c.state_version, c.requested_at, {WAIT_LIMIT_AT} as wait_limit_at,"
              " k.taxi_type, k.headcount, k.gender_rule, k.max_size, k.walk_limit, k.wait_limit, k.detour_limit, clock_timestamp() as now,"
              " m.role = 'REPRESENTATIVE' as is_representative,"
              " (select bool_and(x.mixed_consent_at is not null) from party_members x where x.party_id = c.party_id and x.invite_status = 'ACCEPTED')"
              " as is_mixed_agreed"
              " from calls c left join call_conditions k using (call_id)"
              " left join party_members m on m.party_id = c.party_id and m.member_id = %s and m.invite_status = 'ACCEPTED' where c.call_id = %s",
        (member_id, call_id))


async def latest_proposal(conn: AsyncConnection, call_id: str) -> Any | None:
    """호출을 쥔 제안. 없으면 확정된 제안, 그다음은 가장 늦게 끝난 제안. 상대를 찾는 호출에는 끝난 제안만 준다.

    호출을 쥐지 않은 채 끝나지 않은 옛 제안을 진행 중인 것으로 보여 주지 않는다.
    끝난 시각은 HOLD_RELEASE 기록으로 본다. 예정 마감은 먼저 거절된 제안이 더 늦을 수 있다. 그 기록이 없으면 제안의 마지막 기록,
    그것도 없으면 예정 마감을 쓴다.
    """
    return await _one(
        conn, f"select p.proposal_id, p.status, p.expires_at, p.close_reason, {DECISION} as decision from offer_parties o"
              " join proposals p on p.proposal_id = o.proposal_id join calls c on c.call_id = o.call_id"
              " left join lateral (select coalesce(max(e.created_at) filter (where e.kind = %s), max(e.created_at)) as ended_at"
              " from dispatch_events e where e.proposal_id = p.proposal_id and p.status = 'CLOSED') h on true"
              " where o.call_id = %s and (c.status <> 'REQUESTED' or p.status = 'CLOSED')"
              f" order by case when {OWNED} then 0 when p.status = 'CONFIRMED' and c.status <> 'PROVISIONAL' then 1 when p.status = 'CLOSED' then 2 else 3 end,"
              " coalesce(h.ended_at, p.expires_at) desc, p.proposal_id limit 1",
        (HOLD_RELEASE, call_id))


async def save_preferences(conn: AsyncConnection, call: Any, chosen: dict, wait_limit_at: datetime | None) -> int:
    await conn.execute(
        "update call_conditions set gender_rule = %(gender_rule)s, max_size = %(max_size)s, walk_limit = %(walk_limit)s,"
        " wait_limit = %(wait_limit)s, detour_limit = %(detour_limit)s where call_id = %(call_id)s", {**chosen, "call_id": call.call_id})
    changed = await _one(conn, "update calls set wait_limit_at = %s, version = version + 1, state_version = state_version + 1 where call_id = %s"
                               " returning state_version", (wait_limit_at, call.call_id))
    await conn.execute("insert into call_events (call_id, before_status, after_status, reason, actor) values (%s, %s, %s, 'PREFERENCES_CHANGED', 'CUSTOMER')",
                       (call.call_id, call.status, call.status))
    return changed.state_version


async def read_trip(conn: AsyncConnection, call_id: str) -> Any | None:
    return await _one(
        conn, "select t.trip_id, t.status, t.assigned_at, t.plate_shown, v.model, v.color, v.taxi_type, d.name as driver_name, q.pickup_at, q.entrance"
              " from trip_parties p join trips t using (trip_id) join shifts s using (shift_id) join vehicles v using (vehicle_id)"
              " join drivers d on d.driver_id = s.driver_id join proposals q on q.proposal_id = t.final_proposal_id"
              " where p.call_id = %s and p.left_at is null", (call_id,))
