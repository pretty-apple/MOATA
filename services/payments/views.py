"""결제·정산 조회. 승객은 자기 몫만, 기사는 자기 운행만 본다."""

from datetime import date, datetime, time

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from accounts.customer import KOREA
from backoffice.schemas import Page
from core.db import db
from core.http import ApiError, utc_z
from core.pages import read_page
from payments.schemas import DriverTripQuery, TripQuery

PAYMENT = """select p.payment_id, p.share_id, p.attempt_no, p.payment_type,
    p.previous_payment_id, p.amount as amount_krw, p.method_label, p.status,
    p.requested_at, p.approved_at, p.fail_reason,
    (select coalesce(sum(amount), 0)::int from refunds where payment_id = p.payment_id
        and status = 'REFUNDED') as refunded_krw,
    case when p.status = 'APPROVED' then p.amount - (select coalesce(sum(amount),
        0)::int from refunds where payment_id = p.payment_id and status not in
        ('REJECTED', 'FAILED')) else 0 end as refundable_krw
    from payments p"""
PAID = (
    "payment_id",
    "share_id",
    "payment_type",
    "amount_krw",
    "method_label",
    "status",
    "requested_at",
    "approved_at",
    "fail_reason",
)
TRIP_NO = (  # 운영자 화면의 운행 번호와 같다
    "'T-' || lpad(t.trip_no::text, greatest(4, length(t.trip_no::text)), '0')"
)
RIDDEN = {  # 기사에게 보여 주는 운행 한 줄
    "trip_no": TRIP_NO,
    "origin_name": (
        "(select name from trip_stops where trip_id = t.trip_id order by sequence"
        " limit 1)"
    ),
    "destination_name": (
        "(select name from trip_stops where trip_id = t.trip_id order by sequence"
        " desc limit 1)"
    ),
    "passenger_count": (
        # 단독은 대표 한 명만 저장하므로 신청 인원으로 센다
        "(select coalesce(sum(case when c.mode = 'SOLO' then coalesce(k.headcount, 1)"
        " else 1 end), 0)::int from trip_passengers p join trip_parties y using"
        " (trip_party_id) join calls c on c.call_id = y.call_id left join"
        " call_conditions k on k.call_id = y.call_id where y.trip_id = t.trip_id and"
        " p.status in ('BOARDED', 'ALIGHTED'))"
    ),
    "started_at": "t.started_at",
    "ended_at": "t.ended_at",
}
# 쿠폰과 포인트를 뺀 금액이 payable이다. effective는 정정한 뒤의 분담금이고 할인 전
# 금액이다
SHARE = """select s.share_id, s.order_id, s.ride_id, tp.trip_id, m.member_id as
    customer_id, c.mode, s.amount as amount_krw,
    s.effective_amount + b.coupon + b.point as effective_amount_krw,
    b.coupon as coupon_discount_krw, b.point as point_discount_krw, s.booking_fee as
        booking_fee_krw, s.cancel_fee as cancel_fee_krw, s.effective_amount as
        payable_amount_krw,
    s.status, s.settlement_status, s.billing_hold as is_billing_held,
        coalesce((s.basis->>'before_cap')::int, s.amount) - s.amount as
        cap_adjustment_krw
    from order_shares s join orders o on o.order_id = s.order_id join trip_parties tp on
        tp.trip_party_id = o.trip_party_id join calls c on c.call_id = tp.call_id
    join trip_passengers r on r.ride_id = s.ride_id join party_members m on
        m.participant_id = r.participant_id
    cross join lateral (select coalesce(-sum(amount) filter (where kind = 'COUPON'),
        0)::int as coupon, coalesce(-sum(amount) filter (where kind = 'POINT'), 0)::int
        as point
      from benefit_entries e where e.share_id = s.share_id and s.status <> 'VOIDED'
      and action = 'RESERVE'
      and not exists (select 1 from benefit_entries where prior_entry_id = e.entry_id
          and action = 'RELEASE')) b"""
