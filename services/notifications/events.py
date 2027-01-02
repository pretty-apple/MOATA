import logging

import psycopg
from psycopg import AsyncConnection

log = logging.getLogger("uvicorn.error")

CASE_TITLE = "문의에 답변이 등록됐어요"
# 알림·보충·푸시·실시간 모두 같은 답변 ID와 문의로 회원을 확인한다. 발행 중에는 published_at이 아직 없다.
CASE_EVENTS = """
    select o.outbox_id, o.event_id, o.published_at, r.reply_id, c.case_id, c.member_id
      from outbox o
      join replies r on r.reply_id = o.dedupe_key and r.case_id = o.entity_key
      join cases c on c.case_id = r.case_id
     where o.entity_kind = 'CASE' and o.event_type = 'case.replied' and o.payload = '{}'::jsonb
       and o.state_version is null and o.event_id <> '' and c.member_id is not null
       and r.status = 'SENT' and r.sent_at is not null"""
CASE_NOTICES = f"""
    with recipients as (
      select e.outbox_id, e.member_id, e.case_id, e.reply_id || ':' || e.member_id as recipient_key,
             case when e.published_at is null then coalesce((m.notification_settings ->> 'is_case_result_enabled')::boolean, true)
                  else false end as push
        from ({CASE_EVENTS}) e join members m using (member_id)
       where e.outbox_id = any(%s) and (e.published_at is not null) = %s
         and not exists (select 1 from notices n where n.recipient_dedupe_key = e.reply_id || ':' || e.member_id)
         and not exists (select 1 from notices n where n.member_id = e.member_id and n.outbox_id = e.outbox_id)
       for key share of m skip locked)
    insert into notices (outbox_id, member_id, category, title, target_type, target_id, channel, result, recipient_dedupe_key)
    select outbox_id, member_id, 'CASE', %s, 'CASE', case_id, case when push then 'PUSH' else 'APP' end,
           case when push then 'PENDING' else 'SENT' end, recipient_key
      from recipients
    on conflict (recipient_dedupe_key) do nothing"""


async def repair_case_notices(conn: AsyncConnection, after: int, limit: int) -> int:
    """발행을 다시 하지 않고 한 구간만 검사한다. 끝까지 가면 늦게 커밋된 행도 다음 순회에서 본다."""
    async with conn.transaction():
        await conn.execute("set local lock_timeout = '50ms'")
        await conn.execute("set local statement_timeout = '3s'")
        rows = await (await conn.execute(
            "select outbox_id, entity_kind = 'CASE' and event_type = 'case.replied' and published_at is not null"
            " from outbox where outbox_id > %s order by outbox_id limit %s", (after, limit))).fetchall()
        ids = [oid for oid, published in rows if published]
        if ids:
            await _repair_missing(conn, ids)
        # 잠김·오류로 건너뛴 건은 다음 순회에서 본다. 커서는 검사한 구간을 기준으로 옮긴다.
        return rows[-1][0] if len(rows) == limit else 0


async def _repair_missing(conn: AsyncConnection, ids: list[int]) -> None:
    # 평소에는 한 번에 처리하고, 고유 키 경합 등으로 실패한 경우에만 보충 작업 안에서 격리한다.
    try:
        async with conn.transaction():
            await conn.execute(CASE_NOTICES, (ids, True, CASE_TITLE))
    except psycopg.Error as exc:
        if conn.closed:
            raise
        if len(ids) == 1:
            log.warning("문의 앱 알림 보충 보류: outbox %s (%s)", ids[0], type(exc).__name__)
            return
        for oid in ids:
            await _repair_missing(conn, [oid])


