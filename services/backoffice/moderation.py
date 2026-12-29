"""운영 콘솔의 이상 징후, 제재 이력, 이의 신청 조회."""
from collections.abc import Callable
from typing import Annotated, Literal, Self

from fastapi import APIRouter, Depends, Query, Request
from pydantic import ConfigDict, model_validator

from backoffice.schemas import PeriodQuery
from core.db import db
from core.http import ok, text, utc_z
from core.pages import read_page
from core.permissions import allowed

router = APIRouter(prefix="/api/v1")
Reader = Annotated[str, Depends(allowed("SANCTION_READ"))]
Target = Literal["CUSTOMER", "DRIVER"]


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


# 만료 배치 실행 여부에 관계없이 종료 시각 이후에는 EXPIRED로 조회한다.
TARGET = "case when member_id is not null then 'CUSTOMER' when driver_id is not null then 'DRIVER' end"
# read_page의 건수와 목록이 같은 트랜잭션 시작 시각을 기준으로 만료를 판단한다.
STATUS = "case when status = 'ACTIVE' and ends_at <= transaction_timestamp() then 'EXPIRED' else status end"
SANCTION = f"sanction_id, source_type, member_id, driver_id, action, {STATUS}, reason, signal_id, operator_id, starts_at, ends_at"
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
