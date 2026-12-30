"""운영자 징후·제재·재심과 승객 본인 이용 제한. 조치는 계정 상태와 분리한다.

쓰기의 잠금 순서: 멱등 키 → 계정 → 세션 → 업무 행. 호출·예약 접수도 키를 먼저 잡고 회원을 잠그므로 같은 키가 겹쳐도 서로 물리지 않는다.
업무 행은 징후 → 제재 대상, 이의는 원제재 → 이의 신청 순이다.
"""
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.security.utils import get_authorization_scheme_param
from psycopg import AsyncConnection
from pydantic import AwareDatetime, BaseModel, ConfigDict, field_validator, model_validator

from backoffice.schemas import PathId, PeriodQuery
from core.audit import audit
from core.auth import Customer, read_token, unauthorized
from core.db import db
from core.http import ApiError, ok, text, utc_z
from core.idempotency import IdempotencyKey, fingerprint, once
from core.outbox import add_event
from core.pages import read_page
from core.permissions import PERMISSIONS, allowed

router = APIRouter(prefix="/api/v1")
Reader = Annotated[str, Depends(allowed("SANCTION_READ"))]
Writer = Annotated[str, Depends(allowed("SANCTION_WRITE"))]
OptionalKey = Annotated[UUID | None, Header(alias="Idempotency-Key")]
Target = Literal["CUSTOMER", "DRIVER"]


# --- 요청 형식

class Period(PeriodQuery):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def valid_range(self) -> Self:
        if self.start and self.to and self.start >= self.to:
            raise ValueError("조회 종료 시각은 시작 시각 뒤여야 합니다.")
        return self


class TargetQuery(Period):
    target_type: Target | None = None
    target_id: text(50) | None = None


class SignalQuery(TargetQuery):
    status: Literal["NEW", "DISMISSED", "ACTIONED"] | None = None


class SanctionQuery(TargetQuery):
    sanction_id: text(50) | None = None
    status: Literal["ISSUED", "ACTIVE", "EXPIRED", "REVOKED"] | None = None
    action: Literal["WARNING", "SUSPENSION", "CALL_LIMIT"] | None = None


class AppealQuery(Period):
    sanction_id: text(50) | None = None
    status: Literal["RECEIVED", "UPHELD", "OVERTURNED"] | None = None


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ActionPeriod(Body):
    ends_at: AwareDatetime | None = None

    @field_validator("ends_at", mode="before")
    @classmethod
    def iso_timestamp(cls, value):
        if value is not None and (not isinstance(value, str) or "T" not in value):
            raise ValueError("종료 시각 형식이 잘못됐습니다.")
        return value

    def check_end(self, action: str) -> None:
        if (action == "SUSPENSION") != (self.ends_at is not None):
            raise ValueError("기간 정지일 때만 종료 시각이 필요합니다.")


class SignalDecision(ActionPeriod):
    decision: Literal["DISMISSED", "WARNING", "SUSPENSION"]
    evidence: text(2000)
    user_reason: text(2000) | None = None

    @model_validator(mode="after")
    def check_decision(self) -> Self:
        self.check_end(self.decision)
        if self.decision != "DISMISSED" and not self.user_reason:
            raise ValueError("조치 시 안내 사유가 필요합니다.")
        return self


class SanctionIn(ActionPeriod):
    signal_id: text(50)
    target_type: Target
    target_id: text(50)
    action: Literal["WARNING", "SUSPENSION"]
    reason: text(2000)

    @model_validator(mode="after")
    def check_action(self) -> Self:
        self.check_end(self.action)
        return self


class Revocation(Body):
    reason: text(2000)


class Grounds(Body):
    grounds: text(2000)


class AppealIn(Grounds):
    sanction_id: text(50)


class AppealDecision(Body):
    decision: Literal["UPHELD", "OVERTURNED"]
    result_reason: text(2000)


# --- 접근 확인과 쓰기

async def _one(conn: AsyncConnection, query: str, *values) -> tuple | None:
    return await (await conn.execute(query, values)).fetchone()


async def _now(conn: AsyncConnection) -> datetime:
    """잠금을 기다린 뒤의 시각. now()는 트랜잭션 시작에 멈춰 있다."""
    return (await _one(conn, "select clock_timestamp()"))[0]


