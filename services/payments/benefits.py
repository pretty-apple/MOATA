"""쿠폰과 포인트. benefit_entries는 고치거나 지우지 않고 줄을 더하기만 한다(불변 원장).

잔액은 줄의 amount를 모두 더한 값이다. 결제를 시작하면 RESERVE(-)로 잡고, 승인되면
USE(0)를 더한다. 결제한 돈을 모두 환불하면 RESTORE(+)로 돌려준다.
카드가 거절돼도 잡아 둔 채로 두고, 승객이 혜택을 다시 고르면 RELEASE(+)로 돌려준다.

호출할 때 잡은 것은 아직 분담금이 없어 participant_id에 적는다. 정산이 그것을 풀고
낼 금액만큼만 분담금(share_id)에 다시 잡는다.
"""

from datetime import datetime, timedelta
from uuid import UUID

from psycopg import AsyncConnection

from accounts.customer import KOREA
from backoffice.schemas import Page
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.pages import read_page
from payments.schemas import POINT_LIMIT, CouponIn

# {쿠폰 코드: (이름, 금액, 조건)}. POOL_ONLY는 다른 일행과 같이 탄 운행에만 쓴다
COUPON_KINDS = {"FIRST_POOL": ("첫 같이 타기 쿠폰", 2000, "POOL_ONLY")}
# 나와 다른 일행 모두 출발 전에 빠지지 않은 경우에만 같이 탔다.
POOLED = (
    "exists (select 1 from orders join trip_parties p using (trip_party_id) join"
    " trips t using (trip_id) where p.trip_id = tp.trip_id and"
    " p.trip_party_id <> tp.trip_party_id and"
    " (tp.left_at is null or tp.left_at >= t.started_at) and"
    " (p.left_at is null or p.left_at >= t.started_at))"
)
COUPONS = """select * from (select coupon_id, name, amount, condition, expires_at, case
      when coalesce((select sum(amount) from benefit_entries where coupon_id =
          c.coupon_id and action <> 'ISSUE'), 0) = 0
        then case when expires_at > now() then 'AVAILABLE' else 'EXPIRED' end
      when exists (select 1 from benefit_entries b where coupon_id = c.coupon_id and
          action = 'RESERVE'
                   and not exists (select 1 from benefit_entries where prior_entry_id =
                       b.entry_id)) then 'RESERVED'
      else 'USED' end as status
    from coupons c where member_id = %s) c"""


async def get_point_balance(conn: AsyncConnection, member_id: str) -> int:
    cur = await conn.execute(
        "select coalesce(sum(amount), 0)::int from benefit_entries where member_id = %s"
        " and kind = 'POINT'",
        (member_id,),
    )
    return (await cur.fetchone())[0]


async def get_available_coupon_amount(
    conn: AsyncConnection, member_id: str, coupon_id: str
) -> int:
    """지금 쓸 수 있는 내 쿠폰의 금액. 쓸 수 없으면 0."""
    cur = await conn.execute(
        COUPONS + " where status = 'AVAILABLE' and coupon_id = %s",
        (member_id, coupon_id),
    )
    coupon = await cur.fetchone()
    return coupon[2] if coupon else 0


async def get_benefits(member_id: str) -> dict:
    async with db.connection() as conn:
        rows = await (
            await conn.execute(
                COUPONS + " order by status <> 'AVAILABLE', expires_at, coupon_id",
                (member_id,),
            )
        ).fetchall()
        balance = await get_point_balance(conn, member_id)
    return {
        "point_balance": balance,
        "usable_point_limit": min(balance, POINT_LIMIT),
        "coupons": [
            {
                "coupon_id": row[0],
                "name": row[1],
                "amount_krw": row[2],
                "condition": row[3],
                "status": row[5],
                "expires_at": utc_z(row[4]),
            }
            for row in rows
        ],
    }


