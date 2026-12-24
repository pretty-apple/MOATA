from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from accounts.customer import lock_member
from core.db import db
from notifications.schemas import SettingsEdit

TERMS = {"is_benefit_enabled": "MARKETING", "is_location_agreed": "LOCATION"}
FIRST_VERSION = "1.0"


async def _read(conn: AsyncConnection, member_id: str) -> dict:
    cur = await conn.execute(
        "select coalesce((m.notification_settings ->> 'is_dispatch_enabled')::boolean, true),"
        " coalesce((m.notification_settings ->> 'is_case_result_enabled')::boolean, true),"
        " coalesce((select jsonb_object_agg(terms_code, action) from (select distinct on (terms_code) terms_code, action"
        " from consent_events where member_id = m.member_id order by terms_code, occurred_at desc) last), '{}')"
        " from members m where m.member_id = %s", (member_id,))
    dispatch, case_result, consents = await cur.fetchone()
    return {"is_dispatch_enabled": dispatch, "is_case_result_enabled": case_result,
            **{field: consents.get(code) == "AGREED" for field, code in TERMS.items()}}


async def read(member_id: str) -> dict:
    async with db.connection() as conn:
        return await _read(conn, member_id)


async def edit(member_id: str, body: SettingsEdit) -> dict:
    sent = body.model_dump(exclude_unset=True)
    async with db.connection() as conn, conn.transaction():
        await lock_member(conn, member_id)
        before = await _read(conn, member_id)
        for field, code in TERMS.items():
            if field in sent and sent[field] != before[field]:
                await conn.execute(
                    "insert into consent_events (member_id, terms_code, terms_version, action, occurred_at)"
                    " values (%(id)s, %(code)s, coalesce((select terms_version from consent_events where member_id = %(id)s and terms_code = %(code)s"
                    " order by occurred_at desc limit 1), %(first)s), %(action)s, clock_timestamp())",
                    {"id": member_id, "code": code, "first": FIRST_VERSION, "action": "AGREED" if sent[field] else "REVOKED"})
        settings = {field: value for field, value in sent.items() if field not in TERMS}
        if settings:
            await conn.execute("update members set notification_settings = notification_settings || %s, updated_at = now() where member_id = %s",
                               (Jsonb(settings), member_id))
        return {**before, **sent}
