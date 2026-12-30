import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Annotated, Literal, NamedTuple
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation
from pydantic import AwareDatetime, BaseModel, StrictBool

from backoffice.schemas import Page, PathId
from core.audit import audit
from core.auth import unauthorized
from core.db import db
from core.http import ApiError, ok, text
from core.idempotency import IdempotencyKey, fingerprint, once
from core.pages import case_no, read_page
from core.permissions import PERMISSIONS, allowed

router = APIRouter(prefix="/api/v1/admin")


def _utc(column: str) -> str:
    return f"""to_char({column} at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')"""


ITEM = ("i.item_id, i.case_id, i.kind, c.case_no, i.trip_id, i.item_name, i.features, i.location, i.status,"
        " case when i.occurred_at >= '0001-01-01 00:00:00+00' and i.occurred_at < '10000-01-01 00:00:00+00'"
        f" then {_utc('i.occurred_at')} end, (select pair_id from pairs p where p.status <> 'UNMATCHED' and (p.lost_id = i.item_id or p.found_id = i.item_id))")


class ItemQuery(Page):
    trip_id: text(50, 0) | None = None
    keyword: text(100, 0) | None = None
    kind: Literal["LOST", "FOUND"] | None = None
    status: Literal["UNMATCHED", "MATCHED", "HANDED_OVER"] | None = None


class PairIn(BaseModel):
    lost_case_id: text(50)
    found_case_id: text(50)
    reason: text(500)


class UnlinkIn(BaseModel):
    reason: text(500)


class HandoverIn(BaseModel):
    is_identity_checked: StrictBool
    method: text(500)
    handed_over_at: AwareDatetime


class Who(NamedTuple):
    operator_id: str
    session_id: str


class Item(NamedTuple):
    item_id: str
    case_id: str
    kind: str
    trip_id: str | None
    case_no: int


def _writer(request: Request, operator_id: Annotated[str, Depends(allowed("CASE_WRITE"))]) -> Who:
    return Who(operator_id, request.state.session_id)


Writer = Annotated[Who, Depends(_writer)]


def _invalid() -> ApiError:
    return ApiError(400, "INVALID_REQUEST", "유효하지 않은 요청입니다.")


def _already_paired() -> ApiError:
    return ApiError(409, "ITEM_ALREADY_PAIRED", "이미 연결된 접수입니다.")


async def _verify(conn: AsyncConnection, who: Who) -> None:
    operator = await (await conn.execute("select role, status from operators where operator_id = %s for share", (who.operator_id,))).fetchone()
    session = await (await conn.execute(
        "select status = 'AUTHENTICATED' and revoked_at is null and expires_at > clock_timestamp() from admin_sessions"
        " where admin_session_id = %s and operator_id = %s for share", who[::-1])).fetchone()
    if not operator or operator[1] != "ACTIVE" or not session or not session[0]:
        raise unauthorized()
    if "CASE_WRITE" not in PERMISSIONS.get(operator[0], []):
        raise ApiError(403, "PERMISSION_DENIED", "이 작업을 할 권한이 없습니다.")


async def _save(conn: AsyncConnection, who: Who, work: Callable[[], Awaitable[dict]]) -> dict:
    try:
        async with conn.transaction():
            data = await work()
    except (ApiError, UniqueViolation) as e:
        if isinstance(e, UniqueViolation):
            if e.diag.constraint_name not in ("pairs_current_lost", "pairs_current_found"):
                raise
            e = _already_paired()
        await _verify(conn, who)
        raise e from None
    await _verify(conn, who)
    return data


async def _lock_items(conn: AsyncConnection, column: str, values: list[str]) -> dict[str, Item]:
    rows = await (await conn.execute(
        "select i.item_id, i.case_id, i.kind, i.trip_id, c.case_no from lost_items i join cases c using (case_id)"
        f" where i.{column} = any(%s) order by i.item_id for no key update of i for key share of c", (values,))).fetchall()
    return {row[2]: Item(*row) for row in rows}


