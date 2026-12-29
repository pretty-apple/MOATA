"""중형 동승 매칭의 SQL.

잠금 순서는 배차(dispatch.repository)와 같다. 배차 공통 잠금 → 두 호출(call_id 순) → 일행 → 구성원(participant_id 순) → 회원 → 조건 → 제안과 응답 → 칸 점유 → 할 일(dispatch_events).
하나라도 거꾸로 잡으면 서로 기다리다 멈춘다. 할 일을 꺼낼 때도 먼저 잠그지 않고 읽기만 한다.
"""
import math
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import namedtuple_row
from psycopg.types.json import Jsonb

from boarding.guide import WALK_METERS_PER_SECOND
from dispatch.repository import CONTROL_ENDED, lock, try_lock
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

# 배차가 확보한 동승 제안 (p: proposals)
IS_LINKED = "exists (select 1 from dispatch_context x where x.proposal_id = p.proposal_id and x.rep_by is not null)"
# 호출이 아직 이 제안에 묶여 있는지. 배차가 확보하면 PROVISIONAL이 되고 active_proposal_id가 주인을 가리킨다 (p: proposals, c: calls)
IS_OPEN = (f"case when {IS_LINKED} then c.status = 'PROVISIONAL' and c.active_proposal_id is not distinct from p.proposal_id"
           " else c.status = 'REQUESTED' end")

# 배차가 확보한 뒤 달라진 것이 있는지. 조회할 때 전체를 잠그지 않으려고 먼저 고르기만 하고, 정말 닫을지는 잠근 뒤 is_held로 정한다.
# 호출과 일행, 대표의 영수증, 보여 준 대기·우회(dispatch.rules.offers_of)와 금액, 보여 준 경로, 예약, 승차 장소 순이다 (x: dispatch_context, r: reservations)
SAVED = "x.snapshot->'calls'->c.call_id"
# 진행 중에 남아 있을 수 있는 영수증은 수락뿐이다. 형식은 dispatch.rules.is_receipt와 같은 기준이다
RECEIPT_KEYS = "array['proposal_id', 'call_id', 'version', 'decision', 'replied_at', 'status', 'is_all_accepted', 'expires_at', 'close_reason']"


def _is_receipt_time(key: str) -> str:
    at = f"o.reply_receipt->'response'->>'{key}'"
    return f"{at} ~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}T([01][0-9]|2[0-3])(:[0-5][0-9]){{2}}Z$' and pg_input_is_valid({at}, 'timestamptz')"


# jsonb의 @>는 1과 1.0을 같게 본다. version은 글자로도 비교해 정수만 받는다
RECEIPT_OK = f"""case when jsonb_typeof(o.reply_receipt->'response') = 'object' then
                    o.reply_receipt @> jsonb_build_object('version', p.version, 'rep_id', o.rep_id, 'decision', o.decision::text, 'response',
                      jsonb_build_object('proposal_id', p.proposal_id, 'call_id', o.call_id, 'version', p.version, 'decision', o.decision::text, 'close_reason', null))
                    and o.reply_receipt->'response' ?& {RECEIPT_KEYS} and (o.reply_receipt->'response') - {RECEIPT_KEYS} = '{{}}'::jsonb
                    and o.reply_receipt->>'version' = p.version::text and o.reply_receipt->'response'->>'version' = p.version::text
                    and {_is_receipt_time('replied_at')} and {_is_receipt_time('expires_at')}
                    and (o.reply_receipt->'response' @> '{{"status": "REP_PENDING", "is_all_accepted": false}}'
                      or o.reply_receipt->'response' @> '{{"status": "DRIVER_PENDING", "is_all_accepted": true}}') end"""
