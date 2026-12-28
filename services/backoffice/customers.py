"""운영자의 고객 검색과 고객별 이력(O02). 업무 자료는 바꾸지 않고 읽기만 하며, 상세와 이력은 조회마다 감사를 한 줄 남긴다.

권한은 두 번 본다. 앞단의 allowed가 먼저 거르고, 조회하는 트랜잭션에서 운영자 → 세션 순으로 잠근 뒤 다시 확인한다.
잠금을 얻은 뒤에는 조회가 끝날 때까지 역할 회수와 세션 폐기가 끼어들지 못한다. 시간이 지나 만료되는 것만 끝내기 직전에 한 번 더 본다.
"""
import datetime as dt
import re
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal, NamedTuple

from fastapi import APIRouter, Depends, Query, Request
from psycopg import AsyncConnection
from psycopg.errors import SerializationFailure
from pydantic import ConfigDict

from accounts.customer import unpaid_amount
from backoffice.schemas import Page, PathId, PeriodQuery
from backoffice.service import TRIP, TRIPS, _matching, _trip_view
from core.audit import audit
from core.auth import unauthorized
from core.db import db
from core.http import ApiError, ok, text, utc_z
from core.pages import read_page
from core.permissions import PERMISSIONS, allowed
from payments.admin_views import ORDER, ORDERS
from payments.views import fetch_page
from support.admin_cases import ITEM, LINKS, _view

CUSTOMER = "m.member_id, m.member_no, m.name, m.phone, m.status, m.joined_at"
RODE = "p.status in ('BOARDED', 'ALIGHTED')"
IN_PARTY = "exists (select 1 from party_members g where g.party_id = c.party_id and g.member_id = %s and g.invite_status = 'ACCEPTED')"
# 재배차 여부는 거쳐 간 운행의 수로만 정한다. 아래 예약·칸 조인의 줄 수나 지금 붙은 운행에 따라 바뀌지 않는다
CALL = """c.call_id, c.call_no,
    (select g.member_id from party_members g where g.party_id = c.party_id and g.role = 'REPRESENTATIVE' and g.invite_status = 'ACCEPTED'
      order by g.invite_seq, g.participant_id limit 1),
    coalesce(k.headcount, (select count(*) from party_members g where g.party_id = c.party_id and g.invite_status = 'ACCEPTED')),
    c.mode, c.status, coalesce(v.zone_name, w.name), v.driver_id, v.trip_id,
    (select count(distinct y.trip_id) > 1 from trip_parties y where y.call_id = c.call_id), c.requested_at"""
# 다시 배차된 호출은 지금 타고 있는(떠나지 않은) 운행, 없으면 마지막 운행 하나만 붙인다
CALLS = f"""from calls c left join call_conditions k using (call_id) left join zones w on w.zone_id = k.zone_id
    left join lateral (
      select t.trip_id, s.driver_id, z.name as zone_name from trip_parties y join trips t using (trip_id) join shifts s using (shift_id)
      left join reservations r on r.proposal_id = t.final_proposal_id left join bays b on b.bay_id = r.bay_id left join zones z on z.zone_id = b.zone_id
      where y.call_id = c.call_id order by y.left_at is not null, t.assigned_at desc, t.trip_no desc limit 1) v on true
    where {IN_PARTY}"""
RIDES = f"""{TRIPS} where exists (
      select 1 from trip_parties y join trip_passengers p using (trip_party_id) join party_members g using (participant_id)
      where y.trip_id = t.trip_id and g.member_id = %s and g.invite_status = 'ACCEPTED' and {RODE})"""
# 분담금은 이 고객이 그 주문의 일행으로 탄 것만 붙인다. 동승자나 다른 주문의 분담금은 붙지 않는다
MY_ORDERS = f"""{ORDERS} left join lateral (
      select h.share_id, h.amount from order_shares h join trip_passengers p using (ride_id) join party_members g using (participant_id)
      where h.order_id = o.order_id and p.trip_party_id = o.trip_party_id and g.party_id = c.party_id
        and g.member_id = %s and g.invite_status = 'ACCEPTED' order by h.share_id limit 1) mine on true
    where {IN_PARTY}"""