async def _change(conn: AsyncConnection, who: Who, action: str, pair_id: str, items: dict[str, Item], status: str, done: str,
                  before: dict | None, after: dict, reason: str | None = None, result: str | None = None) -> None:
    lost, found = items["LOST"], items["FOUND"]
    await conn.execute("update lost_items set status = %s where item_id = any(%s)", (status, [lost.item_id, found.item_id]))
    for mine, other in ((lost, found), (found, lost)):
        await conn.execute(
            "insert into case_events (case_id, operator_id, type, note, reason, result, occurred_at) values (%s, %s, 'LINK', %s, %s, %s, clock_timestamp())",
            (mine.case_id, who.operator_id, f"{case_no(other.kind, other.case_no)}{done}", reason, result))
    await audit(conn, who.operator_id, action, "CHANGE", "LOST_ITEM_PAIR", pair_id, reason=reason, before=before, after={"status": status, **after})


def _view(pair_id: str, items: dict[str, Item], status: str, matched_at: str) -> dict:
    return {"pair_id": pair_id, "lost_case_id": items["LOST"].case_id, "found_case_id": items["FOUND"].case_id,
            "trip_id": items["LOST"].trip_id, "status": status, "matched_at": matched_at}


def _item_view(row: tuple) -> dict:
    return {"item_id": row[0], "case_id": row[1], "case_no": case_no(row[2], row[3]), "kind": row[2], "trip_id": row[4], "item_name": row[5],
            "features": row[6], "location": row[7], "occurred_at": row[9], "status": row[8], "pair_id": row[10]}


async def read_items(query: ItemQuery) -> dict:
    where, values = ["true"], []
    for column, value in (("trip_id", query.trip_id), ("kind", query.kind), ("status", query.status)):
        if value:
            where.append(f"i.{column} = %s")
            values.append(value)
    if query.keyword:
        either = ["strpos(lower(i.item_name), lower(%s)) > 0", "strpos(lower(i.features), lower(%s)) > 0"]
        values += [query.keyword] * 2
        if number := re.fullmatch(r"(?:([LlFf])-?)?0*([0-9]+)", query.keyword):
            either.append("(c.case_no::text = %s and left(i.kind, 1) = coalesce(%s, left(i.kind, 1)))")
            values += [number[2], number[1] and number[1].upper()]
        where.append(f"({' or '.join(either)})")
    async with db.connection() as conn:
        await conn.execute("set transaction isolation level repeatable read, read only")
        return await read_page(conn, query.page, query.size, ITEM, f"from lost_items i join cases c using (case_id) where {' and '.join(where)}",
                               values, "c.created_at desc, i.item_id", _item_view)


async def link(who: Who, body: PairIn, key: UUID, request_hash: str) -> dict:
    async def lock_and_link():
        items = await _lock_items(conn, "case_id", [body.lost_case_id, body.found_case_id])
        lost, found = items.get("LOST"), items.get("FOUND")
        paired = await (await conn.execute(
            "select 1 from pairs where status <> 'UNMATCHED' and (lost_id = any(%s) or found_id = any(%s)) order by pair_id for update",
            ([i.item_id for i in items.values()],) * 2)).fetchone()
        await _verify(conn, who)
        return await once(conn, who.operator_id, key, request_hash, lambda: save(items, lost, found, paired))

    async def save(items, lost, found, paired):
        if not lost or not found or lost.case_id != body.lost_case_id or found.case_id != body.found_case_id:
            raise _invalid()
        if not lost.trip_id or lost.trip_id != found.trip_id:
            raise ApiError(422, "TRIP_MISMATCH", "같은 운행의 접수만 연결할 수 있습니다.")
        if paired:
            raise _already_paired()
        pair_id, matched_at = await (await conn.execute(
            "insert into pairs (lost_id, found_id, operator_id, reason, matched_at) values (%s, %s, %s, %s, clock_timestamp())"
            f" returning pair_id, {_utc('matched_at')}", (lost.item_id, found.item_id, who.operator_id, body.reason))).fetchone()
        await _change(conn, who, "LOST_ITEM_LINK", pair_id, items, "MATCHED", "와 연결", None,
                      {"lost_case_id": lost.case_id, "found_case_id": found.case_id}, body.reason)
        return _view(pair_id, items, "MATCHED", matched_at)

    async with db.connection() as conn, conn.transaction():
        return await _save(conn, who, lock_and_link)