MINE = (
    "from order_shares s join orders o using (order_id) join trip_passengers r using"
    " (ride_id) join party_members m using (participant_id) join trip_parties tp on"
    " tp.trip_party_id = o.trip_party_id join trips t using (trip_id)"
)


def _serialize(row: dict) -> dict:
    return {
        name: utc_z(value) if isinstance(value, datetime) else value
        for name, value in row.items()
    }


def build_money_sql(where: str) -> str:
    """결제사에서 승인된 돈과 돌려준 돈.

    카드를 바꾸면 옛 승인도 더해지고, 취소되면 돌려준 돈에도 더해진다.
    """
    return (
        "lateral (select coalesce(sum(x.amount) filter (where x.kind = 'APPROVAL'),"
        " 0)::int as approved, coalesce(sum(x.amount) filter (where x.kind <>"
        " 'APPROVAL'), 0)::int as refunded from payments p join transactions x using"
        f" (payment_id) where {where} and x.status = 'SUCCEEDED')"
    )


def share_not_found() -> ApiError:
    return ApiError(404, "ORDER_SHARE_NOT_FOUND", "분담금을 찾을 수 없습니다.")


def not_my_share() -> ApiError:
    return ApiError(403, "NOT_SHARE_OWNER", "본인 분담금만 볼 수 있습니다.")


def payment_not_found() -> ApiError:
    return ApiError(404, "PAYMENT_NOT_FOUND", "결제를 찾을 수 없습니다.")


def not_my_payment() -> ApiError:
    return ApiError(403, "NOT_PAYMENT_OWNER", "본인 결제만 볼 수 있습니다.")


def order_not_found() -> ApiError:
    return ApiError(404, "ORDER_NOT_FOUND", "주문을 찾을 수 없습니다.")


async def fetch_all(conn: AsyncConnection, query: str, *values, **named) -> list[dict]:
    cur = await conn.cursor(row_factory=dict_row).execute(query, named or values)
    return [_serialize(row) for row in await cur.fetchall()]


async def fetch_page(
    conn: AsyncConnection,
    query: Page,
    fields: dict[str, str],
    source: str,
    values: list,
    order: str,
) -> dict:
    """fields는 {응답 이름: SQL}이다."""
    return await read_page(
        conn,
        query.page,
        query.size,
        ", ".join(fields.values()),
        source,
        values,
        order,
        lambda row: _serialize(dict(zip(fields, row))),
    )


def pick(row: dict, *names: str) -> dict:
    return {name: row[name] for name in names}


async def get_my_payment(
    conn: AsyncConnection, member_id: str, payment_id: str
) -> dict:
    rows = await fetch_all(conn, f"{PAYMENT} where p.payment_id = %s", payment_id)
    if not rows:
        raise payment_not_found()
    [share] = await fetch_all(
        conn, f"{SHARE} where s.share_id = %s", rows[0]["share_id"]
    )
    if share["customer_id"] != member_id:
        raise not_my_payment()
    return {**share, **rows[0]}


async def get_payment(member_id: str, payment_id: str) -> dict:
    async with db.connection() as conn:
        return pick(await get_my_payment(conn, member_id, payment_id), *PAID)


async def _get_party_order(
    conn: AsyncConnection, member_id: str, order_id: str
) -> dict:
    """일행이면 볼 수 있는 주문. 초대를 수락한 사람만 일행이다."""
    rows = await fetch_all(
        conn,
        "select o.order_id, tp.trip_id, o.base_fare as base_fare_krw, o.agreed_cap as"
        " agreed_cap_krw, o.final_fare as final_fare_krw, o.base_fare - o.final_fare as"
        " service_support_krw, o.status, o.billed_at, t.status as trip_status, exists"
        " (select 1 from party_members m where m.party_id = c.party_id and member_id ="
        " %s and invite_status = 'ACCEPTED') as is_member from orders o join"
        " trip_parties tp using (trip_party_id) join trips t using (trip_id) join calls"
        " c on c.call_id = tp.call_id where order_id = %s",
        member_id,
        order_id,
    )
    if not rows:
        raise order_not_found()
    if not rows[0]["is_member"]:
        raise ApiError(403, "NOT_ORDER_MEMBER", "우리 일행의 주문만 볼 수 있습니다.")
    return rows[0]