MY_ORDER = {**ORDER, "my_share_id": "mine.share_id", "my_share_amount_krw": "mine.amount"}
# 신고 대상은 탑승 하나만 가리키는 SUBJECT 연결로만 정한다. 운행·결제 연결이나 둘 이상을 함께 가리키는 연결은 누구를 신고했는지 말해 주지 않는다
RELATIONS = {
    "REPORTER": "c.member_id = %s",
    "SUBJECT": f"""exists (select 1 from case_links l join trip_passengers p on p.ride_id = l.ride_id join party_members g using (participant_id)
      where l.case_id = c.case_id and l.relation = 'SUBJECT' and num_nonnulls({', '.join(f'l.{column}' for column in LINKS.values())}) = 1
        and g.member_id = %s)"""}


class CustomerQuery(Page):
    """가입일은 한국 날짜이고 끝 날짜도 들어간다. 모르는 조건을 무시하면 전체 고객이 나오므로 거절한다."""
    model_config = ConfigDict(extra="forbid")
    keyword: text(50, 0) | None = None
    phone_last4: str | None = None
    status: Literal["ACTIVE", "SUSPENDED", "WITHDRAWN"] | None = None
    joined_from: dt.date | None = None
    joined_to: dt.date | None = None


class CaseQuery(PeriodQuery):
    relation: Literal["REPORTER", "SUBJECT"] | None = None


class Who(NamedTuple):
    operator_id: str
    session_id: str
    permissions: tuple[str, ...]
    path: str


class _Changed(RuntimeError):
    """운영자나 세션이 잠금을 기다리는 사이 바뀌었다. 새로 읽어야 한다."""


class _Denied(Exception):
    def __init__(self, permission: str):
        super().__init__(permission)
        self.permission = permission


_customer_reader = allowed("CUSTOMER_READ")


def _who(permission: str | None = None):
    """CUSTOMER_READ를 먼저 본다. 거기서 막히면 다음 권한은 확인하지 않아 거부 감사도 한 줄이다."""
    more = allowed(permission) if permission else _customer_reader

    async def who(request: Request, operator_id: Annotated[str, Depends(_customer_reader)], _: Annotated[str, Depends(more)]) -> Who:
        needed = ("CUSTOMER_READ", permission) if permission else ("CUSTOMER_READ",)
        return Who(operator_id, request.state.session_id, needed, request.url.path)
    return who


CustomerReader = Annotated[Who, Depends(_who())]
TripReader = Annotated[Who, Depends(_who("TRIP_READ"))]
PaymentReader = Annotated[Who, Depends(_who("PAYMENT_READ"))]
CaseReader = Annotated[Who, Depends(_who("CASE_READ"))]


async def _check_expiry(conn: AsyncConnection, expires_at: dt.datetime) -> None:
    if not (await (await conn.execute("select clock_timestamp() < %s", (expires_at,))).fetchone())[0]:
        raise unauthorized()


async def _authorize(conn: AsyncConnection, who: Who) -> dt.datetime:
    """운영자와 세션을 잠그고 지금도 볼 수 있는지 확인한다. 세션의 만료 시각을 준다."""
    try:
        operator = await (await conn.execute("select status, role from operators where operator_id = %s for share", (who.operator_id,))).fetchone()
        session = await (await conn.execute(
            "select status, revoked_at, expires_at from admin_sessions where admin_session_id = %s and operator_id = %s for share",
            (who.session_id, who.operator_id))).fetchone()
    except SerializationFailure:
        raise _Changed from None
    if not operator or operator[0] != "ACTIVE" or not session or session[0] != "AUTHENTICATED" or session[1]:
        raise unauthorized()
    await _check_expiry(conn, session[2])
    for permission in who.permissions:
        if permission not in PERMISSIONS.get(operator[1], []):
            raise _Denied(permission)
    return session[2]


async def _read(who: Who, work: Callable[[AsyncConnection], Awaitable[dict]]) -> dict:
    """권한 확인, 감사, 조회를 한 시점의 한 트랜잭션에서 한다. 하나라도 실패하면 모두 되돌리고 자료를 주지 않는다.

    권한을 확인하는 사이 운영자나 세션이 바뀌었을 때만 새 시점에서 한 번 더 확인한다. 이때는 아직 감사도 조회도 하지 않았다.
    조회 조건의 뜻은 work의 첫머리에서 본다. 먼저 보면 이미 끝난 세션에 401 대신 400을 준다.
    """
    async with db.connection() as conn:
        for is_last in (False, True):
            try:
                async with conn.transaction():
                    await conn.execute("set transaction isolation level repeatable read")
                    expires_at = await _authorize(conn, who)
                    try:
                        data = await work(conn)
                    except ApiError:
                        await _check_expiry(conn, expires_at)  # 그사이 만료됐으면 다른 오류보다 401이 먼저다
                        raise
                    await _check_expiry(conn, expires_at)
                return data
            except _Changed:
                if is_last:
                    raise
            except _Denied as e:
                async with conn.transaction():  # 조회는 되돌렸으므로 거부 기록은 따로 저장한다
                    await audit(conn, who.operator_id, e.permission, "DENIED", "API", who.path[:200], "FAILED", "PERMISSION_DENIED")
                raise ApiError(403, "PERMISSION_DENIED", "이 작업을 할 권한이 없습니다.") from None