FOUND = "함께 탈 일행을 찾았어요"
TITLES = [
    ("CALL", "proposal.created", "DISPATCH", FOUND, f"{FOUND}. 시간 안에 답해 주세요"),
    ("CALL", "proposal.updated", "DISPATCH", "이번 조합이 무산됐어요", None),
    ("CALL", "dispatch.assigned", "DISPATCH", "택시가 배정됐어요", None),
    ("CALL", "call.unmatched", "DISPATCH", "택시를 찾지 못했어요", None),
    ("CALL", "driver.arrived", "DISPATCH", "기사님이 승차 지점에 도착했어요", None),
    ("CALL", "pickup.change_proposed", "DISPATCH", "승차장이 통제됐어요. 새 승차장을 확인해 주세요", None),
    ("CALL", "pickup.changed", "DISPATCH", "승차장이 바뀌었어요. 새 승차장을 확인해 주세요", None),
    ("CALL", "message.received", "DISPATCH", "기사님이 메시지를 보냈어요", None),
    ("CALL", "trip.interrupted", "TRIP", "운행이 중단됐어요", None),
    ("INVITATION", "invitation.created", "INVITATION", "함께 타자는 초대가 왔어요. 확인하고 답해 주세요", None),
    ("SHARE", "settlement.finalized", "PAYMENT", "이용 요금이 확정됐어요", None),
    ("SHIFT", "dispatch.requested", "DISPATCH", "새 배차 요청이 왔어요. 시간 안에 답해 주세요", None),
    ("SHIFT", "pickup.change_proposed", "DISPATCH", "승차장이 통제됐어요. 새 승차장에 답해 주세요", None),
    ("SHIFT", "pickup.changed", "DISPATCH", "승차장이 바뀌었어요. 새 승차장으로 가 주세요", None),
    ("SHIFT", "dispatch.assigned", "DISPATCH", "배차가 확정됐어요", None),
    ("SHIFT", "zone.recommended", "DISPATCH", "추천 승차장이 있어요. 30초 안에 답해 주세요", None),
]
COLUMNS = [*map(list, zip(*TITLES))]
HOURLY_INVITE_PUSHES, HOURLY_PUSHES_TO_ONE = 10, 3
INSERT = f"""
    with found as (
      select o.outbox_id, o.dedupe_key, o.entity_kind, o.event_type, o.payload, o.entity_key, t.category, t.title, t.rep_title
        from outbox o join unnest(%s::text[], %s::text[], %s::text[], %s::text[], %s::text[]) t (entity_kind, event_type, category, title, rep_title)
        using (entity_kind, event_type) where o.outbox_id = any(%s)),
    receivers as (
      select f.outbox_id, f.dedupe_key, m.member_id, null as driver_id, f.category,
             case when m.role = 'REPRESENTATIVE' then coalesce(f.rep_title, f.title) else f.title end as title, 'CALL' as target_type, c.call_id as target_id,
             f.category <> 'DISPATCH' or coalesce((u.notification_settings ->> 'is_dispatch_enabled')::boolean, true) as is_pushed
        from found f join calls c on f.entity_kind = 'CALL' and c.call_id = f.entity_key
        join party_members m on m.party_id = c.party_id and m.invite_status = 'ACCEPTED' join members u on u.member_id = m.member_id
       where case f.event_type
             when 'proposal.created' then exists (select 1 from proposals p where p.proposal_id = f.payload->>'proposal_id'
                                                     and p.status = 'REP_PENDING' and p.expires_at > clock_timestamp())
             when 'proposal.updated' then f.payload->>'status' = 'CLOSED' and c.status <> 'CANCELED'
             when 'pickup.change_proposed' then exists (select 1 from proposals p where p.proposal_id = f.payload->>'proposal_id'
                                                           and p.status = 'HELD' and p.expires_at > clock_timestamp())
             when 'trip.interrupted' then f.payload->'participant_ids' ? m.participant_id
             when 'message.received' then not f.payload ? 'kind'
             else true end
      union all
      select f.outbox_id, f.dedupe_key, null, s.driver_id, f.category, f.title, null, null,
             f.event_type <> 'zone.recommended' or d.is_dispatch_notification_enabled
        from found f join shifts s on f.entity_kind = 'SHIFT' and s.shift_id = f.entity_key join drivers d on d.driver_id = s.driver_id
       where case f.event_type
             when 'pickup.change_proposed' then exists (select 1 from proposals p where p.proposal_id = f.payload->>'proposal_id'
                                                           and p.status = 'HELD' and p.expires_at > clock_timestamp())
             when 'zone.recommended' then exists (select 1 from zone_recommendations r where r.recommendation_id = f.payload->>'recommendation_id'
                                                     and r.status = 'OFFERED' and r.expires_at > clock_timestamp())
             else true end
      union all
      select f.outbox_id, f.dedupe_key, m.member_id, null, f.category, f.title, 'TRIP', f.payload->>'trip_id', true
        from found f join order_shares s on f.entity_kind = 'SHARE' and s.share_id = f.entity_key
        join trip_passengers using (ride_id) join party_members m using (participant_id) where m.member_id is not null
      union all
      select f.outbox_id, f.dedupe_key, u.member_id, null, f.category, f.title, 'INVITATION', i.invitation_id,
             (select count(*) <= {HOURLY_INVITE_PUSHES} and count(*) filter (where e.invite_phone = i.invite_phone) <= {HOURLY_PUSHES_TO_ONE}
                from party_members r join party_members e on e.party_id = r.party_id and e.invite_channel = 'PHONE'
                 and e.invite_expires_at > i.invite_expires_at - interval '1 hour'
               where r.member_id = rep.member_id and r.role = 'REPRESENTATIVE')
        from found f join party_members i on f.entity_kind = 'INVITATION' and i.invitation_id = f.entity_key
        join party_members rep on rep.party_id = i.party_id and rep.role = 'REPRESENTATIVE' and rep.invite_status = 'ACCEPTED'
        join members u on u.phone = i.invite_phone and u.phone_verified and u.status = 'ACTIVE'
       where i.invite_status = 'PENDING' and i.invite_expires_at > clock_timestamp()
         and not exists (select 1 from party_members o where o.party_id = i.party_id and o.member_id = u.member_id))
    insert into notices (outbox_id, member_id, driver_id, category, title, target_type, target_id, channel, result, recipient_dedupe_key)
    select outbox_id, member_id, driver_id, category, title, target_type, target_id, case when is_pushed then 'PUSH' else 'APP' end,
           case when is_pushed then 'PENDING' else 'SENT' end, dedupe_key || ':' || coalesce(member_id, driver_id)
      from receivers
    on conflict (recipient_dedupe_key) do nothing"""


