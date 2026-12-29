import logging

import psycopg
from psycopg import AsyncConnection

log = logging.getLogger("uvicorn.error")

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
    ("SHARE", "settlement.finalized", "PAYMENT", "이용 요금이 확정됐어요", None),
    ("SHIFT", "dispatch.requested", "DISPATCH", "새 배차 요청이 왔어요. 시간 안에 답해 주세요", None),
    ("SHIFT", "pickup.change_proposed", "DISPATCH", "승차장이 통제됐어요. 새 승차장에 답해 주세요", None),
    ("SHIFT", "pickup.changed", "DISPATCH", "승차장이 바뀌었어요. 새 승차장으로 가 주세요", None),
    ("SHIFT", "dispatch.assigned", "DISPATCH", "배차가 확정됐어요", None),
]
COLUMNS = [*map(list, zip(*TITLES))]
INSERT = """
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
      select f.outbox_id, f.dedupe_key, null, s.driver_id, f.category, f.title, null, null, true
        from found f join shifts s on f.entity_kind = 'SHIFT' and s.shift_id = f.entity_key
       where f.event_type <> 'pickup.change_proposed' or exists (select 1 from proposals p where p.proposal_id = f.payload->>'proposal_id'
                                                                    and p.status = 'HELD' and p.expires_at > clock_timestamp())
      union all
      select f.outbox_id, f.dedupe_key, m.member_id, null, f.category, f.title, 'TRIP', f.payload->>'trip_id', true
        from found f join order_shares s on f.entity_kind = 'SHARE' and s.share_id = f.entity_key
        join trip_passengers using (ride_id) join party_members m using (participant_id) where m.member_id is not null)
    insert into notices (outbox_id, member_id, driver_id, category, title, target_type, target_id, channel, result, recipient_dedupe_key)
    select outbox_id, member_id, driver_id, category, title, target_type, target_id, case when is_pushed then 'PUSH' else 'APP' end,
           case when is_pushed then 'PENDING' else 'SENT' end, dedupe_key || ':' || coalesce(member_id, driver_id)
      from receivers
    on conflict (recipient_dedupe_key) do nothing"""


async def make_notices(conn: AsyncConnection, outbox_ids: list[int]) -> None:
    try:
        async with conn.transaction():
            await conn.execute("set local lock_timeout = '1s'")
            await conn.execute(INSERT, (*COLUMNS, outbox_ids))
    except psycopg.Error:
        if len(outbox_ids) == 1:
            log.exception("알림을 만들지 못함: outbox %s", outbox_ids[0])
            return
        for outbox_id in outbox_ids:
            await make_notices(conn, [outbox_id])
