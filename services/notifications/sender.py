import asyncio
import json
import os
import time

from psycopg_pool import AsyncConnectionPool

from accounts.sessions import ALIVE, OWNER
from core.config import database_url
from notifications.events import CASE_EVENTS, CASE_TITLE
from notifications.fcm import Fcm

BATCH = 50
INTERVAL_SECONDS, RETRY_SECONDS, REST_SECONDS = 1, 1, 10
CLAIM = """
    with picked as (
      select notice_id from notices where channel = 'PUSH' and result = 'PENDING' order by outbox_id, notice_id limit %s for update skip locked)
    update notices n set result = 'SENDING' from picked, outbox o where n.notice_id = picked.notice_id and o.outbox_id = n.outbox_id
    returning n.notice_id, n.member_id, n.driver_id, n.title, n.target_type, n.target_id, extract(epoch from coalesce(
      case o.event_type when 'proposal.created' then (o.payload ->> 'expires_at')::timestamptz
                        when 'pickup.change_proposed' then (o.payload ->> 'expires_at')::timestamptz
                        when 'dispatch.requested' then (o.payload ->> 'respond_by')::timestamptz
                        when 'driver.arrived' then (o.payload ->> 'boarding_deadline_at')::timestamptz
                        when 'zone.recommended' then (select case when r.status = 'OFFERED' then r.expires_at else o.created_at end
                                                        from zone_recommendations r where r.recommendation_id = o.payload ->> 'recommendation_id')
                        when 'invitation.created' then (select case when i.invite_status = 'PENDING' then i.invite_expires_at else o.created_at end
                                                          from party_members i where i.invitation_id = o.entity_key) end,
      o.created_at + case when n.category in ('INVITATION', 'DISPATCH', 'TRIP') then interval '10 minutes' else interval '1 day' end
    ) - clock_timestamp())::float, o.event_type = 'case.replied' or o.entity_kind = 'CASE' or n.target_type = 'CASE',
      case when o.event_type = 'zone.recommended' then o.payload ->> 'recommendation_id' end"""


async def _case_push_block(conn, notice_id: str) -> str | None:
    row = await (await conn.execute(
        "select coalesce((m.notification_settings ->> 'is_case_result_enabled')::boolean, true)"
        f" from notices n join ({CASE_EVENTS}) e using (outbox_id, member_id) join members m using (member_id)"
        " where n.notice_id = %s and n.category = 'CASE' and n.target_type = 'CASE' and n.target_id = e.case_id"
        " and e.published_at is not null and n.recipient_dedupe_key = e.reply_id || ':' || e.member_id", (notice_id,))).fetchone()
    if not row:
        return "FAILED"
    return None if row[0] else "APP"


async def _find_devices(conn, app: str, user_id: str) -> list[tuple[str, str]]:
    owner = OWNER[app]
    cur = await conn.execute(
        f"select t.push_token_id, t.push_token from push_tokens t join sessions s using (session_id), {ALIVE[app]} and u.{owner} = s.{owner}"
        f" and s.{owner} = %s and t.platform = 'ANDROID' and s.revoked_at is null and s.expires_at > now()", (user_id,))
    return await cur.fetchall()


async def _send(db: AsyncConnectionPool, push: Fcm, app: str, user_id: str, device: tuple[str, str], until: float, message: dict,
                case_notice: str | None = None, offer: str | None = None) -> str:
    try:
        for attempt in range(2):
            if attempt:
                await asyncio.sleep(RETRY_SECONDS)
            await push.log_in()
            if attempt or case_notice or offer:
                async with db.connection() as conn:
                    if device not in await _find_devices(conn, app, user_id):
                        return "NO_DEVICE"
                    if case_notice and (blocked := await _case_push_block(conn, case_notice)):
                        return blocked
                    if offer and not await (await conn.execute(
                            "select 1 from zone_recommendations where recommendation_id = %s and status = 'OFFERED'", (offer,))).fetchone():
                        return "EXPIRED"
            left = int(until - time.monotonic())
            if left < 1:
                return "EXPIRED"
            answer = await push.send({**message, "token": device[1], "android": {**message["android"], "ttl": f"{left}s"}})
            if answer != "REFUSED":
                return answer
    except Exception as e:
        print(f"푸시를 보내지 못함: {type(e).__name__}", flush=True)
    return "FAILED"


async def send_pending(db: AsyncConnectionPool, push: Fcm) -> int:
    await push.log_in()
    results, jobs = {}, []
    async with db.connection() as conn:
        claimed = await (await conn.execute(CLAIM, (BATCH,))).fetchall()
        now = time.monotonic()
        for notice_id, member_id, driver_id, title, target_type, target_id, left, is_case, offer in claimed:
            if is_case and (blocked := await _case_push_block(conn, notice_id)):
                results[notice_id] = {blocked}
                continue
            if left < 1:
                results[notice_id] = {"EXPIRED"}
                continue
            results[notice_id] = set()
            data = {"notification_id": notice_id, "target_type": target_type, "target_id": target_id}
            message = {"notification": {"title": CASE_TITLE if is_case else title}, "data": {k: v for k, v in data.items() if v},
                       "android": {"priority": "HIGH", "notification": {"channel_id": "default", "tag": notice_id}}}
            app, user_id = ("customer", member_id) if member_id else ("driver", driver_id)
            for device in await _find_devices(conn, app, user_id):
                jobs.append((notice_id, device, _send(db, push, app, user_id, device, now + left, message, notice_id if is_case else None, offer)))
    if not claimed:
        return 0
    answers = await asyncio.gather(*(job for _, _, job in jobs))
    gone = []
    for (notice_id, (push_token_id, _), _), answer in zip(jobs, answers):
        if answer == "GONE":
            gone.append(push_token_id)
        else:
            results[notice_id].add(answer)
    async with db.connection() as conn:
        await conn.execute("delete from push_tokens where push_token_id = any(%s)", (gone,))
        for notice_id, found in results.items():
            if "APP" in found and "SENT" not in found:
                await conn.execute("update notices set channel = 'APP', result = 'SENT' where notice_id = %s", (notice_id,))
                continue
            result = next((r for r in ("SENT", "FAILED", "EXPIRED") if r in found), "NO_DEVICE")
            await conn.execute("update notices set result = %s, sent_at = case when %s = 'SENT' then now() end where notice_id = %s",
                               (result, result, notice_id))
    return len(claimed)


async def run() -> None:
    try:
        push = Fcm(json.loads(os.getenv("FCM_SERVICE_ACCOUNT") or "{}"))
    except Exception as e:
        print(f"FCM_SERVICE_ACCOUNT가 없거나 잘못돼 휴대폰 푸시를 보내지 않음: {type(e).__name__}", flush=True)
        return
    async with push, AsyncConnectionPool(database_url(), min_size=1, max_size=1, open=False) as db:
        print("휴대폰 푸시 시작", flush=True)
        while True:
            try:
                sent = await send_pending(db, push)
            except Exception as e:
                print(f"푸시를 처리하지 못함, 다시 시도: {type(e).__name__}", flush=True)
                await asyncio.sleep(REST_SECONDS)
                continue
            if sent < BATCH:
                await asyncio.sleep(INTERVAL_SECONDS)
