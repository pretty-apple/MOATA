"""일반·모범 택시를 혼자 부르는 당일 예약.

예약은 scheduled_at이 있는 호출이다. 예약 번호(rsv_...)는 호출 번호에서 만들어지고, 다른
호출처럼 REQUESTED로 저장해 기사를 찾는다. 칸 점유를 적는 reservations 표와는 다르다.
"""

from datetime import datetime, timedelta
from uuid import UUID

from psycopg import AsyncConnection

from accounts.customer import KOREA, call_restricted, unpaid_amount
from boarding.guide import WALK_METERS_PER_SECOND
from calls.follow_up import find_follow_up, follow_up_exists
from core.auth import unauthorized
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.pages import read_page
from dispatch.cancel import read_limit
from dispatch.repository import clock, note_call, row
from fares.estimates import FareRule, cancel_fee
from fares.quotes import price_route, read_current_policy
from fares.reservation_fees import BOOKING_FEE_KRW
from payments.calls import prepare_payment
from reservations.schemas import (
    Place,
    ReservationEdit,
    ReservationIn,
    ReservationQuery,
)

EARLIEST = timedelta(minutes=10)
MAX_WALK_SECONDS = 10 * 60
ENDED = ("CANCELED", "UNMATCHED", "NO_SHOW")
CANCELABLE = ("REQUESTED", "PROVISIONAL", "CONFIRMED")
FIELDS = """c.reservation_id, c.call_id, c.status, c.scheduled_at,
    c.origin_name, c.origin_address, st_y(c.origin::geometry), st_x(c.origin::geometry),
    m.dropoff_name, m.dropoff_address, st_y(m.dropoff::geometry),
    st_x(m.dropoff::geometry), c.via_name, c.via_address, st_y(c.via::geometry),
    st_x(c.via::geometry), k.taxi_type, k.headcount, c.fare_est"""
MY_CALLS = """from calls c join party_members m on m.party_id = c.party_id
      and m.role = 'REPRESENTATIVE'
    join call_conditions k using (call_id)
    where m.member_id = %s"""
MINE = f"{MY_CALLS} and c.reservation_id is not null"


def not_found() -> ApiError:
    return ApiError(404, "RESERVATION_NOT_FOUND", "예약을 찾을 수 없습니다.")


def _change_failed() -> ApiError:
    return ApiError(
        409, "RESERVATION_CHANGE_FAILED", "변경하지 못했습니다. 기존 예약을 유지합니다."
    )


def _to_place(name, address, lat, lng) -> dict | None:
    if name is None:
        return None
    return {"name": name, "address": address, "lat": lat, "lng": lng}


def _to_reservation(found: tuple) -> dict:
    return {
        "reservation_id": found[0],
        "call_id": found[1],
        "status": found[2],
        "scheduled_at": found[3] and utc_z(found[3]),
        "origin": _to_place(*found[4:8]),
        "destination": _to_place(*found[8:12]),
        "via": _to_place(*found[12:16]),
        "taxi_type": found[16],
        "headcount": found[17],
        "fare_estimate_krw": found[18],
        "booking_fee_krw": BOOKING_FEE_KRW if found[0] else 0,
    }


def _to_point(place: Place) -> str:
    return f"SRID=4326;POINT({place.lng} {place.lat})"


def _check_time(scheduled_at: datetime, now: datetime) -> None:
    """오늘(한국 시간) 10분 뒤부터 23시 59분까지."""
    is_today = scheduled_at.astimezone(KOREA).date() == now.astimezone(KOREA).date()
    if not is_today or scheduled_at < now + EARLIEST:
        raise ApiError(422, "INVALID_SCHEDULED_AT", "예약할 수 없는 시각입니다.")