IS_LOST = f"""
    exists (select 1 from offer_parties o join calls c on c.call_id = o.call_id join parties y on y.party_id = c.party_id
             where o.proposal_id = p.proposal_id and (not {IS_OPEN} or not exists ({CURRENT_REP})
               or c.version::text is distinct from {SAVED}->>'version' or c.policy_id::text is distinct from {SAVED}->>'policy_id'
               or y.route_version::text is distinct from {SAVED}->>'party_route_version'
               or (select jsonb_object_agg(m.participant_id, m.member_id) from party_members m
                    where m.party_id = c.party_id and m.invite_status = 'ACCEPTED') is distinct from {SAVED}->'members'
               or exists (select 1 from party_members m join members u on u.member_id = m.member_id
                           where m.party_id = c.party_id and m.invite_status = 'ACCEPTED' and (u.status <> 'ACTIVE' or not exists
                             (select 1 from dispatch_member_holds h where h.member_id = m.member_id and h.proposal_id = p.proposal_id and h.call_id = c.call_id)))
               or p.status = 'DRIVER_PENDING' and ({DECISION}) is distinct from 'ACCEPTED'
               or ({DECISION}) is not null and not coalesce(({RECEIPT_OK}), false)
               or c.requested_at is distinct from ({SAVED}->>'requested_at')::timestamptz
               or clock_timestamp() + make_interval(secs => ({SAVED}->>'walk_seconds')::int) > p.pickup_at
               or o.wait is distinct from trunc(extract(epoch from p.pickup_at - c.requested_at))
               or o.detour is distinct from (select max((t->>'detour_seconds')::numeric) from jsonb_array_elements(x.snapshot->'route_plan'->'passenger_times') t
                                              where {SAVED}->'participants' ? (t->>'participant_id'))
               or not coalesce(x.snapshot->'quote'->'parties' @> jsonb_build_array(jsonb_build_object('call_id', o.call_id,
                    'solo_estimate_krw', o.solo_est, 'pooled_estimate_krw', o.pooled_est, 'offered_cap_krw', o.cap)), false)))
    or not coalesce(p.route_plan @> case when jsonb_typeof(x.snapshot->'shown') = 'object' then (x.snapshot->'shown') - 'pickup_at' end, false)
    or p.pickup_at is distinct from (x.snapshot->'route_plan'->>'pickup_at')::timestamptz
    or r.bay_id is distinct from x.snapshot->>'bay_id' or r.seat_count::text is distinct from x.snapshot->>'seat_count'
    or r.start_at is distinct from p.pickup_at or r.end_at is distinct from p.pickup_at + make_interval(secs => (x.snapshot->>'stop_seconds')::int)
    or r.status is distinct from 'HELD' or r.seat_count <> (select count(*) from dispatch_member_holds h where h.proposal_id = p.proposal_id)
    or not exists (select 1 from zones z join dispatch_pickup_policy d on d.zone_id = z.zone_id join bays b on b.zone_id = z.zone_id
                    where z.zone_id = x.zone_id and b.bay_id = r.bay_id and z.status = 'OPEN' and b.status = 'OPEN'
                      and d.revision::text = x.snapshot->>'policy_revision')
    or exists (select 1 from zone_controls k where k.zone_id = x.zone_id
                and k.status::text not in ({', '.join(f"'{s}'" for s in CONTROL_ENDED)}) and (k.ends_at is null or k.ends_at > clock_timestamp())
                and (k.starts_at <= clock_timestamp() or tstzrange(k.starts_at, k.ends_at) && tstzrange(r.start_at, r.end_at)))"""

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