async def _check_access(conn: AsyncConnection, request: Request, user: str, permission: str | None) -> None:
    """계정과 세션을 차례로 잠그고, 잠근 뒤의 상태와 시각으로 본다. permission이 없으면 승객이다.

    액세스 토큰은 갱신 세션보다 먼저 끝난다. 잠금을 기다리는 사이 끝났을 수 있어 요청에 실린 토큰도 잠근 뒤에 다시 읽는다.
    """
    if permission:
        account = await _one(conn, "select role from operators where operator_id = %s and status = 'ACTIVE' for share", user)
        session = "select expires_at from admin_sessions where admin_session_id = %s and operator_id = %s and revoked_at is null for share"
    else:
        account = await _one(conn, "select member_id from members where member_id = %s and status = 'ACTIVE' for share", user)
        session = "select expires_at from sessions where session_id = %s and member_id = %s and revoked_at is null for share"
    alive = account and await _one(conn, session, request.state.session_id, user)
    if not alive or alive[0] <= await _now(conn):
        raise unauthorized()
    _, token = get_authorization_scheme_param(request.headers.get("Authorization"))
    claims = read_token("admin" if permission else "customer", token)
    if (claims["sub"], claims["sid"]) != (user, request.state.session_id):
        raise unauthorized()
    if permission and permission not in PERMISSIONS.get(account[0], []):
        raise ApiError(403, "PERMISSION_DENIED", "이 작업을 할 권한이 없습니다.")


async def _write(request: Request, user: str, key: UUID | None, message: str, permission: str | None,
                 action: Callable[[AsyncConnection], Awaitable[Any]]) -> Any:
    async with db.connection() as conn, conn.transaction():
        async def work():
            await _check_access(conn, request, user, permission)
            return ok(request, await action(conn), message)
        try:
            response = await once(conn, user, key, await fingerprint(request), work) if key else await work()
        except ApiError:
            # 업무 오류도 지금 볼 수 있는 사람에게만 알린다. 안쪽 트랜잭션이 되돌려져 앞에서 잡은 잠금은 풀려 있다
            await _check_access(conn, request, user, permission)
            raise
        # 저장한 응답을 다시 줄 때와 처리하는 사이 만료된 때를 함께 거른다. 여기서 실패하면 키까지 모두 되돌린다
        await _check_access(conn, request, user, permission)
        return response


# --- 조회

# 만료 배치 실행 여부에 관계없이 종료 시각 이후에는 EXPIRED로 조회한다.
TARGET = "case when member_id is not null then 'CUSTOMER' when driver_id is not null then 'DRIVER' end"
# read_page의 건수와 목록이 같은 트랜잭션 시작 시각을 기준으로 만료를 판단한다.
STATUS = "case when status = 'ACTIVE' and ends_at <= transaction_timestamp() then 'EXPIRED' else status end"
SANCTION = f"sanction_id, source_type, member_id, driver_id, action, {STATUS}, reason, signal_id, operator_id, starts_at, ends_at"
# 쓰기는 잠금을 기다리는 사이 만료될 수 있어, 트랜잭션 시작이 아니라 잠근 뒤 실행한 문장의 시각으로 판단한다.
LOCKED_SANCTION = SANCTION.replace("transaction_timestamp()", "statement_timestamp()")
# 호출 접수는 시작 시각이 없는 제한도 막는다. 막힌 사람이 사유를 보고 이의를 낼 수 있게 같은 조건을 쓴다.
CURRENT = """status in ('ACTIVE', 'ISSUED') and revoked_at is null and (starts_at is null or starts_at <= statement_timestamp())
             and (ends_at is null or ends_at > statement_timestamp())"""
APPEAL = "a.appeal_id, a.sanction_id, s.member_id, a.grounds, a.status, a.received_at, a.reviewer_id, a.decided_at"


def signal_view(row: tuple) -> dict:
    signal_id, member, driver, data, status, raised = row
    info = data if isinstance(data, dict) else {}
    evidence = data if isinstance(data, list) else info.get("evidence", [])
    # 원본 JSON에는 검토 화면과 무관한 내부 필드가 있을 수 있다.
    items = [{field: item[field] for field in ("type", "id", "summary") if isinstance(item.get(field), str)}
             for item in evidence if isinstance(item, dict)] if isinstance(evidence, list) else []
    return {"signal_id": signal_id, "target_type": "CUSTOMER" if member else "DRIVER" if driver else None,
            "target_id": member or driver, "reason": info.get("reason") if isinstance(info.get("reason"), str) else "",
            "status": status, "raised_at": utc_z(raised), "evidence": [item for item in items if item]}