async def list_benefit_history(member_id: str, query: Page) -> dict:
    """쿠폰과 포인트가 움직인 기록을 최신순으로.

    USE 줄의 금액은 원장에 0이다(잡을 때 이미 뺐다). 화면에는 쓴 금액을 보여 준다.
    """
    async with db.connection() as conn:
        return await read_page(
            conn,
            query.page,
            query.size,
            "e.entry_id, e.kind, e.action, case when e.action = 'USE' then r.amount"
            " else e.amount end, e.share_id, e.occurred_at",
            "from benefit_entries e left join benefit_entries r on r.entry_id ="
            " e.prior_entry_id where e.member_id = %s",
            [member_id],
            "e.occurred_at desc, e.entry_id",
            lambda row: {
                "entry_id": row[0],
                "kind": row[1],
                "action": row[2],
                "amount": row[3],
                "share_id": row[4],
                "occurred_at": utc_z(row[5]),
            },
        )


async def create_coupon(
    member_id: str, body: CouponIn, key: UUID, request_hash: str
) -> dict:
    """첫 같이 타기 쿠폰. 한 사람에게 한 번만 준다.

    이미 같이 탄 적이 있으면 첫 이용이 아니므로 주지 않는다. 다음 달 말일까지 쓴다.
    """

    async def work():
        await conn.execute(
            "select 1 from members where member_id = %s for no key update", (member_id,)
        )
        owned = await conn.execute(
            "select 1 from coupons where member_id = %s and coupon_code = %s",
            (member_id, body.coupon_code),
        )
        if await owned.fetchone():
            raise ApiError(409, "COUPON_ALREADY_ISSUED", "이미 받은 쿠폰입니다.")
        pooled = await conn.execute(
            "select 1 from order_shares join trip_passengers r using (ride_id) join"
            " party_members using (participant_id) join trip_parties tp on"
            " tp.trip_party_id = r.trip_party_id where member_id = %s and"
            f" {POOLED} limit 1",
            (member_id,),
        )
        if await pooled.fetchone():
            raise ApiError(422, "COUPON_NOT_ELIGIBLE", "발급 대상이 아닙니다.")
        name, amount, condition = COUPON_KINDS[body.coupon_code]
        expires_at = _get_next_month_end(datetime.now(KOREA))
        created = await conn.execute(
            "insert into coupons (member_id, coupon_code, name, amount, condition,"
            " expires_at) values (%s, %s, %s, %s, %s, %s) returning coupon_id",
            (member_id, body.coupon_code, name, amount, condition, expires_at),
        )
        coupon_id = (await created.fetchone())[0]
        await conn.execute(
            "insert into benefit_entries (member_id, coupon_id, kind, action, amount,"
            " request_key) values (%s, %s, 'COUPON', 'ISSUE', %s, %s)",
            (member_id, coupon_id, amount, f"{coupon_id}:ISSUE"),
        )
        return {
            "coupon_id": coupon_id,
            "name": name,
            "amount_krw": amount,
            "status": "AVAILABLE",
            "expires_at": utc_z(expires_at),
        }

    async with db.connection() as conn:
        return await once(conn, member_id, key, request_hash, work)


def _get_next_month_end(now: datetime) -> datetime:
    """다음 달 마지막 날 23시 59분 59초(now의 시간대)."""
    first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    # 1일에 62일을 더하면 언제나 다다음 달이다
    return (first + timedelta(days=62)).replace(day=1) - timedelta(seconds=1)