async def _open(conn: AsyncConnection, who: Who, customer_id: str, action: str) -> None:
    if not await (await conn.execute("select 1 from members where member_id = %s", (customer_id,))).fetchone():
        raise ApiError(404, "CUSTOMER_NOT_FOUND", "고객을 찾을 수 없습니다.")
    await audit(conn, who.operator_id, action, None, "CUSTOMER", customer_id)


def _period(column: str, query: PeriodQuery) -> tuple[str, list]:
    if query.start and query.to and query.start >= query.to:
        raise ApiError(400, "INVALID_REQUEST", "조회 기간을 확인해 주세요.")
    return _matching((f"{column} >= %s", query.start), (f"{column} < %s", query.to))


def _customer_view(row: tuple) -> dict:
    return {"customer_id": row[0], "customer_no": f"U-{row[1]:04d}", "display_name": row[2],
            "phone": row[3] and f"{row[3][:3]}-****-{row[3][-4:]}", "status": row[4], "joined_at": utc_z(row[5])}


def _customer_no(keyword: str) -> str | None:
    found = re.fullmatch(r"(?:[Uu]-?)?0*([0-9]+)", keyword)
    return found and found[1]


async def search_customers(who: Who, query: CustomerQuery) -> dict:
    async def work(conn):
        if query.phone_last4 is not None and not re.fullmatch(r"[0-9]{4}", query.phone_last4):
            raise ApiError(400, "INVALID_PHONE_LAST4", "연락처는 숫자 4자리로 검색해 주세요.")
        if query.joined_from and query.joined_to and query.joined_from > query.joined_to:
            raise ApiError(400, "INVALID_REQUEST", "가입 기간을 확인해 주세요.")
        where, values = _matching(
            ("right(m.phone, 4) = %s", query.phone_last4), ("m.status = %s", query.status),
            ("m.joined_at >= (%s::date::timestamp at time zone 'Asia/Seoul')", query.joined_from),
            ("m.joined_at < ((%s::date + 1)::timestamp at time zone 'Asia/Seoul')", query.joined_to))
        if keyword := (query.keyword or "").replace(" ", ""):
            where += " and (m.member_no::text = %s or position(%s in replace(m.name, ' ', '')) > 0)"
            values += [_customer_no(keyword), keyword]
        return await read_page(conn, query.page, query.size, CUSTOMER, f"from members m where true{where}", values,
                               "m.joined_at desc, m.member_id", _customer_view)
    return await _read(who, work)


async def read_customer(who: Who, customer_id: str) -> dict:
    async def work(conn):
        await _open(conn, who, customer_id, "CUSTOMER_READ")
        row = await (await conn.execute(
            f"select {CUSTOMER}, m.phone_verified, m.identity_verified from members m where m.member_id = %s", (customer_id,))).fetchone()
        ride = await (await conn.execute(
            "select t.trip_id from trip_passengers p join party_members g using (participant_id)"
            " join trip_parties y using (trip_party_id) join trips t using (trip_id)"
            f" where g.member_id = %s and g.invite_status = 'ACCEPTED' and {RODE}"
            " order by p.boarded_at desc nulls last, t.assigned_at desc, t.trip_id limit 1", (customer_id,))).fetchone()
        sanction = await (await conn.execute(
            "select sanction_id from sanctions where member_id = %s and status = 'ACTIVE' and revoked_at is null"
            " and starts_at <= now() and (ends_at is null or ends_at > now()) order by starts_at desc, sanction_id limit 1", (customer_id,))).fetchone()
        return {**_customer_view(row), "phone_verified": row[6], "identity_verified": row[7], "last_trip_id": ride and ride[0],
                "unpaid_amount_krw": await unpaid_amount(conn, customer_id), "active_sanction_id": sanction and sanction[0]}
    return await _read(who, work)