def _sanction_view(row: tuple) -> dict:
    sid, source, member, driver, action, status, reason, signal, operator, start, end = row
    return {"sanction_id": sid, "source_type": source, "target_type": "CUSTOMER" if member else "DRIVER",
            "target_id": member or driver, "action": action, "status": status, "reason": reason, "signal_id": signal,
            "operator_id": operator, "starts_at": start and utc_z(start), "ends_at": end and utc_z(end)}


def _appeal_view(row: tuple) -> dict:
    aid, sid, member, grounds, status, received, reviewer, decided = row
    return {"appeal_id": aid, "sanction_id": sid, "customer_id": member, "grounds": grounds, "status": status,
            "received_at": utc_z(received), "reviewer_id": reviewer, "decided_at": decided and utc_z(decided)}


async def _list(q: Period, fields: str, source: str, when: str, order: str, view: Callable[[tuple], dict], filters: list) -> dict:
    if isinstance(q, TargetQuery):
        filters = [*filters, (f"{TARGET} = %s", q.target_type), ("coalesce(member_id, driver_id) = %s", q.target_id)]
    filters = [*filters, (f"{when} >= %s", q.start), (f"{when} < %s", q.to)]
    used = [(clause, value) for clause, value in filters if value is not None]
    where = " where " + " and ".join(clause for clause, _ in used) if used else ""
    async with db.connection() as conn:
        return await read_page(conn, q.page, q.size, fields, source + where, [value for _, value in used], order, view)


@router.get("/admin/signals")
async def signals(request: Request, user: Reader, q: Annotated[SignalQuery, Query()]):
    page = await _list(q, "signal_id, member_id, driver_id, evidence, status, raised_at", "from signals", "raised_at",
                       "raised_at desc, signal_id", signal_view, [("status = %s", q.status)])
    return ok(request, page, "이상 징후 조회를 완료했습니다.")


@router.get("/admin/sanctions")
async def sanctions(request: Request, user: Reader, q: Annotated[SanctionQuery, Query()]):
    page = await _list(q, SANCTION, "from sanctions", "starts_at", "starts_at desc, sanction_id", _sanction_view,
                       [("sanction_id = %s", q.sanction_id), (f"{STATUS} = %s", q.status), ("action = %s", q.action)])
    return ok(request, page, "이용 제한 이력 조회를 완료했습니다.")


@router.get("/admin/appeals")
async def appeals(request: Request, user: Reader, q: Annotated[AppealQuery, Query()]):
    page = await _list(q, APPEAL, "from appeals a join sanctions s using (sanction_id)", "a.received_at", "a.received_at, a.appeal_id",
                       _appeal_view, [("a.sanction_id = %s", q.sanction_id), ("a.status = %s", q.status)])
    return ok(request, page, "이의 신청 조회를 완료했습니다.")


# --- 징후 판단과 제재 등록

async def _notify(conn: AsyncConnection, event: str, kind: str, item_id: str, member: str | None, driver: str | None, title: str) -> None:
    """수신자의 알림함에 원자적으로 기록한다. 신고 근거나 이의 신청 원문을 실시간 채널에 싣지 않는다."""
    dedupe = f"{event}:{item_id}"
    await add_event(conn, event, kind, item_id, {}, dedupe_key=dedupe)
    await conn.execute(
        "insert into notices (outbox_id, member_id, driver_id, category, title, target_type, target_id,"
        " channel, result, sent_at, recipient_dedupe_key)"
        " select outbox_id, %s, %s, 'CASE', %s, %s, %s, 'IN_APP', 'SENT', clock_timestamp(), %s"
        " from outbox where dedupe_key = %s on conflict (recipient_dedupe_key) do nothing",
        (member, driver, title, kind, item_id, dedupe, dedupe))


def _mismatch() -> ApiError:
    return ApiError(422, "SANCTION_TARGET_MISMATCH", "징후의 대상과 다릅니다.")