async def load_requests(conn: AsyncConnection, call_ids: list[str] | None = None, uses_policy: bool = False) -> tuple[list[Request], Points]:
    """지금 상대를 찾는 중형 외부 동승 호출. DB의 분 단위 한도를 초로 바꾼다. Points는 승차·하차 지점의 위도와 경도다.

    승차 지점은 구역 ID로 적는다. uses_policy면 배차 정책이 정한 실제 지점 ID로 적고, 정책이 없는 구역은 뺀다.
    """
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
              select jsonb_agg(jsonb_build_array(point_id, st_y(location::geometry), st_x(location::geometry), st_distance(location, c.origin))
                               order by zone_id) as zones
              from (select zone_id, location, status, case when %(uses_policy)s then
                      (select d.pickup_point_id from dispatch_pickup_policy d where d.zone_id = zones.zone_id) else zone_id end as point_id from zones) s
              where status = 'OPEN' and point_id is not null and (k.zone_id is null or zone_id = k.zone_id)
                and st_dwithin(location, c.origin, k.walk_limit * 60 * {WALK_METERS_PER_SECOND})) z on true
            where c.status = 'REQUESTED' and c.mode = 'EXTERNAL_POOL' and c.scheduled_at is null and k.taxi_type = 'MEDIUM'
              and m.representative_id is not null
              and num_nulls(k.gender_rule, k.max_size, k.walk_limit, k.wait_limit, k.detour_limit) = 0
              and (%(calls)s::text[] is null or c.call_id = any(%(calls)s::text[]))
              and not exists (select 1 from offer_parties o join proposals p using (proposal_id)
                              where o.call_id = c.call_id and p.status in {ACTIVE})
            order by c.requested_at, c.call_id""", {"calls": call_ids, "uses_policy": uses_policy})
    requests, points = [], {}
    for row in rows:
        dropoffs = [(f"{lat:.6f},{lng:.6f}", (lat, lng)) for lat, lng in row.dropoffs or []]
        zones = row.zones or []
        points.update(dropoffs)
        points.update({zone_id: (lat, lng) for zone_id, lat, lng, _ in zones})
        requests.append(Request(
            call_id=row.call_id, party_id=row.party_id, representative_id=row.representative_id, version=row.version,
            headcount=row.headcount, gender=row.genders[0] if len(row.genders) == 1 and row.genders[0] else "MIXED",
            gender_rule=GENDER_RULES[row.gender_rule], taxi_type=row.taxi_type, pool_consent=row.pool_consent, eligible=row.eligible,
            member_ids=tuple(row.member_ids), max_size=row.max_size,
            walk_limit_seconds=row.walk_limit * 60, wait_limit_seconds=row.wait_limit * 60, detour_limit_seconds=row.detour_limit * 60,
            requested_at=row.requested_at, ready_at=row.ready_at, wait_limit_at=row.wait_limit_at,
            pickups=tuple(PickupOption(pickup_point_id=zone_id, walk_seconds=math.ceil(meters / WALK_METERS_PER_SECOND))
                          for zone_id, _, _, meters in zones),
            dropoffs=tuple(name for name, _ in dropoffs)))
    return requests, points


async def excluded_pairs(conn: AsyncConnection, call_ids: list[str]) -> list[tuple[str, str]]:
    """대표가 거절했거나 답하지 않아 닫힌 짝. 다시 제안하지 않는다."""
    rows = await _all(
        conn, "select distinct a.call_id as one, b.call_id as other from proposals p join offer_parties a on a.proposal_id = p.proposal_id"
              " join offer_parties b on b.proposal_id = p.proposal_id and a.call_id < b.call_id"
              " where p.status = 'CLOSED' and p.kind = 'INITIAL' and p.close_reason in ('REP_REJECTED', 'REP_TIMEOUT') and a.call_id = any(%s) and b.call_id = any(%s)",
        (call_ids, call_ids))
    return [(row.one, row.other) for row in rows]


async def lock_calls(conn: AsyncConnection, call_ids: Iterable[str], skip_locked: bool = False) -> bool:
    """호출, 일행, 구성원, 회원, 조건 순으로 잠근다. 이 뒤에 읽은 대표와 참여 상태는 트랜잭션이 끝날 때까지 바뀌지 않는다. 배차 공통 잠금을 먼저 얻고 부른다.

    초대 중인 사람이 수락하는 것도 막아야 하므로 구성원은 참여 상태를 가리지 않고 모두 잠근다. skip_locked인데 남이 쓰는 줄이 있으면 False.
    회원과 조건은 dispatch.repository.load_calls도 잠근다. 제안을 잠근 뒤에 처음 잠그면 순서가 뒤집히므로 여기서 먼저 잠근다.
    """
    ids, in_party = list(call_ids), "party_id in (select party_id from calls where call_id = any(%s))"
    for table, key, where, mode in (
            ("calls", "call_id", "call_id = any(%s)", "update"), ("parties", "party_id", in_party, "update"), ("party_members", "participant_id", in_party, "update"),
            ("members", "member_id", f"member_id in (select member_id from party_members where {in_party} and invite_status = 'ACCEPTED')", "share"),
            ("call_conditions", "call_id", "call_id = any(%s)", "share")):
        locked = await _all(conn, f"select 1 as locked from {table} where {where} order by {key} for {mode}{' skip locked' if skip_locked else ''}", (ids,))
        if skip_locked and len(locked) != (await _one(conn, f"select count(*) as total from {table} where {where}", (ids,))).total:
            return False
    return True


async def lock_proposal(conn: AsyncConnection, proposal_id: str, skip_locked: bool = False) -> bool:
    """배차 공통 잠금을 얻고 두 호출, 두 일행의 구성원, 제안을 잠근다. 제안이 없거나, skip_locked인데 남이 쓰는 중이면 False.

    잠그면서 읽으면 기다리기 전의 시각으로 만료를 판단할 수 있다. 내용은 다 잠근 뒤에 따로 읽는다.
    """
    if not skip_locked:
        await lock(conn)
    elif not await try_lock(conn):
        return False
    offers = "select call_id from offer_parties where proposal_id = %s order by call_id"
    ids = [o.call_id for o in await _all(conn, offers, (proposal_id,))]
    if not await lock_calls(conn, ids, skip_locked):
        return False
    mode = "for update skip locked" if skip_locked else "for update"
    if not await _one(conn, f"select 1 as locked from proposals where proposal_id = %s {mode}", (proposal_id,)):
        return False
    return ids == [o.call_id for o in await _all(conn, f"{offers} {mode}", (proposal_id,))]


async def follow_hold(conn: AsyncConnection, proposal_id: str) -> None:
    """배차가 확보 마감을 앞당겼으면 제안의 마감과 화면에 보이는 사본도 줄인다. 늘리지 않고, 기사에게 넘긴 제안은 배차가 맞춘다."""
    await conn.execute(
        "update proposals p set expires_at = least(p.expires_at, h.until), route_plan = p.route_plan || jsonb_build_object('total_expires_at', h.total)"
        " from (select proposal_id, r.expires_at as total, case when q.status = 'REP_PENDING' then x.rep_by else r.expires_at end as until"
        "         from proposals q join dispatch_context x using (proposal_id) join reservations r using (proposal_id)"
        "        where x.rep_by is not null and r.status = 'HELD') h"
        f" where p.proposal_id = %s and h.proposal_id = p.proposal_id and p.status in {ACTIVE}"
        " and (p.status = 'REP_PENDING' or exists (select 1 from dispatch_events e where e.proposal_id = p.proposal_id and e.kind = %s"
        " and e.version = p.version and e.notified_at is null))"
        " and (p.expires_at > h.until or (p.route_plan->>'total_expires_at')::timestamptz > h.total)", (proposal_id, DRIVER_SEARCH))


async def read_proposal(conn: AsyncConnection, proposal_id: str) -> Any | None:
    """close_detail은 제안을 닫을 때 dispatch_events에 남긴 상세 사유다. 배차가 확보한 동승 제안에만 rep_by(대표 마감)와 hold_until(전체 마감)이 있다.

    배차가 확보했는지는 rep_by로 가린다. 예약이 사라지면 hold_until은 비지만 rep_by는 남는다.
    leave_by는 가장 오래 걷는 일행이 늦어도 출발해야 하는 시각이다. 다른 마감과 달리 딱 그 시각까지는 된다.
    """
    return await _one(
        conn, "select p.proposal_id, p.version, p.status, p.pickup_at, p.expires_at, p.entrance, p.route_plan, p.close_reason,"
              " (select e.reason from dispatch_events e where e.proposal_id = p.proposal_id and e.kind = %s"
              " order by e.created_at desc limit 1) as close_detail,"
              " p.expires_at <= clock_timestamp() as is_expired, x.rep_by, r.expires_at as hold_until,"
              " p.pickup_at - make_interval(secs => (select max((e.value->>'walk_seconds')::int) from jsonb_each(x.snapshot->'calls') e)) as leave_by"
              " from proposals p"
              " left join dispatch_context x on x.proposal_id = p.proposal_id and x.rep_by is not null"
              " left join reservations r on r.proposal_id = x.proposal_id where p.proposal_id = %s and p.kind = 'INITIAL'", (HOLD_RELEASE, proposal_id))


async def read_offers(conn: AsyncConnection, proposal_id: str, member_id: str | None = None) -> list[Any]:
    """rep_member_id가 None이면 제안을 받은 대표가 더는 대표가 아니다. decision은 지금 version에 한 응답만 나온다.

    held_member_id는 배차가 확보할 때 그 대표 자리에 있던 회원이다. 자리(rep_id)는 그대로인데 회원만 바뀐 것을 가린다.
    """
    member = "select 1 from party_members m where m.party_id = c.party_id and m.member_id = %(member)s and m.invite_status = 'ACCEPTED'"
    return await _all(
        conn, "select o.offer_party_id, o.call_id, o.solo_est, o.pooled_est, o.cap, o.detour, o.wait, o.replied_at, o.rep_id, o.reply_receipt,"
              f" {DECISION} as decision, c.party_id, c.status as call_status, {IS_OPEN} as is_open, c.state_version, exists ({member}) as is_member,"
              " x.member_id as held_member_id, r.member_id as rep_member_id, coalesce(r.member_id = %(member)s, false) as is_representative"
              " from offer_parties o join proposals p on p.proposal_id = o.proposal_id join calls c on c.call_id = o.call_id"
              " left join lateral (select d.snapshot->'calls'->o.call_id->'members'->>o.rep_id as member_id"
              " from dispatch_context d where d.proposal_id = p.proposal_id) x on true"
              f" left join lateral ({CURRENT_REP}) r on true where o.proposal_id = %(proposal)s order by o.call_id",
        {"member": member_id, "proposal": proposal_id})


async def ended_proposals(conn: AsyncConnection, proposal_id: str | None, call_id: str | None, limit: int) -> list[str]:
    """대표 응답을 기다리지만 시간이 지났거나, 호출이 끝났거나, 대표가 바뀐 제안. 전원이 동의했지만 B에 넘기지 못한 채 시간이 지난 제안도 준다.

    확보한 뒤 호출·일행·예약·장소가 달라졌거나 한도가 앞당겨진 제안도 준다. 아직 지나지 않았으면 닫지 않고 마감만 줄인다.
    """
    rows = await _all(
        conn, "select p.proposal_id from proposals p left join dispatch_context x on x.proposal_id = p.proposal_id and x.rep_by is not null"
              " left join reservations r on r.proposal_id = x.proposal_id"
              " where (p.status = 'REP_PENDING' or p.status = 'DRIVER_PENDING' and exists (select 1 from dispatch_events e"
              " where e.proposal_id = p.proposal_id and e.kind = %(kind)s and e.version = p.version and e.notified_at is null))"
              " and (p.expires_at <= clock_timestamp() or p.status = 'REP_PENDING' and exists"
              " (select 1 from offer_parties o join calls c on c.call_id = o.call_id where o.proposal_id = p.proposal_id"
              f" and (not {IS_OPEN} or not exists ({CURRENT_REP})))"
              f" or x.proposal_id is not null and ({IS_LOST})"
              " or least(x.secure_by, x.quote_until, p.pickup_at, (select min(coalesce(c.wait_limit_at, '-infinity'))"
              " from offer_parties o join calls c on c.call_id = o.call_id where o.proposal_id = p.proposal_id)) < r.expires_at)"
              " and (%(proposal)s::text is null or p.proposal_id = %(proposal)s::text) and (%(call)s::text is null or exists"
              " (select 1 from offer_parties o where o.proposal_id = p.proposal_id and o.call_id = %(call)s::text))"
              " order by p.expires_at, p.proposal_id limit %(limit)s",
        {"kind": DRIVER_SEARCH, "proposal": proposal_id, "call": call_id, "limit": limit})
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


async def peek_handoff(conn: AsyncConnection, seen: list[str], proposal_id: str | None = None) -> Any | None:
    """seen에 없는 가장 오래된 기사 찾기. 잠그지 않으므로 제안부터 잠근 뒤 lock_handoff로 다시 확인한다."""
    return await _one(
        conn, "select dispatch_event_id, proposal_id, version from dispatch_events where kind = %(kind)s and notified_at is null"
              " and (%(proposal)s::text is null or proposal_id = %(proposal)s::text) and dispatch_event_id::text <> all(%(seen)s::text[])"
              " order by created_at, dispatch_event_id limit 1", {"kind": DRIVER_SEARCH, "proposal": proposal_id, "seen": seen})


async def lock_handoff(conn: AsyncConnection, dispatch_event_id: str) -> bool:
    """남이 이미 끝냈거나 처리하는 중이면 False."""
    return await _one(conn, "select 1 as locked from dispatch_events where dispatch_event_id = %s and notified_at is null for update skip locked",
                      (dispatch_event_id,)) is not None


async def lock_unsent_handoff(conn: AsyncConnection, proposal_id: str, version: int) -> Any | None:
    """제안의 이 version을 아직 B에 넘기지 않았으면 그 일을 잠그고 ID를 준다. 제안부터 잠근 뒤에 부른다."""
    row = await _one(conn, "select dispatch_event_id from dispatch_events where proposal_id = %s and kind = %s and version = %s"
                           " and notified_at is null for update skip locked", (proposal_id, DRIVER_SEARCH, version))
    return row and row.dispatch_event_id


async def complete_handoff(conn: AsyncConnection, dispatch_event_id: str) -> None:
    await conn.execute("update dispatch_events set notified_at = clock_timestamp() where dispatch_event_id = %s and notified_at is null",
                       (dispatch_event_id,))


async def read_call(conn: AsyncConnection, call_id: str, member_id: str) -> Any | None:
    """is_representative가 None이면 이 호출의 일행이 아니다. 대표가 여럿으로 어긋나 있으면 아무도 is_sole_representative가 아니다."""
    return await _one(
        conn, f"select c.call_id, c.party_id, c.status, c.mode, c.state_version, c.requested_at, {WAIT_LIMIT_AT} as wait_limit_at,"
              " k.taxi_type, k.headcount, k.gender_rule, k.max_size, k.walk_limit, k.wait_limit, k.detour_limit, clock_timestamp() as now,"
              " m.role = 'REPRESENTATIVE' as is_representative,"
              " m.role = 'REPRESENTATIVE' and (select count(*) from party_members r where r.party_id = c.party_id"
              "   and r.role = 'REPRESENTATIVE' and r.invite_status = 'ACCEPTED') = 1 as is_sole_representative,"
              " (select bool_and(x.mixed_consent_at is not null) from party_members x where x.party_id = c.party_id and x.invite_status = 'ACCEPTED')"
              " as is_mixed_agreed"
              " from calls c left join call_conditions k using (call_id)"
              " left join party_members m on m.party_id = c.party_id and m.member_id = %s and m.invite_status = 'ACCEPTED' where c.call_id = %s",
        (member_id, call_id))


async def latest_proposal(conn: AsyncConnection, call_id: str) -> Any | None:
    """진행 중인 제안. 없으면 가장 늦게 끝난 제안.

    끝난 시각은 HOLD_RELEASE 기록으로 본다. 예정 마감은 먼저 거절된 제안이 더 늦을 수 있다. 그 기록이 없으면 제안의 마지막 기록,
    그것도 없으면 예정 마감을 쓴다. 한 호출의 제안은 겹치지 않으므로 마지막 기록으로도 순서가 맞는다.
    """
    return await _one(
        conn, f"select p.proposal_id, p.status, p.expires_at, p.close_reason, {DECISION} as decision from offer_parties o join proposals p using (proposal_id)"
              " left join lateral (select coalesce(max(e.created_at) filter (where e.kind = %s), max(e.created_at)) as ended_at"
              " from dispatch_events e where e.proposal_id = p.proposal_id and p.status = 'CLOSED') h on true"
              " where o.call_id = %s and (p.kind = 'INITIAL' or p.status = 'CONFIRMED') order by (p.status = 'CLOSED'), coalesce(h.ended_at, p.expires_at) desc, p.proposal_id limit 1",
        (HOLD_RELEASE, call_id))


async def save_preferences(conn: AsyncConnection, call: Any, chosen: dict, wait_limit_at: datetime | None) -> int:
    """새 state_version을 준다. 예전 조건으로 계산하던 매칭 작업은 더 쓰지 않는다."""
    await conn.execute(
        "update call_conditions set gender_rule = %(gender_rule)s, max_size = %(max_size)s, walk_limit = %(walk_limit)s,"
        " wait_limit = %(wait_limit)s, detour_limit = %(detour_limit)s where call_id = %(call_id)s", {**chosen, "call_id": call.call_id})
    changed = await _one(conn, "update calls set wait_limit_at = %s, version = version + 1, state_version = state_version + 1,"
                               " dispatch_job_id = null, dispatch_generation = dispatch_generation + 1 where call_id = %s returning state_version", (wait_limit_at, call.call_id))
    await conn.execute("insert into call_events (call_id, before_status, after_status, reason, actor) values (%s, %s, %s, 'PREFERENCES_CHANGED', 'CUSTOMER')",
                       (call.call_id, call.status, call.status))
    return changed.state_version


async def read_trip(conn: AsyncConnection, call_id: str) -> Any | None:
    return await _one(
        conn, "select t.trip_id, t.status, t.assigned_at, t.plate_shown, v.model, v.color, v.taxi_type, d.name as driver_name, q.pickup_at, q.entrance"
              " from trip_parties p join trips t using (trip_id) join shifts s using (shift_id) join vehicles v using (vehicle_id)"
              " join drivers d on d.driver_id = s.driver_id join proposals q on q.proposal_id = t.final_proposal_id"
              " where p.call_id = %s and p.left_at is null", (call_id,))