async def get_party_order(member_id: str, order_id: str) -> dict:
    """일행이 함께 낼 금액. 상한을 넘은 만큼은 서비스가 낸다."""
    async with db.connection() as conn:
        order = await _get_party_order(conn, member_id, order_id)
    return pick(
        order,
        "order_id",
        "trip_id",
        "base_fare_krw",
        "agreed_cap_krw",
        "final_fare_krw",
        "service_support_krw",
        "status",
        "billed_at",
    )


async def calculate_order_breakdown(conn: AsyncConnection, order_id: str) -> dict:
    """구간별 일행 몫 → 상한 → 일행 요금. 다른 일행의 금액은 넣지 않는다."""
    orders = await fetch_all(
        conn,
        "select order_id, policy_id, agreed_cap, base_fare, final_fare, (select"
        " sum(booking_fee)::int from order_shares where order_id = o.order_id) as"
        " booking_fee from orders o where order_id = %s",
        order_id,
    )
    if not orders:
        raise order_not_found()
    segments = await fetch_all(
        conn,
        "select g.sequence, g.meter_fare as meter_fare_krw, g.rider_count,"
        " sum(x.base_amount + x.remainder_won)::int as party_amount_krw from"
        " order_shares s join segment_shares x using (ride_id) join trip_segments g"
        " using (segment_id) where s.order_id = %s group by g.segment_id order by"
        " g.sequence",
        order_id,
    )
    order, subtotal = orders[0], sum(s["party_amount_krw"] for s in segments)
    return {
        "order_id": order_id,
        "policy_id": order["policy_id"],
        "segments": segments,
        "subtotal_krw": subtotal,
        "booking_fee_krw": order["booking_fee"],
        "cap_krw": order["agreed_cap"],
        "cap_adjustment_krw": order["base_fare"] - order["final_fare"],
        "final_fare_krw": order["final_fare"],
    }


async def get_party_breakdown(member_id: str, order_id: str) -> dict:
    async with db.connection() as conn:
        await _get_party_order(conn, member_id, order_id)
        return await calculate_order_breakdown(conn, order_id)


async def list_party_shares(member_id: str, order_id: str) -> dict:
    """일행이 냈는지만 보여 준다. 결제수단, 할인, 금액은 본인만 본다."""
    async with db.connection() as conn:
        await _get_party_order(conn, member_id, order_id)
        items = await fetch_all(
            conn,
            "select m.participant_id, u.name as display_name, case when s.status ="
            " 'PAID' then 'PAID' when p.status in ('PENDING', 'CHECKING') then"
            " 'CHECKING' when p.status = 'FAILED' then 'RETRY_REQUIRED' else 'UNPAID'"
            " end as payment_state from order_shares s join trip_passengers r using"
            " (ride_id) join party_members m using (participant_id) join members u"
            " using (member_id) left join lateral (select status from payments where"
            " share_id = s.share_id order by attempt_no desc limit 1) p on true where"
            " s.order_id = %s and s.status <> 'VOIDED' order by m.invite_seq,"
            " m.participant_id",
            order_id,
        )
    return {"order_id": order_id, "items": items}


async def get_payment_task(member_id: str, task_id: str) -> dict:
    """환불, 재확인, 카드 변경, 이중 결제 확인이 어디까지 됐는지."""
    async with db.connection() as conn:
        rows = await fetch_all(
            conn,
            "select task_id, payment_id, kind, status, amount as amount_krw, queued_at"
            " as requested_at, completed_at, fail_reason from payment_tasks where"
            " task_id = %s",
            task_id,
        )
        if not rows:
            raise ApiError(404, "PAYMENT_TASK_NOT_FOUND", "작업을 찾을 수 없습니다.")
        await get_my_payment(conn, member_id, rows[0]["payment_id"])
    return rows[0]