async def _decide_signal(conn: AsyncConnection, operator: str, signal_id: str, body: SignalDecision | SanctionIn) -> dict:
    """두 진입점이 함께 쓴다. 징후를 먼저 잠그고 그 뒤의 상태로 판단하므로, 동시에 처리해도 한 조치만 생긴다."""
    if not await _one(conn, "select 1 from signals where signal_id = %s for update", signal_id):
        raise ApiError(404, "SIGNAL_NOT_FOUND", "이상 징후를 찾을 수 없습니다.")
    member, driver, status, reporter, reporting_driver, exists = await _one(
        conn, "select g.member_id, g.driver_id, g.status, c.member_id, c.driver_id, exists (select 1 from sanctions where signal_id = g.signal_id)"
              " from signals g left join cases c using (case_id) where g.signal_id = %s", signal_id)
    direct = isinstance(body, SanctionIn)
    if status != "NEW" or exists:
        if direct and (exists or status == "ACTIONED"):
            raise ApiError(409, "SANCTION_ALREADY_EXISTS", "이미 조치한 징후입니다.")
        raise ApiError(409, "SIGNAL_ALREADY_DECIDED", "이미 처리한 징후입니다.")
    if not direct and body.decision == "DISMISSED":
        await conn.execute("update signals set status = 'DISMISSED' where signal_id = %s", (signal_id,))
        await audit(conn, operator, "SIGNAL_DISMISS", "CHANGE", "SIGNAL", signal_id, reason=body.evidence,
                    before={"status": "NEW"}, after={"status": "DISMISSED"})
        return {"signal_id": signal_id, "status": "DISMISSED", "sanction_id": None}

    if bool(member) == bool(driver) or (member and member == reporter) or (driver and driver == reporting_driver):
        raise _mismatch()
    if direct:
        if (body.target_type, body.target_id) != ("CUSTOMER" if member else "DRIVER", member or driver):
            raise _mismatch()
        # 운영자 전용 사유에 신고자 정보가 있을 수 있다. 별도 안내 문구가 없는 경로에서는 원문을 노출하지 않는다.
        action, reason = body.action, body.reason
        user_reason = "운영자의 경고 조치" if action == "WARNING" else "운영자의 기간 정지 조치"
    else:
        action, reason, user_reason = body.decision, body.evidence, body.user_reason

    # 호출·예약 접수는 회원을 잠근 뒤 제재를 확인한다. 같은 줄을 잠가 접수와 조치의 앞뒤를 정한다.
    if member:
        await conn.execute("select 1 from members where member_id = %s for no key update", (member,))
    else:
        await conn.execute("select 1 from drivers where driver_id = %s for no key update", (driver,))
    start = await _now(conn)
    if body.ends_at and body.ends_at <= start:
        raise ApiError(400, "INVALID_REQUEST", "정지 종료 시각은 현재 시각보다 늦어야 합니다.")
    state = "ISSUED" if action == "WARNING" else "ACTIVE"
    sanction = _sanction_view(await _one(
        conn, "insert into sanctions (signal_id, operator_id, member_id, driver_id, source_type, action, status, reason, user_reason, starts_at, ends_at)"
              f" values (%s, %s, %s, %s, 'MANUAL', %s, %s, %s, %s, %s, %s) returning {LOCKED_SANCTION}",
        signal_id, operator, member, driver, action, state, reason, user_reason, start, body.ends_at))
    sid = sanction["sanction_id"]
    await conn.execute("update signals set status = 'ACTIONED' where signal_id = %s", (signal_id,))
    await audit(conn, operator, "SANCTION_CREATE", "CHANGE", "SANCTION", sid, after={"signal_id": signal_id, "action": action, "status": state})
    # 기사의 정지는 기록만 한다. 배차를 막는 일은 배차 담당이라 이용이 멈췄다고 알리지 않는다
    result = "경고가 등록됐습니다." if action == "WARNING" else "기간 정지 조치가 등록됐습니다." if driver else "이용이 일시 정지됐습니다."
    how = "고객센터에서 이의를 신청할 수 있습니다." if driver else "이용 제한 화면에서 이의를 신청할 수 있습니다."
    await _notify(conn, "sanction.issued", "SANCTION", sid, member, driver, f"{result} {how}")
    return sanction if direct else {"signal_id": signal_id, "status": "ACTIONED", "sanction_id": sid}


@router.post("/admin/signals/{signal_id}/decisions")
async def decide_signal(request: Request, user: Writer, signal_id: PathId, body: SignalDecision, key: IdempotencyKey):
    return await _write(request, user, key, "이상 징후 판단을 완료했습니다.", "SANCTION_WRITE",
                        lambda conn: _decide_signal(conn, user, signal_id, body))