def _call_view(row: tuple) -> dict:
    return {"call_id": row[0], "call_no": f"C-{row[1]:04d}", "representative_customer_id": row[2], "headcount": row[3], "mode": row[4],
            "status": row[5], "zone_name": row[6], "driver_id": row[7], "trip_id": row[8], "is_reassigned": row[9], "requested_at": utc_z(row[10])}


async def read_calls(who: Who, customer_id: str, query: PeriodQuery) -> dict:
    async def work(conn):
        where, values = _period("c.requested_at", query)
        await _open(conn, who, customer_id, "CUSTOMER_CALLS_READ")
        return await read_page(conn, query.page, query.size, CALL, CALLS + where, [customer_id, *values], "c.requested_at desc, c.call_id", _call_view)
    return await _read(who, work)


async def read_trips(who: Who, customer_id: str, query: PeriodQuery) -> dict:
    async def work(conn):
        where, values = _period("t.assigned_at", query)
        await _open(conn, who, customer_id, "CUSTOMER_TRIPS_READ")
        return await read_page(conn, query.page, query.size, TRIP, RIDES + where, [customer_id, *values], "t.assigned_at desc, t.trip_id", _trip_view)
    return await _read(who, work)


async def read_orders(who: Who, customer_id: str, query: PeriodQuery) -> dict:
    """일행 전체의 금액에 이 고객의 분담금을 더한다. 타지 않아 분담금이 없으면 0원이 아니라 null이다."""
    async def work(conn):
        where, values = _period("o.created_at", query)
        await _open(conn, who, customer_id, "CUSTOMER_ORDERS_READ")
        return await fetch_page(conn, query, MY_ORDER, MY_ORDERS + where, [customer_id, customer_id, *values], "o.created_at desc, o.order_id")
    return await _read(who, work)


async def read_cases(who: Who, customer_id: str, query: CaseQuery) -> dict:
    """직접 접수했거나 신고 대상으로 지목된 문의. 둘 다이면 한 줄이고, 관계를 고르지 않았을 때는 접수자로 보인다."""
    relations = [RELATIONS[query.relation]] if query.relation else list(RELATIONS.values())

    async def work(conn):
        where, values = _period("c.created_at", query)
        await _open(conn, who, customer_id, "CUSTOMER_CASES_READ")
        return await read_page(conn, query.page, query.size, ITEM, f"from cases c where ({' or '.join(relations)}){where}",
                               [customer_id] * len(relations) + values, "c.created_at desc, c.case_id",
                               lambda row: {**_view(row), "relation": query.relation or ("REPORTER" if row[5] == customer_id else "SUBJECT")})
    return await _read(who, work)


router = APIRouter(prefix="/api/v1/admin/customers")


@router.get("")
async def get_customers(request: Request, who: CustomerReader, query: Annotated[CustomerQuery, Query()]):
    return ok(request, await search_customers(who, query), "고객 검색을 완료했습니다.")


@router.get("/{customer_id}")
async def get_customer(request: Request, who: CustomerReader, customer_id: PathId):
    return ok(request, await read_customer(who, customer_id), "고객 상세 조회를 완료했습니다.")


@router.get("/{customer_id}/calls")
async def get_calls(request: Request, who: TripReader, customer_id: PathId, query: Annotated[PeriodQuery, Query()]):
    return ok(request, await read_calls(who, customer_id, query), "고객 호출 이력 조회를 완료했습니다.")


@router.get("/{customer_id}/trips")
async def get_trips(request: Request, who: TripReader, customer_id: PathId, query: Annotated[PeriodQuery, Query()]):
    return ok(request, await read_trips(who, customer_id, query), "고객 운행 이력 조회를 완료했습니다.")


@router.get("/{customer_id}/orders")
async def get_orders(request: Request, who: PaymentReader, customer_id: PathId, query: Annotated[PeriodQuery, Query()]):
    return ok(request, await read_orders(who, customer_id, query), "고객 주문 이력 조회를 완료했습니다.")


@router.get("/{customer_id}/cases")
async def get_cases(request: Request, who: CaseReader, customer_id: PathId, query: Annotated[CaseQuery, Query()]):
    return ok(request, await read_cases(who, customer_id, query), "고객 문의·신고 이력 조회를 완료했습니다.")