async def list_adjustments(member_id: str, payment_id: str) -> dict:
    """결제한 뒤 돌려준 돈과 혜택.

    확인만 하는 작업(재확인, 승객의 이중 결제 신고)은 돈이 움직이지 않아 뺀다. 신고가
    맞으면 운영자의 환불이 한 줄 생긴다.
    """
    async with db.connection() as conn:
        await get_my_payment(conn, member_id, payment_id)
        items = await fetch_all(
            conn,
            "select kind, amount as amount_krw, status, coalesce(completed_at,"
            " queued_at) as occurred_at from payment_tasks t where payment_id ="
            " %(payment)s and (kind = 'REFUND' or exists (select 1 from transactions"
            " where task_id = t.task_id)) union all select e.kind || '_RESTORE',"
            " e.amount, 'SUCCEEDED', e.occurred_at from payment_tasks t join"
            " benefit_entries e on e.request_key = t.task_id || ':' || e.kind ||"
            " ':RESTORE' where t.payment_id = %(payment)s order by occurred_at, kind"
            " desc",
            payment=payment_id,
        )
    return {"payment_id": payment_id, "items": items}


async def get_my_share(member_id: str, order_id: str) -> dict:
    """주문에서 내가 낼 금액과 할인(P13)."""
    async with db.connection() as conn:
        order = await _get_party_order(conn, member_id, order_id)
        if order["trip_status"] not in ("COMPLETED", "INTERRUPTED"):
            raise ApiError(
                409,
                "SETTLEMENT_NOT_READY",
                "전체 운행이 끝나면 요금을 확인할 수 있습니다.",
            )
        rows = await fetch_all(
            conn,
            f"{SHARE} where s.order_id = %s and m.member_id = %s",
            order_id,
            member_id,
        )
    if not rows:  # 일행이지만 타지 않았다
        raise share_not_found()
    return pick(
        rows[0],
        "share_id",
        "order_id",
        "trip_id",
        "mode",
        "amount_krw",
        "effective_amount_krw",
        "coupon_discount_krw",
        "point_discount_krw",
        "booking_fee_krw",
        "cancel_fee_krw",
        "payable_amount_krw",
        "status",
        "settlement_status",
        "is_billing_held",
    )


async def get_share_breakdown(member_id: str, share_id: str) -> dict:
    """구간별 내 몫 → 동승 호출료 → 일행 상한 → 쿠폰 → 포인트(P13-1)."""
    async with db.connection() as conn:
        rows = await fetch_all(conn, f"{SHARE} where s.share_id = %s", share_id)
        if not rows:
            raise share_not_found()
        if rows[0]["customer_id"] != member_id:
            raise not_my_share()
        segments = await fetch_all(
            conn,
            "select g.sequence, g.meter_fare as meter_fare_krw, g.rider_count,"
            " x.base_amount + x.remainder_won as my_amount_krw from segment_shares x"
            " join trip_segments g using (segment_id) where x.ride_id = %s order by"
            " g.sequence",
            rows[0]["ride_id"],
        )
    return {
        "share_id": share_id,
        "segments": segments,
        "subtotal_krw": sum(s["my_amount_krw"] for s in segments),
        **pick(
            rows[0],
            "mode",
            "booking_fee_krw",
            "cap_adjustment_krw",
            "coupon_discount_krw",
            "point_discount_krw",
            "payable_amount_krw",
        ),
    }


