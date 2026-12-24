from accounts.sessions import ALIVE, OWNER
from core.auth import unauthorized
from core.db import db
from core.http import utc_z
from notifications.schemas import PushTokenIn


async def register(app: str, user_id: str, session_id: str, body: PushTokenIn) -> dict:
    owner = OWNER[app]
    async with db.connection() as conn, conn.transaction():
        await conn.execute(f"select 1 from {ALIVE[app]} and u.{owner} = %s for update", (user_id,))
        cur = await conn.execute(
            f"select 1 from {ALIVE[app]} and u.{owner} = %s and exists (select 1 from sessions s where s.session_id = %s"
            f" and s.{owner} = u.{owner} and s.revoked_at is null and s.expires_at > now())", (user_id, session_id))
        if not await cur.fetchone():
            raise unauthorized()
        await conn.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))", (body.push_token,))
        await conn.execute(
            f"delete from push_tokens where session_id = %s or push_token = %s"
            f" or (device_id = %s and session_id in (select session_id from sessions where {owner} = %s))",
            (session_id, body.push_token, body.device_id, user_id))
        cur = await conn.execute(
            "insert into push_tokens (session_id, device_id, platform, push_token, app_version) values (%s, %s, %s, %s, %s)"
            " returning push_token_id, registered_at", (session_id, body.device_id, body.platform, body.push_token, body.app_version))
        push_token_id, registered_at = await cur.fetchone()
    return {"push_token_id": push_token_id, "device_id": body.device_id, "platform": body.platform, "registered_at": utc_z(registered_at)}
