"""운영자 문의 처리: 조회, 대리 접수, 담당 지정·인수·이관, 메모·정정, 답변 접수, 완료, 재개.

잠금 순서는 항상 문의 → 운영자(ID순) → 본인 세션 → 중복 요청 키다. 순서를 바꾸면 교착이 생긴다.
기다리는 동안 로그아웃되거나 권한이 바뀔 수 있어, 잠근 뒤와 끝내기 직전에 세션과 권한을 다시 확인한다.
"""
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Literal, NamedTuple
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Query, Request
from psycopg import AsyncConnection
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from core.audit import audit
from core.auth import unauthorized
from core.db import db
from core.http import ApiError, ok, text, utc_z
from core.idempotency import IdempotencyKey, fingerprint, once
from core.pages import CASE_PREFIX, case_no, read_page
from core.permissions import PERMISSIONS, allowed
from support import admin_case_links

ITEM = ("c.case_id, c.case_no, c.kind, c.category, left(c.original, 100), c.member_id, c.driver_id, c.assignee_id, c.priority,"
        " c.status, c.version, c.created_at")
EVENT = "entry_id, type, operator_id, note, previous_entry_id, occurred_at"
LINKS = {"CALL": "call_id", "TRIP_PARTY": "trip_party_id", "ORDER": "order_id", "TRIP": "trip_id", "DRIVER": "driver_id",
         "RIDE": "ride_id", "SHARE": "share_id"}
URGENT_FIRST = "case c.priority when 'URGENT' then 0 when 'HIGH' then 1 else 2 end, c.created_at, c.case_id"
BOXES = {"OPEN": "c.status <> 'RESOLVED'", "MINE": "c.status <> 'RESOLVED' and c.assignee_id = %s",
         "UNASSIGNED": "c.status <> 'RESOLVED' and c.assignee_id is null", "RESOLVED": "c.status = 'RESOLVED'", "ALL": "true"}
KINDS = {prefix: kind for kind, prefix in CASE_PREFIX.items()}