async def choose_benefits(
    conn: AsyncConnection,
    member_id: str,
    share_id: str,
    amount: int,
    coupon_id: str | None,
    point: int,
) -> list[tuple]:
    """쓸 혜택을 [(종류, 쿠폰, 금액)]으로.

    회원 줄을 잠가 같은 포인트를 두 결제가 동시에 쓰지 못하게 한다.
    """
    if not coupon_id and not point:
        return []
    await conn.execute(
        "select 1 from members where member_id = %s for no key update", (member_id,)
    )
    chosen = []
    if coupon_id:
        coupon = await (
            await conn.execute(
                COUPONS + " where status = 'AVAILABLE' and coupon_id = %s",
                (member_id, coupon_id),
            )
        ).fetchone()
        if not coupon:
            raise ApiError(409, "COUPON_NOT_AVAILABLE", "쓸 수 없는 쿠폰입니다.")
        if coupon[3] == "POOL_ONLY" and not await _is_pooled(conn, share_id):
            raise ApiError(
                409,
                "COUPON_NOT_AVAILABLE",
                "다른 일행과 같이 탄 운행에만 쓸 수 있는 쿠폰입니다.",
            )
        chosen.append(("COUPON", coupon_id, min(coupon[2], amount)))
        amount -= chosen[0][2]
    if point:
        if point > await get_point_balance(conn, member_id):
            raise ApiError(409, "POINT_NOT_ENOUGH", "포인트가 모자랍니다.")
        if point > amount:
            raise ApiError(
                409, "POINT_EXCEEDS_AMOUNT", "낼 금액보다 많은 포인트를 쓸 수 없습니다."
            )
        chosen.append(("POINT", None, point))
    return chosen


async def _is_pooled(conn: AsyncConnection, share_id: str) -> bool:
    found = await conn.execute(
        f"select {POOLED} from order_shares join orders o using (order_id) join"
        " trip_parties tp using (trip_party_id) where share_id = %s",
        (share_id,),
    )
    return (await found.fetchone())[0]


async def reserve_benefits(
    conn: AsyncConnection,
    member_id: str,
    share_id: str | None,
    key: str,
    chosen: list[tuple],
    participant_id: str | None = None,
) -> None:
    """결제할 때는 share_id에, 호출할 때는 participant_id에 잡는다."""
    for kind, coupon_id, amount in chosen:
        await conn.execute(
            "insert into benefit_entries (member_id, share_id, participant_id,"
            " coupon_id, kind, action, amount, request_key) values (%s, %s, %s, %s, %s,"
            " 'RESERVE', %s, %s)",
            (
                member_id,
                share_id,
                participant_id,
                coupon_id,
                kind,
                -amount,
                f"{key}:{kind}:RESERVE",
            ),
        )


async def list_call_benefits(
    conn: AsyncConnection, participant_id: str
) -> list[tuple]:
    """호출에 잡아 둔 채 아직 풀지 않은 혜택을 (종류, 쿠폰, 금액)으로."""
    cur = await conn.execute(
        "select kind, coupon_id, -amount from benefit_entries b where participant_id ="
        " %s and share_id is null and action = 'RESERVE' and not exists (select 1 from"
        " benefit_entries where prior_entry_id = b.entry_id)",
        (participant_id,),
    )
    return await cur.fetchall()


async def release_call_benefits(
    conn: AsyncConnection, participant_ids: list[str]
) -> list[tuple]:
    """호출할 때 잡은 혜택을 푼다. 이번에 푼 것을 (참여자, 종류, 쿠폰, 금액, 조건)으로.

    동시에 두 번 불러도 request_key가 같아 한 번만 풀린다.
    """
    cur = await conn.execute(
        "with released as (insert into benefit_entries (member_id, participant_id,"
        " coupon_id, kind, action, amount, prior_entry_id, request_key) select"
        " member_id, participant_id, coupon_id, kind, 'RELEASE', -amount, entry_id,"
        " entry_id || ':RELEASE' from benefit_entries b where participant_id = any(%s)"
        " and share_id is null and action = 'RESERVE' and not exists (select 1 from"
        " benefit_entries where prior_entry_id = b.entry_id) order by entry_id on"
        " conflict (request_key) do nothing returning participant_id, kind, coupon_id,"
        " amount) select r.participant_id, r.kind, r.coupon_id, r.amount, c.condition"
        " from released r left join coupons c using (coupon_id) order by r.kind",
        (participant_ids,),
    )
    return await cur.fetchall()


