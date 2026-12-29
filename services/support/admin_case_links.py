"""문의에 표시할 호출과 운행만 변경한다."""

from typing import NamedTuple

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from core.http import ApiError


EDITABLE = {"call_id": "CALL", "trip_id": "TRIP"}
PROTECTED = ("trip_party_id", "ride_id", "order_id", "share_id")


class LinkChange(NamedTuple):
    before: dict[str, str | None]
    after: dict[str, str | None]


async def _validate(conn: AsyncConnection, member_id: str, targets: dict[str, str | None], rows: list[dict]) -> None:
    call_id, trip_id = targets["call_id"], targets["trip_id"]
    protected = [[row[column] for row in rows if row[column] is not None] for column in PROTECTED]
    match = await (await conn.execute(
        """select 1 from calls c
            join party_members m on m.party_id = c.party_id
            left join trip_parties tp on tp.call_id = c.call_id
            left join trip_passengers r on r.trip_party_id = tp.trip_party_id and r.participant_id = m.participant_id
            left join orders o on o.trip_party_id = tp.trip_party_id
            left join order_shares s on s.order_id = o.order_id and s.ride_id = r.ride_id
            where m.member_id = %s and m.invite_status = 'ACCEPTED'
              and (%s::text is null or c.call_id = %s)
              and (%s::text is null or (tp.trip_id = %s and r.ride_id is not null))
              and tp.trip_party_id = all(%s::text[]) and r.ride_id = all(%s::text[])
              and o.order_id = all(%s::text[]) and s.share_id = all(%s::text[])
            limit 1 for share of m""", (member_id, call_id, call_id, trip_id, trip_id, *protected))).fetchone()
    if match is None:
        raise _mismatch()


def _mismatch() -> ApiError:
    return ApiError(422, "RECORD_OWNER_MISMATCH", "접수자의 기록이 아니거나 서로 다른 기록입니다.")


def _blocked() -> ApiError:
    return ApiError(409, "INVALID_CASE_STATUS", "현재 연결된 기록은 이 화면에서 변경할 수 없습니다.")


def _values(target: str | None) -> set[str]:
    return {target} if target is not None else set()


async def change(conn: AsyncConnection, case_id: str, changes: dict[str, str | None]) -> LinkChange | None:
    member_id, kind, category = await (await conn.execute(
        "select member_id, kind, category from cases where case_id = %s", (case_id,))).fetchone()
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            """select link_id, relation, call_id, trip_id, trip_party_id, ride_id, order_id, share_id, driver_id
                from case_links where case_id = %s order by link_id for update""", (case_id,))
        rows = await cursor.fetchall()

    existing = {column: [row for row in rows if row[column] is not None] for column in EDITABLE}
    values = {column: {row[column] for row in matching} for column, matching in existing.items()}
    edits = {column: value for column, value in changes.items() if values[column] != _values(value)}
    if "trip_id" in edits:
        if (kind in ("LOST", "FOUND") or (kind, category) == ("REPORT", "NO_SHOW")
                or any(row["ride_id"] is not None for row in existing["trip_id"])):
            raise _blocked()
    if member_id is None:
        raise _mismatch()

    if not edits:
        return None
    for column in EDITABLE:
        if len(values[column]) > 1 or (column in edits and len(existing[column]) > 1):
            raise _blocked()
        if column in edits and existing[column]:
            row = existing[column][0]
            other_columns = (set(EDITABLE) | set(PROTECTED) | {"driver_id"}) - {column}
            if row["relation"] == "SUBJECT" or any(row[other] is not None for other in other_columns):
                raise _blocked()

    if any(value is not None for value in edits.values()):
        # 링크 FK가 필요한 행을 먼저 잠근다. 승차 처리와 같은 운행 → 호출 → 일행 구성원 순서다.
        if trip_id := edits.get("trip_id"):
            await conn.execute("select 1 from trips where trip_id = %s for key share", (trip_id,))
        if call_id := edits.get("call_id"):
            await conn.execute("select 1 from calls where call_id = %s for key share", (call_id,))
        related = [row for row in rows if row["relation"] != "SUBJECT"]
        targets = {
            column: edits.get(column, next((row[column] for row in related if row[column] is not None), None))
            for column in EDITABLE
        }
        await _validate(conn, member_id, targets, related)

    for column, value in edits.items():
        if not existing[column]:
            await conn.execute(f"insert into case_links (case_id, {column}, relation) values (%s, %s, %s)",
                               (case_id, value, EDITABLE[column]))
        elif value is None:
            await conn.execute("delete from case_links where case_id = %s and link_id = %s", (case_id, existing[column][0]["link_id"]))
        else:
            await conn.execute(f"update case_links set {column} = %s where case_id = %s and link_id = %s",
                               (value, case_id, existing[column][0]["link_id"]))
    before = {column: next(iter(ids), None) for column, ids in values.items()}
    return LinkChange(before, {**before, **edits})