PathId = Annotated[text(50), Path()]
OptionalKey = Annotated[UUID | None, Header(alias="Idempotency-Key")]
Version = Annotated[int, Field(ge=1, strict=True)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CaseQuery(_Strict):
    box: Literal["OPEN", "MINE", "UNASSIGNED", "RESOLVED", "ALL"] = "OPEN"
    keyword: text(50, 0) | None = None
    kind: Literal["INQUIRY", "REPORT", "LOST", "FOUND"] | None = None
    category: text(50) | None = None
    assignee_id: text(50) | None = None
    priority: Literal["NORMAL", "HIGH", "URGENT"] | None = None
    start: Annotated[AwareDatetime | None, Field(alias="from")] = None
    to: AwareDatetime | None = None
    page: Annotated[int, Field(ge=1, le=100_000)] = 1
    size: Annotated[int, Field(ge=1, le=100)] = 20


class CaseIn(_Strict):
    """연결 없는 일반 문의만 받는다. 신고·분실물과 호출·운행·주문 연결은 규칙이 정해지면 연다."""
    reporter_type: Literal["CUSTOMER", "DRIVER"]
    reporter_id: text(50)
    kind: Literal["INQUIRY"]
    category: Literal["CALL", "FARE", "ACCOUNT", "APPLICATION"]
    original: text(2000)
    priority: Literal["NORMAL", "HIGH", "URGENT"] = "NORMAL"
    call_id: None = None
    trip_id: None = None
    order_id: None = None
    reported_plate_number: None = None


class AssignmentIn(_Strict):
    assignee_id: text(50)
    reason: text(500)
    version: Version


class LinkIn(_Strict):
    call_id: text(50) | None = None
    trip_id: text(50) | None = None
    reason: text(500)
    version: Version

    @model_validator(mode="after")
    def require_target(self):
        if not self.model_fields_set.intersection(admin_case_links.EDITABLE):
            raise ValueError("변경할 기록을 선택해 주세요.")
        return self


class NoteIn(_Strict):
    note: text(2000)


class CorrectionIn(NoteIn):
    reason: text(500)


class ReplyIn(_Strict):
    """받는 사람은 문의의 접수자로 정해져 있어 입력받지 않는다."""
    body: text(2000)


class ResolutionIn(_Strict):
    evidence: text(2000, 0) | None = None
    result: text(2000, 0) | None = None
    version: Version


class ReopenIn(_Strict):
    reason: text(500)
    version: Version


class Who(NamedTuple):
    operator_id: str
    session_id: str
    permission: str


class Case(NamedTuple):
    status: str
    assignee_id: str | None
    version: int


class Desk(NamedTuple):
    conn: AsyncConnection
    case: Case | None
    writers: set[str]  # 잠근 운영자 중 지금 문의를 처리할 수 있는 사람


def _who(permission: str):
    async def who(request: Request, operator_id: Annotated[str, Depends(allowed(permission))]) -> Who:
        return Who(operator_id, request.state.session_id, permission)
    return who


Reader = Annotated[Who, Depends(_who("CASE_READ"))]
Writer = Annotated[Who, Depends(_who("CASE_WRITE"))]


def _not_assignee() -> ApiError:
    return ApiError(403, "NOT_CASE_ASSIGNEE", "현재 담당자만 할 수 있습니다.")


def _invalid_status(message: str) -> ApiError:
    return ApiError(409, "INVALID_CASE_STATUS", message)


async def _verify(conn: AsyncConnection, who: Who) -> None:
    row = await (await conn.execute(
        "select o.role from admin_sessions s join operators o on o.operator_id = s.operator_id"
        " where s.admin_session_id = %s and o.operator_id = %s and o.status = 'ACTIVE' and s.status = 'AUTHENTICATED'"
        " and s.revoked_at is null and s.expires_at > clock_timestamp()", (who.session_id, who.operator_id))).fetchone()
    if not row:
        raise unauthorized()
    if who.permission not in PERMISSIONS.get(row[0], []):
        raise ApiError(403, "PERMISSION_DENIED", "이 작업을 할 권한이 없습니다.")


@asynccontextmanager
async def _enter(who: Who, case_id: str | None = None, writing: bool = False, assignee_id: str | None = None) -> AsyncIterator[Desk]:
    async with db.connection() as conn:
        case, operators = None, {who.operator_id}
        if case_id:
            row = await (await conn.execute(
                f"select status, assignee_id, version from cases where case_id = %s for {'update' if writing else 'share'}", (case_id,))).fetchone()
            case = row and Case(*row)
        if writing:
            operators |= {assignee_id, case and case.assignee_id} - {None}
        locked = await (await conn.execute(
            "select operator_id, status, role from operators where operator_id = any(%s) order by operator_id for share", (list(operators),))).fetchall()
        await conn.execute("select 1 from admin_sessions where admin_session_id = %s and operator_id = %s for share", (who.session_id, who.operator_id))
        await _verify(conn, who)
        if case_id and not case:
            raise ApiError(404, "CASE_NOT_FOUND", "문의를 찾을 수 없습니다.")
        try:
            yield Desk(conn, case, {o[0] for o in locked if o[1] == "ACTIVE" and "CASE_WRITE" in PERMISSIONS.get(o[2], [])})
        except ApiError:
            await _verify(conn, who)  # 키를 기다리다 만료됐으면 다른 오류보다 401이 먼저다
            raise
        await _verify(conn, who)


async def _save(conn: AsyncConnection, who: Who, key: UUID | None, request_hash: str, work: Callable[[], Awaitable[dict]]) -> dict:
    return await (once(conn, who.operator_id, key, request_hash, work) if key else work())


async def _add_event(conn: AsyncConnection, who: Who, case_id: str, type: str, note: str | None = None, reason: str | None = None,
                     evidence: str | None = None, result: str | None = None, previous: str | None = None) -> dict:
    return _event_view(await (await conn.execute(
        "insert into case_events (case_id, operator_id, type, note, reason, evidence, result, previous_entry_id, occurred_at)"
        f" values (%s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp()) returning {EVENT}",
        (case_id, who.operator_id, type, note, reason, evidence, result, previous))).fetchone())


async def _update(conn: AsyncConnection, who: Who, case_id: str, case: Case, action: str, status: str,
                  assignee_id: str | None, entry_id: str, *, links: admin_case_links.LinkChange | None = None) -> int:
    """문의를 바꾸고 감사를 남긴다. 사유와 결과의 원문은 이력(entry_id)에만 둔다."""
    version = (await (await conn.execute(
        "update cases set status = %s, assignee_id = %s, version = version + 1 where case_id = %s returning version",
        (status, assignee_id, case_id))).fetchone())[0]
    before = case._asdict()
    after = {**Case(status, assignee_id, version)._asdict(), "entry_id": entry_id}
    if links is not None:
        before["links"] = links.before
        after["links"] = links.after
    await audit(conn, who.operator_id, action, "CHANGE", "CASE", case_id, before=before, after=after)
    return version


def _check_version(case: Case, version: int) -> None:
    if case.version != version:
        raise ApiError(409, "VERSION_CONFLICT", "다른 담당자가 먼저 변경했습니다. 최신 내용을 확인해 주세요.")


def _check_note_writer(who: Who, case: Case) -> None:
    if case.assignee_id != who.operator_id:
        raise _not_assignee()
    if case.status != "IN_PROGRESS":
        raise _invalid_status("진행 중인 문의에만 메모를 남길 수 있습니다.")


def _view(row: tuple) -> dict:
    return {"case_id": row[0], "case_no": case_no(row[2], row[1]), "kind": row[2], "category": row[3], "summary": row[4],
            "reporter_type": "CUSTOMER" if row[5] else "DRIVER", "reporter_id": row[5] or row[6], "assignee_id": row[7],
            "priority": row[8], "status": row[9], "version": row[10], "created_at": utc_z(row[11])}


def _event_view(row: tuple) -> dict:
    return {"entry_id": row[0], "type": row[1], "operator_id": row[2], "note": row[3], "previous_entry_id": row[4], "occurred_at": utc_z(row[5])}


def _links(rows: list[tuple]) -> list[dict]:
    """승객이 운행을 연결하면 함께 저장된 탑승 ID는 별도 대상으로 표시하지 않는다."""
    links = []
    for link_id, relation, *values in rows:
        targets = {kind: value for kind, value in zip(LINKS, values) if value}
        if relation == "TRIP" and targets.keys() == {"TRIP", "RIDE"}:
            del targets["RIDE"]
        if len(targets) == 1:
            kind, target_id = targets.popitem()
            links.append({"link_id": link_id, "type": kind, "target_id": target_id})
    return links


def _search(keyword: str) -> tuple[str, list]:
    """접수번호 Q-001, 회원번호 M-0001, 기사번호 D-0001, 접수자 ID, 연결 ID. 글자 없는 숫자는 세 번호를 모두 찾는다."""
    either = ["c.member_id = %s", "c.driver_id = %s",
              f"exists (select 1 from case_links l where l.case_id = c.case_id and %s in ({', '.join(f'l.{column}' for column in LINKS.values())}))"]
    values = [keyword] * 3
    if found := re.fullmatch(r"(?:([A-Za-z])-?)?0*([0-9]+)", keyword):
        letter, number = (found[1] or "").upper(), found[2]
        if letter in KINDS:
            either.append("(c.case_no::text = %s and c.kind = %s)")
            values += [number, KINDS[letter]]
        if not letter:
            either.append("c.case_no::text = %s")
            values.append(number)
        for prefix, table, column in (("M", "members", "member"), ("D", "drivers", "driver")):
            if letter in ("", prefix):
                either.append(f"exists (select 1 from {table} u where u.{column}_id = c.{column}_id and u.{column}_no::text = %s)")
                values.append(number)
    return f"({' or '.join(either)})", values


async def read_list(who: Who, query: CaseQuery) -> dict:
    where, values = [BOXES[query.box]], [who.operator_id] if query.box == "MINE" else []
    if query.keyword:
        condition, found = _search(query.keyword)
        where.append(condition)
        values += found
    for condition, value in (("c.kind = %s", query.kind), ("c.category = %s", query.category), ("c.assignee_id = %s", query.assignee_id),
                             ("c.priority = %s", query.priority), ("c.created_at >= %s", query.start), ("c.created_at < %s", query.to)):
        if value is not None:
            where.append(condition)
            values.append(value)
    async with _enter(who) as (conn, _, _):
        return await read_page(conn, query.page, query.size, ITEM, f"from cases c where {' and '.join(where)}", values, URGENT_FIRST, _view)


async def read_detail(who: Who, case_id: str) -> dict:
    async with _enter(who, case_id) as (conn, _, _):
        row = await (await conn.execute(f"select {ITEM}, c.original, c.plate_reported from cases c where c.case_id = %s", (case_id,))).fetchone()
        links = await _read_links(conn, case_id)
        # 워커가 문의와 별도로 답변을 확정한다. 한 SELECT에서 나눠야 두 목록 사이로 빠지거나 양쪽에 나오지 않는다.
        replies = await (await conn.execute(
            "select reply_id, case when status = 'SENT' then body end, sent_at, status"
            " from replies where case_id = %s order by sent_at, reply_id", (case_id,))).fetchall()
        resolved = await (await conn.execute(
            "select evidence, result, occurred_at from case_events where case_id = %s and type = 'RESOLVE'"
            " order by occurred_at desc, entry_id desc limit 1", (case_id,))).fetchone()
    return {**_view(row), "original": row[12], "reported_plate_number": row[13],
            "links": links,
            "replies": [{"reply_id": rid, "body": body, "sent_at": sent and utc_z(sent)}
                        for rid, body, sent, status in replies if status == "SENT"],
            "reply_statuses": [{"reply_id": rid, "status": status, "sent_at": sent and utc_z(sent)}
                               for rid, _, sent, status in replies if status in ("QUEUED", "FAILED")],
            "resolution": resolved and {"evidence": resolved[0], "result": resolved[1], "resolved_at": utc_z(resolved[2])}}


async def read_events(who: Who, case_id: str) -> dict:
    async with _enter(who, case_id) as (conn, _, _):
        rows = await (await conn.execute(f"select {EVENT} from case_events where case_id = %s order by occurred_at, entry_id", (case_id,))).fetchall()
    return {"items": [_event_view(row) for row in rows]}


async def _read_links(conn: AsyncConnection, case_id: str) -> list[dict]:
    rows = await (await conn.execute(
        f"select link_id, relation, {', '.join(LINKS.values())} from case_links where case_id = %s order by linked_at, link_id", (case_id,))).fetchall()
    return _links(rows)


async def change_links(who: Who, case_id: str, body: LinkIn, key: UUID | None, request_hash: str) -> dict:
    changes = body.model_dump(include=set(admin_case_links.EDITABLE), exclude_unset=True)

    async def work():
        _check_version(case, body.version)
        version = case.version
        if links := await admin_case_links.change(conn, case_id, changes):
            event = await _add_event(conn, who, case_id, "LINK", reason=body.reason)
            version = await _update(conn, who, case_id, case, "CASE_LINK", case.status, case.assignee_id, event["entry_id"], links=links)
        return {"case_id": case_id, "links": await _read_links(conn, case_id), "version": version}

    async with _enter(who, case_id, True) as (conn, case, _):
        if case.assignee_id != who.operator_id:
            raise _not_assignee()
        return await _save(conn, who, key, request_hash, work)


async def receive(who: Who, body: CaseIn, key: UUID, request_hash: str) -> dict:
    table, column = ("members", "member_id") if body.reporter_type == "CUSTOMER" else ("drivers", "driver_id")

    async def work():
        if not await (await conn.execute(f"select 1 from {table} where {column} = %s for key share", (body.reporter_id,))).fetchone():
            raise ApiError(404, "REPORTER_NOT_FOUND", "접수자를 찾을 수 없습니다.")
        case = _view(await (await conn.execute(
            f"insert into cases as c ({column}, kind, category, original, priority, created_at) values (%s, %s, %s, %s, %s, clock_timestamp()) returning {ITEM}",
            (body.reporter_id, body.kind, body.category, body.original, body.priority))).fetchone())
        await audit(conn, who.operator_id, "CASE_RECEIVE", "CHANGE", "CASE", case["case_id"],
                    after={name: case[name] for name in ("kind", "category", "priority", "status", "version")})
        return case

    async with _enter(who, writing=True) as (conn, _, _):
        return await _save(conn, who, key, request_hash, work)


async def assign(who: Who, case_id: str, body: AssignmentIn, key: UUID | None, request_hash: str) -> dict:
    async def work():
        _check_version(case, body.version)
        if case.status == "RESOLVED":
            raise _invalid_status("완료된 문의는 담당자를 바꿀 수 없습니다.")
        if case.assignee_id and case.assignee_id != who.operator_id:
            # 다른 사람의 문의는 그 담당자가 처리할 수 없게 됐을 때 본인이 넘겨받는 것만 된다
            if case.assignee_id in writers or body.assignee_id != who.operator_id:
                raise _not_assignee()
        if body.assignee_id == case.assignee_id:
            raise ApiError(409, "ALREADY_ASSIGNED", "이미 담당자로 지정되어 있습니다.")
        if body.assignee_id not in writers:
            raise ApiError(422, "ASSIGNEE_NOT_AVAILABLE", "문의를 처리할 수 있는 운영자가 아닙니다.")
        event = await _add_event(conn, who, case_id, "ASSIGN", reason=body.reason)
        version = await _update(conn, who, case_id, case, "CASE_ASSIGN", "IN_PROGRESS", body.assignee_id, event["entry_id"])
        return {"case_id": case_id, "assignee_id": body.assignee_id, "status": "IN_PROGRESS", "version": version}

    async with _enter(who, case_id, True, body.assignee_id) as (conn, case, writers):
        return await _save(conn, who, key, request_hash, work)


async def add_note(who: Who, case_id: str, body: NoteIn, key: UUID | None, request_hash: str) -> dict:
    async def work():
        event = await _add_event(conn, who, case_id, "NOTE", note=body.note)
        await audit(conn, who.operator_id, "CASE_NOTE", "CHANGE", "CASE", case_id, after={"entry_id": event["entry_id"]})
        return event

    async with _enter(who, case_id, True) as (conn, case, _):
        _check_note_writer(who, case)  # 이관한 뒤에는 같은 키로도 메모를 돌려주지 않는다
        return await _save(conn, who, key, request_hash, work)


async def correct_note(who: Who, case_id: str, entry_id: str, body: CorrectionIn, key: UUID | None, request_hash: str) -> dict:
    async def work():
        if not await (await conn.execute(
                "select 1 from case_events where entry_id = %s and case_id = %s and type = 'NOTE'", (entry_id, case_id))).fetchone():
            raise ApiError(404, "NOTE_NOT_FOUND", "메모를 찾을 수 없습니다.")
        event = await _add_event(conn, who, case_id, "NOTE_CORRECTION", note=body.note, reason=body.reason, previous=entry_id)
        await audit(conn, who.operator_id, "CASE_NOTE_CORRECT", "CHANGE", "CASE", case_id,
                    before={"entry_id": entry_id}, after={"entry_id": event["entry_id"]})
        return event

    async with _enter(who, case_id, True) as (conn, case, _):
        _check_note_writer(who, case)
        return await _save(conn, who, key, request_hash, work)


async def add_reply(who: Who, case_id: str, body: ReplyIn, key: UUID, request_hash: str) -> dict:
    """답변을 보낼 차례에 넣기만 한다. 문의의 상태와 버전은 바꾸지 않고, 이력과 감사에는 본문을 남기지 않는다."""
    async def work():
        reply_id, = await (await conn.execute(
            "insert into replies (case_id, operator_id, body, status) values (%s, %s, %s, 'QUEUED') returning reply_id",
            (case_id, who.operator_id, body.body))).fetchone()
        event = await _add_event(conn, who, case_id, "REPLY")
        await audit(conn, who.operator_id, "CASE_REPLY", "CHANGE", "CASE", case_id, after={"reply_id": reply_id, "entry_id": event["entry_id"]})
        return {"reply_id": reply_id, "case_id": case_id, "body": body.body, "status": "QUEUED", "sent_at": None}

    async with _enter(who, case_id, True) as (conn, case, _):
        if case.assignee_id != who.operator_id:  # 이관한 뒤에는 같은 키로도 답변을 돌려주지 않는다
            raise _not_assignee()
        return await _save(conn, who, key, request_hash, work)


async def read_reply(who: Who, case_id: str, reply_id: str) -> dict:
    """문의가 없든, 답변이 없든, 다른 문의의 답변이든 같은 404를 준다."""
    async with _enter(who) as (conn, _, _):
        row = await (await conn.execute(
            "select reply_id, status, sent_at from replies where case_id = %s and reply_id = %s", (case_id, reply_id))).fetchone()
        if not row:
            raise ApiError(404, "REPLY_NOT_FOUND", "답변을 찾을 수 없습니다.")
    return {"reply_id": row[0], "status": row[1], "sent_at": row[2] and utc_z(row[2])}


async def resolve(who: Who, case_id: str, body: ResolutionIn, key: UUID | None, request_hash: str) -> dict:
    if not body.evidence or not body.result:
        raise ApiError(400, "RESOLUTION_REQUIRED", "처리 근거와 결과를 입력해 주세요.")

    async def work():
        _check_version(case, body.version)
        if case.status != "IN_PROGRESS":
            raise _invalid_status("진행 중인 문의만 완료할 수 있습니다.")
        if case.assignee_id != who.operator_id:
            raise _not_assignee()
        event = await _add_event(conn, who, case_id, "RESOLVE", evidence=body.evidence, result=body.result)
        version = await _update(conn, who, case_id, case, "CASE_RESOLVE", "RESOLVED", case.assignee_id, event["entry_id"])
        return {"case_id": case_id, "status": "RESOLVED", "version": version, "resolved_at": event["occurred_at"]}

    async with _enter(who, case_id, True) as (conn, case, _):
        return await _save(conn, who, key, request_hash, work)


async def reopen(who: Who, case_id: str, body: ReopenIn, key: UUID | None, request_hash: str) -> dict:
    async def work():
        _check_version(case, body.version)
        if case.status != "RESOLVED":
            raise _invalid_status("완료된 문의만 재개할 수 있습니다.")
        if case.assignee_id != who.operator_id:
            raise _not_assignee()
        event = await _add_event(conn, who, case_id, "REOPEN", reason=body.reason)
        version = await _update(conn, who, case_id, case, "CASE_REOPEN", "IN_PROGRESS", case.assignee_id, event["entry_id"])
        return {"case_id": case_id, "status": "IN_PROGRESS", "version": version}

    async with _enter(who, case_id, True) as (conn, case, _):
        return await _save(conn, who, key, request_hash, work)


router = APIRouter(prefix="/api/v1/admin/cases")


@router.get("")
async def get_cases(request: Request, who: Reader, query: Annotated[CaseQuery, Query()]):
    return ok(request, await read_list(who, query), "문의 목록 조회를 완료했습니다.")


@router.get("/{case_id}")
async def get_case(request: Request, who: Reader, case_id: PathId):
    return ok(request, await read_detail(who, case_id), "문의 상세 조회를 완료했습니다.")


@router.get("/{case_id}/events")
async def get_events(request: Request, who: Reader, case_id: PathId):
    return ok(request, await read_events(who, case_id), "문의 처리 이력 조회를 완료했습니다.")


@router.patch("/{case_id}/links")
async def patch_case_links(request: Request, who: Writer, case_id: PathId, body: LinkIn, key: OptionalKey = None):
    return ok(request, await change_links(who, case_id, body, key, await fingerprint(request)), "문의 관련 기록 연결을 완료했습니다.")


@router.post("", status_code=201)
async def post_case(request: Request, who: Writer, key: IdempotencyKey, body: CaseIn):
    return ok(request, await receive(who, body, key, await fingerprint(request)), "문의 접수를 완료했습니다.")


@router.post("/{case_id}/assignments")
async def post_assignment(request: Request, who: Writer, case_id: PathId, body: AssignmentIn, key: OptionalKey = None):
    return ok(request, await assign(who, case_id, body, key, await fingerprint(request)), "담당자 지정을 완료했습니다.")


@router.post("/{case_id}/notes", status_code=201)
async def post_note(request: Request, who: Writer, case_id: PathId, body: NoteIn, key: OptionalKey = None):
    return ok(request, await add_note(who, case_id, body, key, await fingerprint(request)), "메모 저장을 완료했습니다.")


@router.post("/{case_id}/notes/{entry_id}/corrections", status_code=201)
async def post_correction(request: Request, who: Writer, case_id: PathId, entry_id: PathId, body: CorrectionIn, key: OptionalKey = None):
    return ok(request, await correct_note(who, case_id, entry_id, body, key, await fingerprint(request)), "메모 정정을 완료했습니다.")


@router.post("/{case_id}/replies", status_code=202)
async def post_reply(request: Request, who: Writer, case_id: PathId, key: IdempotencyKey, body: ReplyIn):
    return ok(request, await add_reply(who, case_id, body, key, await fingerprint(request)), "답변을 접수했습니다.")


@router.get("/{case_id}/replies/{reply_id}")
async def get_reply(request: Request, who: Reader, case_id: PathId, reply_id: PathId):
    return ok(request, await read_reply(who, case_id, reply_id), "답변 상태 조회를 완료했습니다.")


@router.post("/{case_id}/resolution")
async def post_resolution(request: Request, who: Writer, case_id: PathId, body: ResolutionIn, key: OptionalKey = None):
    return ok(request, await resolve(who, case_id, body, key, await fingerprint(request)), "문의 완료 처리를 완료했습니다.")


@router.post("/{case_id}/reopen")
async def post_reopen(request: Request, who: Writer, case_id: PathId, body: ReopenIn, key: OptionalKey = None):
    return ok(request, await reopen(who, case_id, body, key, await fingerprint(request)), "문의 재개를 완료했습니다.")