@router.post("/admin/sanctions", status_code=201)
async def issue(request: Request, user: Writer, body: SanctionIn, key: IdempotencyKey):
    return await _write(request, user, key, "경고·정지 등록을 완료했습니다.", "SANCTION_WRITE",
                        lambda conn: _decide_signal(conn, user, body.signal_id, body))


# --- 철회

async def _lock_sanction(conn: AsyncConnection, sid: str, member: str | None = None, *, current_only: bool = False) -> dict:
    missing = (ApiError(404, "RESTRICTION_NOT_FOUND", "이용 제한을 찾을 수 없습니다.") if member
               else ApiError(404, "SANCTION_NOT_FOUND", "조치를 찾을 수 없습니다."))
    if not await _one(conn, "select 1 from sanctions where sanction_id = %s and (%s::text is null or member_id = %s) for update", sid, member, member):
        raise missing
    # 잠금을 기다리는 동안 시작·종료 시각을 지날 수 있다. 접수·수동 철회는 본인 조회와 같은 조건을 쓴다.
    *row, is_current = await _one(conn, f"select {LOCKED_SANCTION}, {CURRENT} from sanctions where sanction_id = %s", sid)
    sanction = _sanction_view(tuple(row))
    if current_only and not is_current:
        if member:
            raise missing
        is_ended = sanction["status"] in ("REVOKED", "EXPIRED")
        raise ApiError(409, "INVALID_SANCTION_STATUS", "이미 끝난 조치입니다." if is_ended else "현재 적용 중인 조치가 아닙니다.")
    return sanction


async def _revoke(conn: AsyncConnection, operator: str, original: dict, reason: str) -> dict:
    sid = original["sanction_id"]
    revoked_at, = await _one(
        conn, "update sanctions set status = 'REVOKED', revoked_at = clock_timestamp() where sanction_id = %s returning revoked_at", sid)
    await audit(conn, operator, "SANCTION_REVOKE", "CHANGE", "SANCTION", sid, reason=reason,
                before={"status": original["status"]}, after={"status": "REVOKED"})
    return {**original, "status": "REVOKED", "revoked_at": utc_z(revoked_at)}


async def _revoke_manual(conn: AsyncConnection, operator: str, sid: str, reason: str) -> dict:
    sanction = await _lock_sanction(conn, sid, current_only=True)
    if sanction["source_type"] != "MANUAL":
        raise ApiError(409, "INVALID_SANCTION_STATUS", "적용 중인 경고나 정지만 철회할 수 있습니다.")
    return await _revoke(conn, operator, sanction, reason)


@router.post("/admin/sanctions/{sanction_id}/revocation")
async def revoke(request: Request, user: Writer, sanction_id: PathId, body: Revocation, key: OptionalKey = None):
    return await _write(request, user, key, "경고 철회·정지 해제를 완료했습니다.", "SANCTION_WRITE",
                        lambda conn: _revoke_manual(conn, user, sanction_id, body.reason))


# --- 이의 접수와 재심

async def _receive(conn: AsyncConnection, sid: str, grounds: str, *, member: str | None = None, operator: str | None = None) -> dict:
    # 심사 중에 조치가 철회·만료돼도 중복 접수로 답한다. 소유자를 확인하고 잠근 뒤, 적용 중인지는 심사 건이 없을 때만 본다.
    await _lock_sanction(conn, sid, member)
    if await _one(conn, "select 1 from appeals where sanction_id = %s and status = 'RECEIVED'", sid):
        raise ApiError(409, "APPEAL_ALREADY_EXISTS", "이미 심사 중인 이의 신청이 있습니다.")
    sanction = await _lock_sanction(conn, sid, member, current_only=True)
    aid, received = await _one(
        conn, "insert into appeals (sanction_id, grounds, received_at) values (%s, %s, clock_timestamp()) returning appeal_id, received_at", sid, grounds)
    if member:
        return {"appeal_id": aid, "status": "RECEIVED", "received_at": utc_z(received)}
    await audit(conn, operator, "APPEAL_CREATE", "CHANGE", "APPEAL", aid, after={"sanction_id": sid, "status": "RECEIVED"})
    customer = sanction["target_id"] if sanction["target_type"] == "CUSTOMER" else None
    return _appeal_view((aid, sid, customer, grounds, "RECEIVED", received, None, None))


