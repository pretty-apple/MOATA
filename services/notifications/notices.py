from core.db import db
from core.http import ApiError, utc_z
from notifications.schemas import NoticeQuery

FIELDS = "n.notice_id, n.category, o.event_type, n.title, n.target_type, n.target_id, o.created_at, n.read_at"


def _notice(row) -> dict:
    notice_id, category, event_type, title, target_type, target_id, occurred_at, read_at = row
    return {"notification_id": notice_id, "category": category, "event_type": event_type, "title": title,
            "target": target_type and {"type": target_type, "id": target_id},
            "occurred_at": utc_z(occurred_at), "read_at": read_at and utc_z(read_at)}


async def read_list(member_id: str, query: NoticeQuery) -> dict:
    source = ("from notices n join outbox o using (outbox_id) where n.member_id = %(member_id)s"
              " and (%(category)s::text is null or n.category = %(category)s)"
              " and (%(is_read)s::boolean is null or (n.read_at is not null) = %(is_read)s)")
    values = {"member_id": member_id, "category": query.category, "is_read": query.is_read,
              "limit": query.size, "offset": (query.page - 1) * query.size}
    async with db.connection() as conn:
        total = (await (await conn.execute(f"select count(*) {source}", values)).fetchone())[0]
        cur = await conn.execute(f"select {FIELDS} {source} order by o.created_at desc, n.notice_id desc limit %(limit)s offset %(offset)s", values)
        return {"items": [_notice(row) for row in await cur.fetchall()], "page": query.page, "size": query.size, "total_count": total}


def _not_found() -> ApiError:
    return ApiError(404, "NOTIFICATION_NOT_FOUND", "알림을 찾을 수 없습니다.")


async def mark_read(member_id: str, notice_id: str) -> dict:
    if "\0" in notice_id:
        raise _not_found()
    async with db.connection() as conn:
        cur = await conn.execute(
            f"update notices n set read_at = coalesce(n.read_at, now()) from outbox o"
            f" where o.outbox_id = n.outbox_id and n.notice_id = %s and n.member_id = %s returning {FIELDS}", (notice_id, member_id))
        row = await cur.fetchone()
    if not row:
        raise _not_found()
    return _notice(row)