async def _end(who: Who, pair_id: str, message: str, finish: Callable[[AsyncConnection, dict[str, Item]], Awaitable[tuple]]) -> tuple[dict, str]:
    async def work():
        ids = await (await conn.execute("select lost_id, found_id from pairs where pair_id = %s", (pair_id,))).fetchone()
        if not ids:
            raise ApiError(404, "PAIR_NOT_FOUND", "연결을 찾을 수 없습니다.")
        items = await _lock_items(conn, "item_id", list(ids))
        status, = await (await conn.execute("select status from pairs where pair_id = %s for update", (pair_id,))).fetchone()
        await _verify(conn, who)
        if status != "MATCHED":
            raise ApiError(409, "INVALID_PAIR_STATUS", message)
        status, matched_at, ended_at = await finish(conn, items)
        return _view(pair_id, items, status, matched_at), ended_at

    async with db.connection() as conn, conn.transaction():
        return await _save(conn, who, work)


async def unlink(who: Who, pair_id: str, body: UnlinkIn) -> dict:
    async def finish(conn, items):
        row = await (await conn.execute(
            "update pairs set status = 'UNMATCHED', ended_at = clock_timestamp() where pair_id = %s"
            f" returning status, {_utc('matched_at')}, {_utc('ended_at')}", (pair_id,))).fetchone()
        await _change(conn, who, "LOST_ITEM_UNLINK", pair_id, items, "UNMATCHED", "와 연결 해제", {"status": "MATCHED"}, {}, body.reason)
        return row

    data, ended_at = await _end(who, pair_id, "인계 전인 연결만 해제할 수 있습니다.", finish)
    return {**data, "ended_at": ended_at}


async def hand_over(who: Who, pair_id: str, body: HandoverIn) -> dict:
    try:
        handed_over_at = body.handed_over_at.astimezone(timezone.utc)
    except OverflowError:
        raise _invalid() from None
    if not body.is_identity_checked or handed_over_at > datetime.now(timezone.utc):
        raise _invalid()

    async def finish(conn, items):
        row = await (await conn.execute(
            "update pairs set status = 'HANDED_OVER', ended_at = %s, handover_method = %s, is_identity_checked = true where pair_id = %s"
            f" returning status, {_utc('matched_at')}, {_utc('ended_at')}", (handed_over_at, body.method, pair_id))).fetchone()
        await _change(conn, who, "LOST_ITEM_HANDOVER", pair_id, items, "HANDED_OVER", " 인계 완료", {"status": "MATCHED"}, {}, result=body.method)
        return row

    data, ended_at = await _end(who, pair_id, "연결된 건만 인계할 수 있습니다.", finish)
    return {**data, "handed_over_at": ended_at}


@router.get("/lost-items", dependencies=[Depends(allowed("CASE_READ"))])
async def read_lost_items(request: Request, query: Annotated[ItemQuery, Query()]):
    return ok(request, await read_items(query), "분실·습득물 조회를 완료했습니다.")


@router.post("/lost-item-pairs", status_code=201)
async def link_items(request: Request, who: Writer, key: IdempotencyKey, body: PairIn):
    return ok(request, await link(who, body, key, await fingerprint(request)), "분실·습득 연결을 완료했습니다.")


@router.post("/lost-item-pairs/{pair_id}/unlink")
async def unlink_items(request: Request, who: Writer, pair_id: PathId, body: UnlinkIn):
    return ok(request, await unlink(who, pair_id, body), "분실·습득 연결 해제를 완료했습니다.")


@router.post("/lost-item-pairs/{pair_id}/handover")
async def hand_over_item(request: Request, who: Writer, pair_id: PathId, body: HandoverIn):
    return ok(request, await hand_over(who, pair_id, body), "분실물 인계 완료를 완료했습니다.")
