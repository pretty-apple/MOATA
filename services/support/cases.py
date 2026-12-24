from uuid import UUID

from psycopg import AsyncConnection

from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.pages import case_no, read_page
from support.schemas import CaseIn, CaseQuery, FoundItemIn

CASE = "case_id, kind, case_no, category, status, created_at"


def _view(row: tuple) -> dict:
    return {"case_id": row[0], "case_no": case_no(row[1], row[2]), "category": row[3], "status": row[4], "created_at": utc_z(row[5])}


async def _check_trip(conn: AsyncConnection, driver_id: str, trip_id: str) -> None:
    row = await (await conn.execute("select driver_id from trips join shifts using (shift_id) where trip_id = %s", (trip_id,))).fetchone()
    if not row:
        raise ApiError(404, "TRIP_NOT_FOUND", "운행을 찾을 수 없습니다.")
    if row[0] != driver_id:
        raise _not_assigned()


def _not_assigned() -> ApiError:
    return ApiError(403, "NOT_ASSIGNED_DRIVER", "배정된 기사만 할 수 있습니다.")


async def _open(conn: AsyncConnection, driver_id: str, kind: str, category: str, body: str, trip_id: str | None) -> dict:
    case = _view(await (await conn.execute(
        f"insert into cases (driver_id, kind, category, original) values (%s, %s, %s, %s) returning {CASE}",
        (driver_id, kind, category, body))).fetchone())
    if trip_id:
        await conn.execute("insert into case_links (case_id, trip_id, relation) values (%s, %s, 'TRIP')", (case["case_id"], trip_id))
    return case


async def ask(driver_id: str, body: CaseIn, key: UUID, request_hash: str) -> dict:
    if not body.body:
        raise ApiError(400, "CASE_BODY_REQUIRED", "내용을 입력해 주세요.")

    async def work():
        if body.trip_id:
            try:
                await _check_trip(conn, driver_id, body.trip_id)
            except ApiError:
                raise _not_assigned() from None
        return await _open(conn, driver_id, "INQUIRY", body.category, body.body, body.trip_id)

    async with db.connection() as conn:
        return await once(conn, driver_id, key, request_hash, work)


async def report_found_item(driver_id: str, trip_id: str, body: FoundItemIn, key: UUID, request_hash: str) -> dict:
    if not body.item_name:
        raise ApiError(400, "ITEM_NAME_REQUIRED", "물품명을 입력해 주세요.")

    async def work():
        await _check_trip(conn, driver_id, trip_id)
        case = await _open(conn, driver_id, "FOUND", "FOUND_ITEM", body.item_name, trip_id)
        await conn.execute(
            "insert into lost_items (case_id, trip_id, kind, item_name, features, location, occurred_at) values (%s, %s, 'FOUND', %s, %s, %s, %s)",
            (case["case_id"], trip_id, body.item_name, body.features or None, body.found_location or None, body.found_at))
        return {"case_id": case["case_id"], "case_no": case["case_no"], "status": case["status"], "received_at": case["created_at"]}

    async with db.connection() as conn:
        return await once(conn, driver_id, key, request_hash, work)


async def read_cases(driver_id: str, query: CaseQuery) -> dict:
    async with db.connection() as conn:
        return await read_page(conn, query.page, query.size, CASE, "from cases where driver_id = %s and (%s::text is null or status = %s)",
                               [driver_id, query.status, query.status], "created_at desc, case_id", _view)


async def read_case(driver_id: str, case_id: str) -> dict:
    async with db.connection() as conn:
        row = await (await conn.execute(
            f"select {CASE}, driver_id, original, (select trip_id from case_links l where l.case_id = c.case_id and trip_id is not null"
            " order by linked_at limit 1) from cases c where case_id = %s", (case_id,))).fetchone()
        if not row:
            raise ApiError(404, "CASE_NOT_FOUND", "문의를 찾을 수 없습니다.")
        if row[6] != driver_id:
            raise ApiError(403, "NOT_CASE_OWNER", "본인이 접수한 문의만 볼 수 있습니다.")
        replies = await (await conn.execute(
            "select reply_id, body, sent_at from replies where case_id = %s and status = 'SENT' order by sent_at, reply_id", (case_id,))).fetchall()
    return {**_view(row), "body": row[7], "trip_id": row[8], "result_summary": None,
            "replies": [{"reply_id": r[0], "body": r[1], "sent_at": r[2] and utc_z(r[2])} for r in replies]}