async def make_notices(conn: AsyncConnection, outbox_ids: list[int]) -> None:
    if not outbox_ids:
        return
    await _insert_call_shift_notices(conn, outbox_ids)
    # 발행 트랜잭션에서는 문의를 한 번만 시도한다. 회원 FK 외 경합도 짧게 끊고 누락분은 보충한다.
    try:
        async with conn.transaction():
            previous = await (await conn.execute(
                "select current_setting('lock_timeout'), current_setting('statement_timeout')"
                " from outbox where outbox_id = any(%s) and entity_kind = 'CASE' and event_type = 'case.replied'"
                " and published_at is null limit 1", (outbox_ids,))).fetchone()
            if not previous:
                return
            await conn.execute("set local lock_timeout = '50ms'")
            await conn.execute("set local statement_timeout = '150ms'")
            await conn.execute(CASE_NOTICES, (outbox_ids, False, CASE_TITLE))
            # SAVEPOINT 해제 뒤에도 SET LOCAL이 남는다. 실패 시에는 롤백이 복원한다.
            await conn.execute("select set_config('lock_timeout', %s, true), set_config('statement_timeout', %s, true)", previous)
    except psycopg.Error as exc:
        log.warning("문의 알림 저장 보류: %s", type(exc).__name__)


async def _insert_call_shift_notices(conn: AsyncConnection, outbox_ids: list[int]) -> None:
    try:
        async with conn.transaction():
            await conn.execute("set local lock_timeout = '1s'")
            await conn.execute(INSERT, (*COLUMNS, outbox_ids))
    except psycopg.Error:
        if len(outbox_ids) == 1:
            log.exception("알림을 만들지 못함: outbox %s", outbox_ids[0])
            return
        for outbox_id in outbox_ids:
            await _insert_call_shift_notices(conn, [outbox_id])