async def get_payment_receipt(member_id: str, payment_id: str) -> dict:
    """승인된 결제 한 건의 영수증(P15). 기사 이름은 성만 보여 준다."""
    async with db.connection() as conn:
        mine = await get_my_payment(conn, member_id, payment_id)
        if mine["status"] != "APPROVED":
            raise ApiError(
                409, "PAYMENT_NOT_APPROVED", "승인된 결제만 영수증을 볼 수 있습니다."
            )
        [ride] = await fetch_all(
            conn,
            f"select {TRIP_NO} as trip_no, c.origin_name, coalesce(m.dropoff_name,"
            " e.name) as destination_name, r.boarded_at, r.alighted_at, t.plate_shown"
            " as plate_number, left(d.name, 1) || '** 기사님' as driver_name, (select"
            " count(*)::int from order_shares where order_id = %s and cancel_fee = 0)"
            " as party_passenger_count from trip_passengers r join party_members m on"
            " m.participant_id = r.participant_id join trip_parties tp on"
            " tp.trip_party_id = r.trip_party_id join calls c on c.call_id ="
            " tp.call_id join trips t on t.trip_id = tp.trip_id join shifts h on"
            " h.shift_id = t.shift_id join drivers d on d.driver_id = h.driver_id left"
            " join trip_stops e on e.stop_id = r.dropoff_stop_id where r.ride_id = %s",
            mine["order_id"],
            mine["ride_id"],
        )
    return {
        **ride,
        "share_amount_krw": mine["effective_amount_krw"],
        "service_support_krw": mine["cap_adjustment_krw"],
        **pick(
            mine, "mode", "booking_fee_krw", "coupon_discount_krw", "point_discount_krw"
        ),
        "paid_amount_krw": mine["amount_krw"],
        **pick(mine, "method_label", "approved_at"),
    }


def format_receipt(r: dict) -> str:
    """영수증을 내려받는 글(.txt). 시각은 한국 시간."""

    def at(z):
        return (
            datetime.fromisoformat(z).astimezone(KOREA).strftime("%Y-%m-%d %H:%M")
            if z
            else "-"
        )

    def won(n):
        return f"{n:,}원"

    fee_name = "동승 호출료" if r["mode"] == "EXTERNAL_POOL" else "예약료"
    lines = [
        ("운행 번호", r["trip_no"]),
        ("출발", r["origin_name"]),
        ("도착", r["destination_name"] or "-"),
        ("승차", at(r["boarded_at"])),
        ("하차", at(r["alighted_at"])),
        ("차량", r["plate_number"]),
        ("기사", r["driver_name"]),
        ("일행 탑승 인원", f"{r['party_passenger_count']}명"),
        ("내 분담금", won(r["share_amount_krw"])),
        *(
            [(f"{fee_name}(분담금에 들어 있음)", won(r["booking_fee_krw"]))]
            if r["booking_fee_krw"]
            else []
        ),
        ("서비스 부담(분담금에서 이미 뺌)", won(r["service_support_krw"])),
        ("쿠폰", f"-{won(r['coupon_discount_krw'])}"),
        ("포인트", f"-{won(r['point_discount_krw'])}"),
        ("결제 금액", won(r["paid_amount_krw"])),
        ("결제수단", r["method_label"]),
        ("승인 시각", at(r["approved_at"])),
    ]
    return "모아타 영수증\n\n" + "".join(f"{name}: {value}\n" for name, value in lines)