async def apply_call_benefits(conn: AsyncConnection, trip_id: str) -> None:
    """호출할 때 잡은 혜택을 분담금에서 뺀다.

    정산이 그 운행의 분담금을 모두 저장한 뒤 같은 트랜잭션에서 한 번 부른다. 잡은 것을
    풀고 분담금까지만 다시 잡으므로, 남는 포인트와 타지 않은 사람의 혜택은 돌아온다.
    출발 전에 빠진 일행은 다른 운행에서 쓸 수 있으니 건드리지 않는다.
    """
    riders = await (
        await conn.execute(
            "select m.participant_id, m.member_id, s.share_id, s.amount, s.status,"
            " s.billing_hold from trip_parties tp join trips t on t.trip_id ="
            " tp.trip_id join calls c using (call_id) join party_members m on"
            " m.party_id = c.party_id left join trip_passengers r on r.trip_party_id ="
            " tp.trip_party_id and r.participant_id = m.participant_id left join"
            " order_shares s on s.ride_id = r.ride_id where tp.trip_id = %s and"
            " (tp.left_at is null or tp.left_at >= t.started_at)",
            (trip_id,),
        )
    ).fetchall()
    released = await release_call_benefits(conn, [rider[0] for rider in riders])
    if not released:
        return
    for participant_id, member_id, share_id, left, status, is_held in riders:
        if status != "UNPAID":  # 타지 않았거나, 0원이거나, 기사에게 직접 냈다
            continue
        chosen = []
        for owner, kind, coupon_id, amount, condition in released:  # 쿠폰이 먼저다
            if owner != participant_id or not left:
                continue
            if condition == "POOL_ONLY" and not await _is_pooled(conn, share_id):
                continue
            chosen.append((kind, coupon_id, min(amount, left)))
            left -= chosen[-1][2]
        if not chosen:
            continue
        await reserve_benefits(conn, member_id, share_id, f"{share_id}:CALL", chosen)
        # 혜택으로 다 냈으면 결제할 것이 없다. 보류한 사람은 냈다고 보지 않는다
        is_paid = not left and not is_held
        if is_paid:
            await close_benefits(conn, share_id, True)
        await conn.execute(
            "update order_shares set effective_amount = %(left)s, status = case when"
            " %(paid)s then 'PAID' else status end, paid_at = case when %(paid)s then"
            " now() end where share_id = %(share)s",
            {"left": left, "paid": is_paid, "share": share_id},
        )


async def close_benefits(conn: AsyncConnection, share_id: str, is_paid: bool) -> None:
    """잡아 둔 혜택을 쓴 것으로 확정하거나 돌려준다."""
    action = "USE" if is_paid else "RELEASE"
    await conn.execute(
        "insert into benefit_entries (member_id, share_id, coupon_id, kind, action,"
        " amount, prior_entry_id, request_key) select member_id, share_id, coupon_id,"
        " kind, %(action)s, case when %(paid)s then 0 else -amount end, entry_id,"
        " entry_id || ':' || %(action)s from benefit_entries b where share_id ="
        " %(share)s and action = 'RESERVE' and not exists (select 1 from"
        " benefit_entries where prior_entry_id = b.entry_id)",
        {"action": action, "paid": is_paid, "share": share_id},
    )


async def restore_benefits(conn: AsyncConnection, share_id: str, task_id: str) -> None:
    """쓴 혜택을 돌려준다. 기한이 지난 쿠폰은 돌려받아도 쓸 수 없다."""
    await conn.execute(
        "insert into benefit_entries (member_id, share_id, coupon_id, kind, action,"
        " amount, prior_entry_id, request_key) select u.member_id, u.share_id,"
        " u.coupon_id, u.kind, 'RESTORE', -r.amount, u.entry_id, %s || ':' || u.kind"
        " || ':RESTORE' from benefit_entries u join benefit_entries r on r.entry_id ="
        " u.prior_entry_id where u.share_id = %s and u.action = 'USE' and not exists"
        " (select 1 from benefit_entries where prior_entry_id = u.entry_id)",
        (task_id, share_id),
    )
