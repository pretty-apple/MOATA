"""승객의 문의, 불편 신고, 분실물. 운영자가 쓴 내부 메모는 승객에게 주지 않는다."""

from uuid import UUID

from psycopg import AsyncConnection

from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.pages import case_no, read_page
from payments.holds import hold_share
from support.customer_schemas import REPORTS, CustomerCaseIn, LostItemIn
from support.schemas import CaseQuery

CASE = "case_id, kind, case_no, category, status, created_at"


def _to_case(row: tuple) -> dict:
    return {
        "case_id": row[0],
        "case_no": case_no(row[1], row[2]),
        "category": row[3],
        "status": row[4],
        "created_at": utc_z(row[5]),
    }


async def _find_ride(
    conn: AsyncConnection, member_id: str, trip_id: str
) -> tuple[str, str] | None:
    """이 운행에 배정된 내 탑승 기록과 그 상태."""
    found = await conn.execute(
        "select r.ride_id, r.status from trip_passengers r join trip_parties using"
        " (trip_party_id) join party_members m using (participant_id) where trip_id ="
        " %s and m.member_id = %s and m.invite_status = 'ACCEPTED'",
        (trip_id, member_id),
    )
    return await found.fetchone()


async def _create(
    conn: AsyncConnection,
    member_id: str,
    kind: str,
    category: str,
    body: str,
    plate: str | None = None,
    trip: tuple[str, str] | None = None,
) -> dict:
    created = await conn.execute(
        "insert into cases (member_id, kind, category, original, plate_reported)"
        f" values (%s, %s, %s, %s, %s) returning {CASE}",
        (member_id, kind, category, body, plate),
    )
    case = _to_case(await created.fetchone())
    if trip:
        trip_id, ride_id = trip
        await conn.execute(
            "insert into case_links (case_id, trip_id, ride_id, relation) values (%s,"
            " %s, %s, 'TRIP')",
            (case["case_id"], trip_id, ride_id),
        )
    return case


async def _hold_billing(conn: AsyncConnection, ride_id: str, case_id: str) -> None:
    """정산한 뒤의 신고. 정산하기 전이면 정산이 신고를 찾아 보류한다."""
    found = await conn.execute(
        "select share_id, order_id from order_shares where ride_id = %s for update",
        (ride_id,),
    )
    share = await found.fetchone()
    if not share:
        return
    await conn.execute(
        "insert into case_links (case_id, share_id, relation) values (%s, %s,"
        " 'PAYMENT')",
        (case_id, share[0]),
    )
    await hold_share(conn, *share, case_id)


async def create_case(
    member_id: str, body: CustomerCaseIn, key: UUID, request_hash: str
) -> dict:
    if not body.body:
        raise ApiError(400, "CASE_BODY_REQUIRED", "내용을 입력해 주세요.")

    async def work():
        trip = None
        holds_billing = False
        if body.trip_id:
            # 타기 전에도 신고할 수 있다. 번호판이 달라서 타지 않은 경우가 그렇다
            ride = await _find_ride(conn, member_id, body.trip_id)
            if not ride:
                raise ApiError(
                    403,
                    "NOT_TRIP_PASSENGER",
                    "본인이 이용한 운행만 연결할 수 있습니다.",
                )
            trip = (body.trip_id, ride[0])
            if body.category == "EARLY_DROPOFF":
                # 정산과 겹치지 않게 운행을 잠근다. 다시 신고해도 접수하지만 보류는 처음
                # 한 번만 한다. 운영자가 청구하기로 한 금액을 계속 미룰 수 없게 한다
                await conn.execute(
                    "select 1 from trips where trip_id = %s for update", (body.trip_id,)
                )
                before = await conn.execute(
                    "select 1 from cases join case_links using (case_id) where"
                    " member_id = %s and kind = 'REPORT' and category ="
                    " 'EARLY_DROPOFF' and ride_id = %s limit 1",
                    (member_id, ride[0]),
                )
                holds_billing = not await before.fetchone()
        case = await _create(
            conn,
            member_id,
            "REPORT" if body.category in REPORTS else "INQUIRY",
            body.category,
            body.body,
            body.reported_plate_number,
            trip,
        )
        if holds_billing:
            await _hold_billing(conn, trip[1], case["case_id"])
        return case

    async with db.connection() as conn:
        return await once(conn, member_id, key, request_hash, work)


async def create_lost_item(
    member_id: str, trip_id: str, body: LostItemIn, key: UUID, request_hash: str
) -> dict:
    if not body.item_name:
        raise ApiError(400, "ITEM_NAME_REQUIRED", "물품명을 입력해 주세요.")

    async def work():
        known = await conn.execute("select 1 from trips where trip_id = %s", (trip_id,))
        if not await known.fetchone():
            raise ApiError(404, "TRIP_NOT_FOUND", "운행을 찾을 수 없습니다.")
        ride = await _find_ride(conn, member_id, trip_id)
        if not ride or ride[1] not in ("BOARDED", "ALIGHTED"):
            raise ApiError(
                403, "NOT_TRIP_PASSENGER", "본인이 이용한 운행만 접수할 수 있습니다."
            )
        case = await _create(
            conn,
            member_id,
            "LOST",
            "LOST_ITEM",
            body.item_name,
            trip=(trip_id, ride[0]),
        )
        await conn.execute(
            "insert into lost_items (case_id, trip_id, kind, item_name, features,"
            " location, occurred_at) values (%s, %s, 'LOST', %s, %s, %s, %s)",
            (
                case["case_id"],
                trip_id,
                body.item_name,
                body.features or None,
                body.lost_location or None,
                body.lost_at,
            ),
        )
        return {
            "case_id": case["case_id"],
            "case_no": case["case_no"],
            "status": case["status"],
            "received_at": case["created_at"],
        }

    async with db.connection() as conn:
        return await once(conn, member_id, key, request_hash, work)


async def list_cases(member_id: str, query: CaseQuery) -> dict:
    async with db.connection() as conn:
        return await read_page(
            conn,
            query.page,
            query.size,
            CASE,
            "from cases where member_id = %s and (%s::text is null or status = %s)",
            [member_id, query.status, query.status],
            "created_at desc, case_id",
            _to_case,
        )


async def get_case(member_id: str, case_id: str) -> dict:
    async with db.connection() as conn:
        found = await conn.execute(
            f"select {CASE}, member_id, original, (select trip_id from case_links l"
            " where l.case_id = c.case_id and trip_id is not null order by linked_at"
            " limit 1), case when status = 'RESOLVED' then (select result from"
            " case_events e where e.case_id = c.case_id and type = 'RESOLVE' order by"
            " occurred_at desc, entry_id limit 1) end from cases c where case_id = %s",
            (case_id,),
        )
        row = await found.fetchone()
        if not row:
            raise ApiError(404, "CASE_NOT_FOUND", "문의를 찾을 수 없습니다.")
        if row[6] != member_id:
            raise ApiError(
                403, "NOT_CASE_OWNER", "본인이 접수한 문의만 볼 수 있습니다."
            )
        sent = await conn.execute(
            "select reply_id, body, sent_at from replies where case_id = %s and status"
            " = 'SENT' order by sent_at, reply_id",
            (case_id,),
        )
        replies = await sent.fetchall()
    return {
        **_to_case(row),
        "body": row[7],
        "trip_id": row[8],
        "replies": [
            {"reply_id": r[0], "body": r[1], "sent_at": r[2] and utc_z(r[2])}
            for r in replies
        ],
        "result_summary": row[9],
    }