async def get_trip_receipt(member_id: str, trip_id: str) -> dict:
    """내 분담금, 구간별 내역, 혜택, 결제 시도(P13, P13-1, P14, P15).

    tasks는 내가 요청한 카드 변경과 이중 결제 신고다. 앱이 여기서 결과 화면으로 간다.
    """
    async with db.connection() as conn:
        rows = await fetch_all(
            conn,
            "select s.share_id, s.order_id, t.trip_id, s.ride_id, s.status, s.amount as"
            " share_krw, s.cancel_fee,"
            " case when s.status = 'VOIDED' then 0 else s.amount - s.effective_amount"
            " end as discount_krw, s.effective_amount as"
            " payable_krw, s.billing_hold as is_billing_held, s.paid_at, o.base_fare"
            " as party_base_krw, o.agreed_cap as party_cap_krw, o.final_fare as"
            " party_final_krw, t.plate_shown as plate_number, d.name as driver_name,"
            f" t.started_at, t.ended_at {MINE} join shifts using (shift_id) join"
            " drivers d on d.driver_id = shifts.driver_id where t.trip_id = %s and"
            " m.member_id = %s",
            trip_id,
            member_id,
        )
        if not rows:
            raise ApiError(
                404, "SHARE_NOT_FOUND", "아직 정산되지 않았거나 내 운행이 아닙니다."
            )
        mine = rows[0]
        ride_id = mine.pop("ride_id")
        if fee := mine.pop("cancel_fee"):
            mine["cancel_fee_krw"] = fee
            mine["segments"] = []
        else:
            mine["segments"] = await fetch_all(
                conn,
                "select g.sequence, a.name as from_name, b.name as to_name,"
                " g.meter_fare as fare_krw, g.rider_count, x.base_amount +"
                " x.remainder_won as my_krw from trip_segments g join trip_stops a on"
                " a.stop_id = g.from_stop_id join trip_stops b on b.stop_id ="
                " g.to_stop_id left join segment_shares x on x.segment_id ="
                " g.segment_id and x.ride_id = %s where g.trip_id = %s order by"
                " g.sequence",
                ride_id,
                trip_id,
            )
        mine["benefits"] = await fetch_all(
            conn,
            "select kind, coupon_id, -amount as amount_krw from benefit_entries b where"
            " share_id = %s and action = 'RESERVE' and not exists (select 1 from"
            " benefit_entries where prior_entry_id = b.entry_id and action ="
            " 'RELEASE')",
            mine["share_id"],
        )
        mine["payments"] = await fetch_all(
            conn,
            f"{PAYMENT} where p.share_id = %s order by p.attempt_no",
            mine["share_id"],
        )
        mine["tasks"] = await fetch_all(
            conn,
            "select t.task_id, t.kind, t.status, t.queued_at as requested_at from"
            " payment_tasks t join payments p using (payment_id) where p.share_id = %s"
            " and t.requested_by_type = 'CUSTOMER' order by t.queued_at, t.task_id",
            mine["share_id"],
        )
    mine["total_fare_krw"] = sum(s["fare_krw"] for s in mine["segments"])
    return mine


async def list_my_trips(member_id: str, query: TripQuery) -> dict:
    """끝난 호출(이용·취소)을 미결제, 최신순으로(P15).

    취소에는 배차 실패와 미탑승도 들어간다. 호출 방식을 바꾸느라 취소한 호출은 새 호출에
    함께 있는 사람에게 보이지 않는다. 새 호출이 끝나면 그것만 보인다.

    order_id는 명세에 없다. 명세의 이용 상세를 만들기 전까지 앱이 여기서 주문을 찾아 내
    분담금을 본다.
    """
    fields = {
        "call_id": "c.call_id",
        "trip_id": "t.trip_id",
        "trip_no": TRIP_NO,
        "call_status": "c.status",
        "origin_name": "c.origin_name",
        "destination_name": "coalesce(m.dropoff_name, e.name)",
        "started_at": "t.started_at",
        "my_paid_amount_krw": (  # 현장 결제는 기사에게 냈다
            "case when s.status = 'PAID' and c.payment_type = 'ON_SITE' then"
            " s.effective_amount else w.approved - w.refunded end"
        ),
        "share_status": "s.status",
        "order_id": "s.order_id",
    }
    source = (
        " from party_members m join calls c on c.party_id = m.party_id left join"
        " lateral (select t.*, tp.trip_party_id from trip_parties tp join trips t"
        " using (trip_id) where tp.call_id = c.call_id order by tp.left_at is not"
        " null, t.assigned_at desc limit 1) t on true left join trip_passengers r on"
        " r.trip_party_id = t.trip_party_id and r.participant_id = m.participant_id"
        " left join trip_stops e on e.stop_id = r.dropoff_stop_id left join"
        " order_shares s on s.ride_id = r.ride_id cross join"
        f" {build_money_sql('p.share_id = s.share_id')} w where m.member_id = %s and"
        " m.invite_status = 'ACCEPTED' and c.status = any(%s) and not exists (select 1"
        " from calls n join party_members x using (party_id) join call_events v on"
        " v.call_id = c.call_id where n.parent_call_id = c.call_id and x.member_id ="
        " m.member_id and x.invite_status = 'ACCEPTED' and v.after_status = 'CANCELED'"
        " and v.reason = 'MODE_CHANGED')"
    )
    ended = {
        "COMPLETED": ["COMPLETED"],
        "CANCELED": ["CANCELED", "UNMATCHED", "NO_SHOW"],
    }
    values = [member_id, ended.get(query.filter) or sum(ended.values(), [])]
    at = "coalesce(t.started_at, c.requested_at)"
    if query.start:
        source, values = (
            f"{source} and {at} >= %s",
            [
                *values,
                _get_midnight(query.start),
            ],
        )
    if query.to:
        source, values = (
            f"{source} and {at} < %s::timestamptz + interval '1 day'",
            [
                *values,
                _get_midnight(query.to),
            ],
        )
    async with db.connection() as conn:
        return await fetch_page(
            conn,
            query,
            fields,
            source,
            values,
            f"coalesce(s.status = 'UNPAID', false) desc, {at} desc, c.call_id",
        )