@router.post("/admin/appeals", status_code=201)
async def submit(request: Request, user: Writer, key: IdempotencyKey, body: AppealIn):
    return await _write(request, user, key, "이의 신청 대신 접수를 완료했습니다.", "SANCTION_WRITE",
                        lambda conn: _receive(conn, body.sanction_id, body.grounds, operator=user))


@router.post("/customer/me/restrictions/{restriction_id}/appeals", status_code=201)
async def challenge(request: Request, user: Customer, restriction_id: PathId, body: Grounds, key: OptionalKey = None):
    return await _write(request, user, key, "이용 제한 이의 신청을 완료했습니다.", None,
                        lambda conn: _receive(conn, restriction_id, body.grounds, member=user))


async def _review(conn: AsyncConnection, operator: str, aid: str, body: AppealDecision) -> dict:
    found = await _one(conn, "select sanction_id from appeals where appeal_id = %s", aid)
    if not found:
        raise ApiError(404, "APPEAL_NOT_FOUND", "이의 신청을 찾을 수 없습니다.")
    sid, = found
    # 신규 접수와 같은 순서로 잠근다. 철회·재심이 겹쳐도 최초 철회 이력은 보존한다.
    original = await _lock_sanction(conn, sid)
    status, = await _one(conn, "select status from appeals where appeal_id = %s for update", aid)
    if status != "RECEIVED":
        raise ApiError(409, "APPEAL_ALREADY_DECIDED", "이미 결정한 이의 신청입니다.")
    if original["operator_id"] == operator:
        raise ApiError(403, "SAME_REVIEWER_NOT_ALLOWED", "처음 조치한 담당자는 재심할 수 없습니다.")
    if body.decision == "OVERTURNED" and original["status"] != "REVOKED":
        original = await _revoke(conn, operator, original, body.result_reason)
    elif body.decision == "UPHELD" and original["status"] == "REVOKED":
        raise ApiError(409, "INVALID_SANCTION_STATUS", "이미 철회된 조치입니다.")
    row = await _one(
        conn, "update appeals a set reviewer_id = %s, status = %s, result_reason = %s, decided_at = clock_timestamp()"
              f" from sanctions s where a.sanction_id = s.sanction_id and a.appeal_id = %s returning {APPEAL}",
        operator, body.decision, body.result_reason, aid)
    await audit(conn, operator, "APPEAL_DECIDE", "CHANGE", "APPEAL", aid,
                before={"status": status}, after={"status": body.decision, "sanction_id": sid})
    member = row[2]
    driver = original["target_id"] if not member else None
    title = "이의 신청이 받아들여져 조치를 철회했습니다." if body.decision == "OVERTURNED" else "이의 신청 심사 결과 원래 조치를 유지합니다."
    await _notify(conn, "appeal.decided", "APPEAL", aid, member, driver, title)
    return {**_appeal_view(row), "sanction_status": original["status"]}


@router.post("/admin/appeals/{appeal_id}/decisions")
async def review(request: Request, user: Writer, appeal_id: PathId, body: AppealDecision, key: IdempotencyKey):
    return await _write(request, user, key, "이의 신청 재심을 완료했습니다.", "SANCTION_WRITE",
                        lambda conn: _review(conn, user, appeal_id, body))


# --- 승객 본인 조회

@router.get("/customer/me/restrictions")
async def restrictions(request: Request, user: Customer):
    # reason은 내부 기록이다. 안내 사유가 없으면 원문 대신 정해 둔 문구를 보인다. AUTO는 당일 자진 취소 제한이다(0006)
    async with db.connection() as conn:
        rows = await (await conn.execute(
            f"""select s.sanction_id, s.source_type, s.action,
                      coalesce(s.user_reason, case when s.source_type = 'AUTO' then '당일 자진 취소에 따른 자동 호출 제한' else '운영자 조치' end),
                      s.starts_at, s.ends_at,
                      (select a.status from appeals a where a.sanction_id = s.sanction_id
                       order by a.received_at desc, a.appeal_id desc limit 1)
               from sanctions s where s.member_id = %s and {CURRENT}
               order by s.starts_at desc, s.sanction_id""", (user,))).fetchall()
    items = [{"restriction_id": sid, "source_type": source, "action": action, "reason": reason,
              "starts_at": start and utc_z(start), "ends_at": end and utc_z(end), "appeal_status": appeal}
             for sid, source, action, reason, start, end, appeal in rows]
    return ok(request, {"items": items}, "이용 제한 조회를 완료했습니다.")