def _count_wait_minutes(requested_at: datetime, scheduled_at: datetime) -> int:
    """기사를 찾는 시간. 배차는 wait_limit_at이 접수 시각 + 이 분과 같아야 받는다."""
    return int((scheduled_at - requested_at).total_seconds() // 60)


async def _find_zone(conn: AsyncConnection, origin: Place) -> str | None:
    """출발지에서 걸어서 10분 안의 가장 가까운 열린 승차 구역. 없으면 None."""
    zone = await row(
        conn,
        "select zone_id from zones where status = 'OPEN' and st_dwithin(location,"
        " %s::geography, %s) order by st_distance(location, %s::geography), zone_id"
        " limit 1",
        _to_point(origin),
        MAX_WALK_SECONDS * WALK_METERS_PER_SECOND,
        _to_point(origin),
    )
    return zone and zone["zone_id"]


async def _fetch(conn: AsyncConnection, member_id: str, reservation_id: str) -> dict:
    cur = await conn.execute(
        f"select {FIELDS} {MINE} and c.reservation_id = %s", (member_id, reservation_id)
    )
    found = await cur.fetchone()
    if not found:  # 남의 예약이 있는지도 알리지 않는다
        raise not_found()
    return _to_reservation(found)


async def _fetch_follow_up(conn: AsyncConnection, member_id: str, call_id: str) -> dict:
    """먼저 저장한 후속의 지금 상태. 즉시 호출이면 예약 번호와 예약 시각이 없다."""
    cur = await conn.execute(
        f"select {FIELDS} {MY_CALLS} and c.call_id = %s", (member_id, call_id)
    )
    found = await cur.fetchone()
    if not found:
        raise follow_up_exists()
    return _to_reservation(found)


async def create_reservation(
    member_id: str, body: ReservationIn, key: UUID, request_hash: str
) -> dict:
    """parent_call_id에 이미 이어진 호출이 있으면 새로 만들지 않고 그것을 돌려준다."""

    async def find():
        if not body.parent_call_id:
            return None
        return await find_follow_up(conn, member_id, body.parent_call_id, ENDED)

    async def work():
        # 이미 이어진 호출이면 예약 시각이나 제한을 다시 따지지 않는다
        if follow_up_id := await find():
            return await _fetch_follow_up(conn, member_id, follow_up_id)
        _check_time(body.scheduled_at, await clock(conn))
        policy_id, rule = await read_current_policy(conn)
        _, fares = await price_route(
            rule,
            (body.origin.lat, body.origin.lng),
            (body.destination.lat, body.destination.lng),
            body.via and (body.via.lat, body.via.lng),
            body.scheduled_at,
        )
        # 같은 사람의 신청을 한 줄로 세운다. 이 뒤에 확인한 제한과 미납은 바뀌지 않는다
        member = await row(
            conn,
            "select status from members where member_id = %s for update",
            member_id,
        )
        if not member:
            raise unauthorized()
        # 회원 줄을 기다리는 동안 다른 신청이 먼저 저장됐을 수 있다
        if follow_up_id := await find():
            if member["status"] != "ACTIVE":  # 그 사이에 정지된 회원에게는 주지 않는다
                raise unauthorized()
            return await _fetch_follow_up(conn, member_id, follow_up_id)
        now = await clock(conn)
        _check_time(body.scheduled_at, now)
        await _check_member(conn, member_id, member["status"], now)
        return await _save(
            conn,
            member_id,
            f"{member_id}:{key}",
            body,
            policy_id,
            fares[body.taxi_type],
            now,
        )

    async with db.connection() as conn:
        return await once(conn, member_id, key, request_hash, work)


async def _check_member(
    conn: AsyncConnection, member_id: str, status: str, now: datetime
) -> None:
    sanction = await row(
        conn,
        "select 1 from sanctions where member_id = %s and action in ('CALL_LIMIT',"
        " 'SUSPENSION') and status = 'ACTIVE' and starts_at <= %s and (ends_at is null"
        " or ends_at > %s) limit 1",
        member_id,
        now,
        now,
    )
    if status != "ACTIVE":
        raise ApiError(403, "CALL_RESTRICTED", "이용이 제한된 상태입니다.")
    if sanction:
        raise await call_restricted(conn, member_id, now, "이용이 제한된 상태입니다.")
    if await unpaid_amount(conn, member_id):
        raise ApiError(
            409, "UNPAID_SHARE_EXISTS", "미결제 금액을 먼저 결제해 주세요."
        )


async def _save(
    conn: AsyncConnection,
    member_id: str,
    request_key: str,
    body: ReservationIn,
    policy_id: str,
    fare: int,
    now: datetime,
) -> dict:
    origin, destination, via = body.origin, body.destination, body.via
    party = await row(
        conn,
        "insert into parties (party_status, mode, origin, origin_name, origin_address,"
        " ready_at) values ('ACTIVE', 'SOLO', %s, %s, %s, %s) returning party_id",
        _to_point(origin),
        origin.name,
        origin.address,
        body.scheduled_at,
    )
    rep = await row(
        conn,
        "insert into party_members (party_id, member_id, role, invite_status,"
        " invite_seq, dropoff, dropoff_name, dropoff_address) values (%s, %s,"
        " 'REPRESENTATIVE', 'ACCEPTED', 1, %s, %s, %s) returning participant_id",
        party["party_id"],
        member_id,
        _to_point(destination),
        destination.name,
        destination.address,
    )
    await prepare_payment(
        conn,
        member_id=member_id,
        participant_id=rep["participant_id"],
        payment_type="CARD",
        method_id=body.method_id,
        coupon_id=None,
        point_amount=0,
    )
    wait = _count_wait_minutes(now, body.scheduled_at)
    call = await row(
        conn,
        "insert into calls (party_id, parent_call_id, policy_id, origin, origin_name,"
        " origin_address, mode, via, via_name, via_address, scheduled_at,"
        " requested_at, wait_limit_at, payment_type, fare_est, state_version,"
        " request_key) values (%s, %s, %s, %s, %s, %s, 'SOLO', %s, %s, %s, %s, %s, %s,"
        " 'CARD', %s, 1, %s) returning call_id, reservation_id",
        party["party_id"],
        body.parent_call_id,
        policy_id,
        _to_point(origin),
        origin.name,
        origin.address,
        via and _to_point(via),
        via and via.name,
        via and via.address,
        body.scheduled_at,
        now,
        now + timedelta(minutes=wait),
        fare,
        request_key,
    )
    await conn.execute(
        "insert into call_conditions (call_id, zone_id, ready_at, headcount,"
        " taxi_type, wait_limit) values (%s, %s, %s, %s, %s, %s)",
        (
            call["call_id"],
            await _find_zone(conn, origin),
            body.scheduled_at,
            body.headcount,
            body.taxi_type,
            wait,
        ),
    )
    return await _fetch(conn, member_id, call["reservation_id"])


async def list_reservations(member_id: str, query: ReservationQuery) -> dict:
    async with db.connection() as conn:
        return await read_page(
            conn,
            query.page,
            query.size,
            FIELDS,
            f"{MINE} and (%s::text is null or c.status = %s)",
            [member_id, query.status, query.status],
            "c.scheduled_at, c.call_id",
            _to_reservation,
        )


async def get_reservation(member_id: str, reservation_id: str) -> dict:
    """leave_at은 승차 구역까지 걸어갈 시간을 뺀 시각이다. 구역이 없으면 승차 시각이다.

    cancel_fee_krw는 지금 취소하면 낼 수수료다. today_cancel_count, will_be_restricted,
    restricted_until은 오늘 취소한 횟수와, 지금 취소하면 새 호출과 예약이 막히는지와
    풀리는 시각이다. 취소할 수 없는 예약이면 모두 null이다.
    """
    async with db.connection() as conn, conn.transaction():
        # 읽는 사이 취소가 끝나도 상태와 횟수가 어긋나지 않게 한 시점의 값을 읽는다
        await conn.execute("set transaction isolation level repeatable read, read only")
        found = await _fetch(conn, member_id, reservation_id)
        extra = await row(
            conn,
            "select c.scheduled_at, y.trip_id, st_distance(c.origin, z.location) as"
            " walk_meters, case when c.status = 'UNMATCHED' then coalesce((select"
            " reason from call_events e where e.call_id = c.call_id and after_status ="
            " 'UNMATCHED' order by occurred_at desc, event_no desc limit 1),"
            " 'NO_DRIVER') end as fail_reason, c.mode, p.fare_rule, y.trip_id is not"
            " null and y.left_at is null as is_assigned from calls c join"
            " call_conditions k using (call_id) join fare_policies p using (policy_id)"
            " left join lateral (select trip_id, left_at, final_proposal_id"
            " from trip_parties join trips using (trip_id) where call_id = c.call_id"
            " order by left_at is not null, assigned_at desc limit 1) y on true left"
            " join (reservations r join bays using (bay_id)) on r.proposal_id ="
            " y.final_proposal_id left join zones z on z.zone_id ="
            " coalesce(bays.zone_id, k.zone_id) where c.call_id = %s",
            found["call_id"],
        )
        is_cancelable = found["status"] in CANCELABLE
        # 배차된 뒤의 취소만 횟수에 든다
        limit = (
            await read_limit(
                conn,
                member_id,
                found["call_id"],
                extra["trip_id"] if extra["is_assigned"] else None,
            )
            if is_cancelable
            else dict.fromkeys(
                ("today_cancel_count", "will_be_restricted", "restricted_until")
            )
        )
    walk = timedelta(seconds=(extra["walk_meters"] or 0) / WALK_METERS_PER_SECOND)
    fee = None
    if is_cancelable:
        fee = cancel_fee(
            FareRule.model_validate(extra["fare_rule"]),
            extra["mode"],
            found["taxi_type"],
            is_reserved=True,
            is_assigned=extra["is_assigned"],
            is_by_customer=True,
        )
    return {
        **found,
        "trip_id": extra["trip_id"],
        "leave_at": utc_z(extra["scheduled_at"] - walk),
        "fail_reason": extra["fail_reason"],
        "cancel_fee_krw": fee,
        **limit,
    }


async def update_reservation(
    member_id: str, reservation_id: str, body: ReservationEdit
) -> dict:
    """기사를 찾기 전에만 바꾼다. 실패하면 기존 예약은 그대로다. 예약료는 한 번만 받는다.

    경로 계산이 몇 초 걸릴 수 있어 잠그지 않고 먼저 계산한다. 그사이 예약이 바뀌었으면
    version이 달라 저장하지 않는다.
    """
    async with db.connection() as conn:
        now = await clock(conn)
        old = await _fetch(conn, member_id, reservation_id)
        call = await row(
            conn,
            "select version, scheduled_at from calls where call_id = %s",
            old["call_id"],
        )
        _, rule = await read_current_policy(conn)
    if old["status"] != "REQUESTED":
        # 기사가 정해진 예약은 새 조건으로 다시 배차할 방법이 아직 없다
        raise _change_failed()
    scheduled_at = body.scheduled_at or call["scheduled_at"]
    origin = body.origin or Place(**old["origin"])
    destination = body.destination or Place(**old["destination"])
    _check_time(scheduled_at, now)
    via = old["via"]
    try:
        _, fares = await price_route(
            rule,
            (origin.lat, origin.lng),
            (destination.lat, destination.lng),
            via and (via["lat"], via["lng"]),
            scheduled_at,
        )
    except ApiError as e:
        if e.error == "OUT_OF_SERVICE_AREA":
            raise _change_failed() from None
        raise
    fare = fares[old["taxi_type"]]
    if fare != body.confirmed_fare_estimate_krw:
        raise ApiError(
            409,
            "FARE_ESTIMATE_CHANGED",
            "예상 금액이 바뀌었습니다. 다시 확인해 주세요.",
        )
    async with db.connection() as conn, conn.transaction():
        await _change(
            conn, old["call_id"], call["version"], scheduled_at, origin, destination, fare
        )
        return await _fetch(conn, member_id, reservation_id)


async def _change(
    conn: AsyncConnection,
    call_id: str,
    version: int,
    scheduled_at: datetime,
    origin: Place,
    destination: Place,
    fare: int,
) -> None:
    call = await row(
        conn,
        "select c.party_id, c.requested_at, now() as changed_at,"
        " json_build_object('scheduled_at', c.scheduled_at, 'lat', st_y(c.origin::geometry),"
        " 'lng', st_x(c.origin::geometry), 'zone_id', k.zone_id)::text as previous"
        " from calls c join call_conditions k using (call_id)"
        " where c.call_id = %s and c.version = %s and c.status = 'REQUESTED' for update",
        call_id,
        version,
    )
    if not call:
        raise _change_failed()
    _check_time(scheduled_at, await clock(conn))
    wait = _count_wait_minutes(call["requested_at"], scheduled_at)
    # 예측이 기다리는 트랜잭션 시작 시각을 기준으로 계획이 변경 전 자리를 찾는다.
    await note_call(
        conn,
        call_id,
        "REQUESTED",
        "REQUESTED",
        "RESERVATION_CHANGED",
        "CUSTOMER",
        call["changed_at"],
        call["previous"],
    )
    # version과 dispatch_generation을 올려야 옛 조건으로 찾던 배차 결과가 버려진다
    await conn.execute(
        "update calls set scheduled_at = %s, wait_limit_at = %s, origin = %s,"
        " origin_name = %s, origin_address = %s, fare_est = %s, version = version + 1,"
        " state_version = state_version + 1, dispatch_job_id = null,"
        " dispatch_generation = dispatch_generation + 1 where call_id = %s",
        (
            scheduled_at,
            call["requested_at"] + timedelta(minutes=wait),
            _to_point(origin),
            origin.name,
            origin.address,
            fare,
            call_id,
        ),
    )
    await conn.execute(
        "update parties set origin = %s, origin_name = %s, origin_address = %s,"
        " ready_at = %s where party_id = %s",
        (
            _to_point(origin),
            origin.name,
            origin.address,
            scheduled_at,
            call["party_id"],
        ),
    )
    await conn.execute(
        "update party_members set dropoff = %s, dropoff_name = %s, dropoff_address ="
        " %s where party_id = %s",
        (
            _to_point(destination),
            destination.name,
            destination.address,
            call["party_id"],
        ),
    )
    await conn.execute(
        "update call_conditions set ready_at = %s, wait_limit = %s, zone_id = %s where"
        " call_id = %s",
        (scheduled_at, wait, await _find_zone(conn, origin), call_id),
    )