def _get_midnight(day: date) -> datetime:
    return datetime.combine(day, time(), KOREA)


async def get_driver_fares(driver_id: str, trip_id: str) -> dict:
    """총 운임과 일행별 운임(D12). 승객이 냈는지는 기사에게 보여 주지 않는다."""
    async with db.connection() as conn:
        trips = await fetch_all(
            conn,
            "select s.driver_id, t.status,"
            f" {', '.join(f'{sql} as {name}' for name, sql in RIDDEN.items())} from"
            " trips t join shifts s using (shift_id) where t.trip_id = %s",
            trip_id,
        )
        if not trips:
            raise ApiError(404, "TRIP_NOT_FOUND", "운행을 찾을 수 없습니다.")
        if trips[0]["driver_id"] != driver_id:
            raise ApiError(403, "NOT_ASSIGNED_DRIVER", "배정된 기사만 할 수 있습니다.")
        parties = await fetch_all(
            conn,
            "select tp.call_id, o.base_fare as fare_krw, c.payment_type, case when"
            " c.mode = 'SOLO' then coalesce(k.headcount, 1) else (select count(*)::int"
            " from order_shares where order_id = o.order_id) end as headcount from"
            " orders o join trip_parties tp using (trip_party_id) join trips t using"
            " (trip_id) join calls c on c.call_id = tp.call_id left join"
            " call_conditions k on k.call_id = tp.call_id where tp.trip_id = %s and"
            " (tp.left_at is null or tp.left_at >= t.started_at) order by"
            " c.requested_at, c.call_no",
            trip_id,
        )
    return {
        "trip_id": trip_id,
        "trip_status": trips[0]["status"],
        **pick(trips[0], *RIDDEN),
        "is_settled": bool(parties),
        "total_fare_krw": sum(p["fare_krw"] for p in parties),
        "parties": parties,
    }


async def list_driver_trips(driver_id: str, query: DriverTripQuery) -> dict:
    """그날(한국 시간) 끝난 운행과 미터 운임(D13).

    total_fare_krw는 이 쪽이 아니라 하루 전체의 합이다.
    """
    day = query.date or datetime.now(KOREA).date()
    fields = {
        "trip_id": "t.trip_id",
        "status": "t.status",
        **RIDDEN,
        "total_fare_krw": "f.fare",
    }
    source = (
        " from trips t join shifts s using (shift_id) cross join lateral (select"
        " coalesce(sum(meter_fare), 0)::int as fare from trip_segments where trip_id ="
        " t.trip_id) f where s.driver_id = %s and t.status in ('COMPLETED',"
        " 'INTERRUPTED') and t.ended_at >= %s and t.ended_at < %s::timestamptz +"
        " interval '1 day'"
    )
    values = [driver_id, _get_midnight(day), _get_midnight(day)]
    async with db.connection() as conn:
        page = await fetch_page(
            conn, query, fields, source, values, "t.ended_at desc, t.trip_id"
        )
        total = (
            await (
                await conn.execute(
                    f"select coalesce(sum(f.fare), 0)::int {source}", values
                )
            ).fetchone()
        )[0]
    return {
        "date": day.isoformat(),
        "trip_count": page["total_count"],
        "total_fare_krw": total,
        **page,
    }
