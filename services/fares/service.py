"""끝난 운행의 요금을 나눠 저장한다(정산). 결제는 payments가 한다.

운행마다 한 번만 정산한다. 다시 불러도 금액이 바뀌거나 두 번 청구되지 않는다.
중단된 운행도 중단한 곳까지의 요금을 탄 사람끼리 나눈다. 끝까지 못 간 승객은 누구
책임인지 정해질 때까지 청구를 보류한다.
"""

import os
from dataclasses import dataclass

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from fares.estimates import allocate
from fares.reservation_fees import BOOKING_FEE_KRW
from fares.rules import (
    EarlyExit,
    Passenger,
    PoolParty,
    Segment,
    apply_cap,
    split_early_exits,
    split_pool,
    split_trip,
)
from payments import pg
from payments.benefits import apply_call_benefits
from payments.finalized import add_finalized_event
from payments.holds import HOLDING_REPORTS

# 1이면 같이 타다가 먼저 내린 사람도 원래 목적지까지 간 만큼 낸다. 규칙 정의서 FEE-03과
# 달라서 팀이 정하기 전에는 끈다
EARLY_EXIT_FARE = os.getenv("EARLY_EXIT_FARE") == "1"
ENDED = ("COMPLETED", "INTERRUPTED")
# 끝났고 구간 기록이 있는데 아직 주문이 없는 운행
WAITING = f"""select trip_id from trips t where t.status in {ENDED}
    and exists (select 1 from trip_segments where trip_id = t.trip_id)
    and not exists (select 1 from orders join trip_parties p using (trip_party_id) where
        p.trip_id = t.trip_id)
    order by t.ended_at, trip_id"""


class SettlementError(Exception):
    """운행 기록이 모자라거나 서로 맞지 않아 돈을 나눌 수 없다. 사람이 봐야 한다."""


@dataclass(frozen=True)
class Party:
    party_id: str
    call_id: str
    policy_id: str
    cap: int | None
    payment_type: str
    mode: str
    booking_fee: int
    before: dict[str, int]  # {사람: 상한을 적용하기 전 몫}
    # {사람: 실제로 탄 구간만 냈을 때의 몫}. 먼저 내린 규칙을 쓰지 않으면 before와 같다
    ridden: dict[str, int]
    pool_fee: int
    # 제안과 같은 방식으로 나눈 외부 동승의 (상한 전 금액, 낼 금액, 호출료). 있으면 위의
    # before와 pool_fee 대신 쓴다
    pooled: tuple[dict, dict, dict] | None
    # 승객이 본 제안의 견적대로 계산했다. 한 일행만 탔거나 중단돼 구간마다 나눈 것도 맞다
    is_quoted: bool


@dataclass(frozen=True)
class Quote:
    """승객이 동의한 외부 동승 제안의 견적."""

    pool_fee: int
    solos: dict[str, int]  # {호출: 혼자 탈 때의 요금}. 견적에 적힌 순서
    estimates: dict[str, int]  # {탑승: 1인 예상액}. 견적에 없으면 0
    is_interrupted: bool


def _price(party: Party) -> tuple[dict, dict, dict]:
    """({사람: 상한 전 금액}, {사람: 낼 금액}, {사람: 호출료와 예약료}).

    앞의 두 금액에는 호출료와 예약료가 들어 있다.
    """
    riders = list(party.before)
    if party.pooled:
        before, after, fees = (
            {ride: table[ride] for ride in riders} for table in party.pooled
        )
    else:
        weights = list(party.before.values())
        pool = allocate(party.pool_fee, weights if any(weights) else [1] * len(riders))
        fees = dict(zip(riders, pool))
        before = {ride: won + fees[ride] for ride, won in party.before.items()}
        after = apply_cap(before, party.cap)
    # 예약료는 미터 요금이 아니라서 상한과 상관없이 맨 앞 사람(대표)이 낸다. 분담금과 주문
    # 금액에 넣고 구간 몫에는 넣지 않는다(docs/contracts/fares-payments-v0.1.md)
    for table in (fees, before, after):
        table[riders[0]] += party.booking_fee
    return before, after, fees


async def calculate_party_fares(conn: AsyncConnection, trip_id: str) -> dict[str, int]:
    """{호출: 일행이 낼 요금}.

    운행을 끝내는 트랜잭션 안에서 구간과 하차 기록을 저장한 뒤 부른다. 저장하지 않고
    계산만 한다.

    기록이 서로 맞지 않으면 {}를 준다. 요금 때문에 운행 종료가 막히지 않게 하려는
    것이고, 까닭은 정산 워커가 로그에 남긴다.
    아무도 타지 않은 일행은 들어 있지 않다. 상한이 걸리면 합이 미터 금액보다 작다.
    """
    try:
        *_, parties = await _calculate_shares(conn, trip_id)
    except SettlementError:
        return {}
    return {p.call_id: sum(_price(p)[1].values()) for p in parties}


async def settle_trip(conn: AsyncConnection, trip_id: str) -> bool:
    """정산했으면 True, 이미 정산한 운행이면 False."""
    async with conn.transaction():
        # 같은 운행을 동시에 정산하면 뒤에 온 쪽은 여기서 기다렸다가 아래에서 False로
        # 끝난다
        trip = await (
            await conn.execute(
                "select status, ended_at from trips where trip_id = %s for update",
                (trip_id,),
            )
        ).fetchone()
        if not trip or trip[0] not in ENDED:
            raise SettlementError(f"{trip_id}: 끝난 운행이 아닙니다")
        if await (
            await conn.execute(
                "select 1 from orders join trip_parties using (trip_party_id) where"
                " trip_id = %s",
                (trip_id,),
            )
        ).fetchone():
            return False
        split, extras, parties = await _calculate_shares(conn, trip_id)
        reports = await _list_holding_reports(conn, trip_id)
        held = await _list_interrupted_rides(conn, trip_id) | reports.keys()
        # 견적 기록이 없거나 모자란 외부 동승은 승객이 본 금액을 알 수 없어 진짜 돈을 바로
        # 청구하지 않는다. 운영자가 보고 청구하거나 취소한다. 가짜 결제사는 시연용이라
        # 견적 없이도 청구한다
        if not pg.FAKE:
            held |= {
                r
                for p in parties
                if p.mode == "EXTERNAL_POOL" and not p.is_quoted
                for r in p.before
            }
        for party in parties:
            await _insert_order(conn, party, trip[1], split, extras, held, reports)
        await apply_call_benefits(conn, trip_id)
    return True


async def _calculate_shares(
    conn: AsyncConnection, trip_id: str
) -> tuple[dict, dict, list[Party]]:
    """({구간: {사람: 똑같이 나눈 몫}}, {구간: {사람: 그 밖의 몫}}, 일행들)

    그 밖의 몫은 먼저 내린 뒤에 더 내는 돈이거나, 제안과 같은 방식으로 나눈 외부 동승의
    몫이다.
    """
    segments = await _list_segments(conn, trip_id)
    riders, parties = await _list_passengers(conn, trip_id)
    exits = await _list_early_exits(conn, trip_id) if EARLY_EXIT_FARE else {}
    quote = await _find_quote(conn, trip_id)
    try:
        ridden = split_trip(segments, riders)
        split, extras = (
            split_early_exits(segments, riders, exits) if exits else (ridden, {})
        )
    except ValueError as e:
        raise SettlementError(str(e)) from None

    # 견적의 일행 가운데 한 일행이라도 타지 않았으면 호출료가 없다
    calls = {terms[0] for terms in parties.values()}
    pool_fees = {}
    if quote and quote.solos.keys() <= calls:
        fees = allocate(quote.pool_fee, list(quote.solos.values()))
        pool_fees = dict(zip(quote.solos, fees))
    pool = _find_pool_parties(quote, riders, parties) if quote else None
    pooled = None
    if pool:
        shares, *tables = split_pool(segments, riders, quote.pool_fee, pool)
        # 똑같이 나눈 몫이 아니어서 나머지 1원을 따로 적지 않는다
        split, extras, pooled = {}, shares, tuple(tables)
    # 모두 타고 끝까지 갔는데 pooled가 없으면 견적이 모자란 것이다
    is_quoted = quote is not None and (
        pooled is not None or quote.is_interrupted or calls < quote.solos.keys()
    )

    def total(party_id, *tables):
        return {
            r.ride_id: sum(
                shares.get(r.ride_id, 0)
                for table in tables
                for shares in table.values()
            )
            for r in riders
            if r.party_id == party_id
        }

    return (
        split,
        extras,
        [
            Party(
                party_id,
                *terms,
                total(party_id, split, extras),
                total(party_id, ridden),
                pool_fees.get(terms[0], 0),
                pooled,
                is_quoted,
            )
            for party_id, terms in parties.items()
        ],
    )


async def _find_quote(conn: AsyncConnection, trip_id: str) -> Quote | None:
    """확정된 제안의 견적. 두 일행 이상의 견적이 온전히 남아 있을 때만 준다."""
    row = await (
        await conn.execute(
            "select q.quote_body, t.status = 'INTERRUPTED', (select"
            " jsonb_object_agg(r.ride_id, r.participant_id) from trip_passengers r join"
            " trip_parties p using (trip_party_id) where p.trip_id = t.trip_id) from"
            " trips t join dispatch_context x on x.proposal_id = t.final_proposal_id"
            " join dispatch_quotes q using (quote_id) where t.trip_id = %s",
            (trip_id,),
        )
    ).fetchone()
    body, is_interrupted, people = row or ({}, False, {})
    parties = (body or {}).get("parties") or []
    solos = {p["call_id"]: p.get("solo_estimate_krw") for p in parties}
    pool_fee = (body or {}).get("pool_fee_krw")
    if len(solos) < 2 or pool_fee is None or not all(solos.values()):
        return None
    estimates = {
        share["participant_id"]: share["estimate_krw"]
        for p in parties
        for share in p.get("shares") or []
    }
    return Quote(
        pool_fee,
        solos,
        {ride: estimates.get(who, 0) for ride, who in (people or {}).items()},
        is_interrupted,
    )


def _find_pool_parties(
    quote: Quote, riders: list[Passenger], parties: dict
) -> list[PoolParty] | None:
    """제안과 같은 방식으로 나눌 외부 동승의 일행들. 견적에 적힌 순서다.

    견적의 일행이 모두 타고 끝까지 간 운행만 해당한다. 한 일행만 탔거나 중단된 운행,
    견적에 1인 금액이 없는 운행은 None이고 구간마다 탄 사람끼리 나눈다.
    """
    found = {terms[0]: (i, terms) for i, terms in parties.items()}
    if (
        quote.is_interrupted
        or found.keys() != quote.solos.keys()
        or any(terms[4] != "EXTERNAL_POOL" for terms in parties.values())
        or not all(quote.estimates.get(r.ride_id) for r in riders)
    ):
        return None
    return [
        PoolParty(
            solo,
            found[call][1][2],
            {
                r.ride_id: quote.estimates[r.ride_id]
                for r in riders
                if r.party_id == found[call][0]
            },
        )
        for call, solo in quote.solos.items()
    ]


async def _list_early_exits(
    conn: AsyncConnection, trip_id: str
) -> dict[str, EarlyExit]:
    """{사람: 원래 내릴 지점과 1인 예상액}.

    예상액은 대표가 동의한 제안의 견적에 있다. 중단된 운행은 원래 목적지까지 갔을지 알
    수 없어 뺀다.
    """
    rows = await (
        await conn.execute(
            "select e.ride_id, s.sequence, (select jsonb_path_query_first(q.quote_body,"
            " '$.parties[*].shares[*] ? (@.participant_id == $who).estimate_krw',  "
            " jsonb_build_object('who', r.participant_id))::int from dispatch_context x"
            " join dispatch_quotes q using (quote_id) where x.proposal_id ="
            " p.accepted_proposal_id) from trip_events e join trips t on t.trip_id ="
            " e.trip_id left join trip_passengers r on r.ride_id = e.ride_id left join"
            " trip_parties p on p.trip_party_id = r.trip_party_id left join trip_stops"
            " s on s.trip_id = e.trip_id and s.stop_id = e.reason where e.trip_id = %s"
            " and e.event_type = 'EARLY_ALIGHTED' and t.status <> 'INTERRUPTED' order"
            " by e.event_no",
            (trip_id,),
        )
    ).fetchall()
    return {
        ride_id: EarlyExit(planned, estimate) for ride_id, planned, estimate in rows
    }


async def _list_interrupted_rides(conn: AsyncConnection, trip_id: str) -> set[str]:
    """중단한 곳에서 내려 끝까지 못 간 사람. 모두 내린 뒤에 중단했으면 없다."""
    cur = await conn.execute(
        "select ride_id from trip_passengers r join trip_stops s on s.stop_id ="
        " r.dropoff_stop_id where s.trip_id = %s and s.status = 'INTERRUPTED'",
        (trip_id,),
    )
    return {ride_id for (ride_id,) in await cur.fetchall()}


async def _list_holding_reports(conn: AsyncConnection, trip_id: str) -> dict[str, str]:
    """{탑승 기록: 그 승객이 낸 미탑승이나 조기 하차 신고}. 처리가 끝난 신고는 뺀다."""
    cur = await conn.execute(
        "select distinct on (l.ride_id) l.ride_id, c.case_id from cases c join"
        " case_links l using (case_id) join trip_passengers r on r.ride_id = l.ride_id"
        " join trip_parties p on p.trip_party_id = r.trip_party_id join"
        " party_members m on m.participant_id = r.participant_id and m.member_id ="
        " c.member_id where p.trip_id = %s and c.kind = 'REPORT' and c.category ="
        " any(%s) and c.status <> 'RESOLVED' order by l.ride_id, c.case_no",
        (trip_id, list(HOLDING_REPORTS)),
    )
    return dict(await cur.fetchall())


async def _list_segments(conn: AsyncConnection, trip_id: str) -> list[Segment]:
    rows = await (
        await conn.execute(
            "select s.segment_id, a.sequence, b.sequence, s.meter_fare, s.rider_count,"
            " s.status from trip_segments s join trip_stops a on a.stop_id ="
            " s.from_stop_id left join trip_stops b on b.stop_id = s.to_stop_id where"
            " s.trip_id = %s order by s.sequence",
            (trip_id,),
        )
    ).fetchall()
    if not rows or any(row[5] != "CLOSED" for row in rows):
        raise SettlementError(f"{trip_id}: 닫히지 않은 구간이 있습니다")
    if any(before[2] != after[1] for before, after in zip(rows, rows[1:])):
        raise SettlementError(f"{trip_id}: 구간이 이어지지 않습니다")
    return [Segment(*row[:5]) for row in rows]


async def _list_passengers(
    conn: AsyncConnection, trip_id: str
) -> tuple[list[Passenger], dict]:
    """실제로 탄 사람을 먼저 신청한 순서로. 미탑승자와 출발 전에 빠진 일행은 뺀다."""
    rows = await (
        await conn.execute(
            "select r.ride_id, trip_party_id, a.sequence, b.sequence, call_id,"
            " c.policy_id, c.agreed_cap, c.payment_type, c.mode, case when"
            " c.scheduled_at is null then 0 else %s end from trip_passengers r"
            " join trip_parties p using (trip_party_id) join trips t on t.trip_id ="
            " p.trip_id join calls c using (call_id) join party_members m on"
            " m.participant_id = r.participant_id left join trip_stops a on a.stop_id ="
            " r.pickup_stop_id left join trip_stops b on b.stop_id = r.dropoff_stop_id"
            " where p.trip_id = %s and r.status in ('BOARDED', 'ALIGHTED') and"
            " (p.left_at is null or p.left_at >= t.started_at) order by"
            " c.requested_at, c.call_no, m.invite_seq",
            (BOOKING_FEE_KRW, trip_id),
        )
    ).fetchall()
    if any(row[2] is None or row[3] is None for row in rows):
        raise SettlementError(f"{trip_id}: 승하차 지점이 없는 승객이 있습니다")
    return [Passenger(*row[:4]) for row in rows], {row[1]: row[4:] for row in rows}


async def _insert_order(
    conn,
    party: Party,
    ended_at,
    split,
    extras,
    held: set[str],
    reports: dict[str, str],
) -> None:
    cap, payment_type = party.cap, party.payment_type
    before, after, fees = _price(party)
    # 0원은 보류할 것이 없다
    on_hold = {ride for ride, amount in after.items() if ride in held and amount}
    # 모두 보류면 아직 청구한 것이 없다
    status = "ESTIMATED" if len(on_hold) == len(after) else "BILLED"
    order_id = (
        await (
            await conn.execute(
                "insert into orders (trip_party_id, policy_id, base_fare, agreed_cap,"
                " final_fare, status, billed_at) values (%s, %s, %s, %s, %s, %s, case"
                " when %s = 'BILLED' then now() end) returning order_id",
                (
                    party.party_id,
                    party.policy_id,
                    sum(before.values()),
                    cap,
                    sum(after.values()),
                    status,
                    status,
                ),
            )
        ).fetchone()
    )[0]
    for ride_id, amount in after.items():
        # 현장 결제는 기사에게 직접 냈고, 0원은 낼 것이 없다. 보류한 사람은 냈다고 보지
        # 않는다
        is_held = ride_id in on_hold
        is_paid = not is_held and (payment_type == "ON_SITE" or amount == 0)
        basis = {
            "before_cap": before[ride_id],
            "cap": cap,
            "payment_type": payment_type,
        }
        # 먼저 내린 규칙으로 달라진 금액. 문의가 오면 두 금액을 견준다
        if party.before != party.ridden and not party.pooled:
            basis["ridden_only"] = party.ridden[ride_id]
        share_id = (
            await (
                await conn.execute(
                    "insert into order_shares (order_id, ride_id, amount,"
                    " effective_amount, basis, status, paid_at, settlement_status,"
                    " billing_hold, booking_fee, hold_case_id) values (%s, %s, %s,"
                    " %s, %s, %s, %s, %s, %s, %s, %s)"
                    " returning share_id",
                    (
                        order_id,
                        ride_id,
                        amount,
                        amount,
                        Jsonb(basis),
                        "PAID" if is_paid else "UNPAID",
                        ended_at if is_paid else None,
                        "ESTIMATED" if is_held else "BILLED",
                        is_held,
                        fees[ride_id],
                        reports.get(ride_id) if is_held else None,
                    ),
                )
            ).fetchone()
        )[0]
        parts = [
            (i, min(shares.values()), shares[ride_id] - min(shares.values()))
            for i, shares in split.items()
            if ride_id in shares
        ]
        parts += [
            (i, extra[ride_id], 0) for i, extra in extras.items() if ride_id in extra
        ]
        for segment_id, base, left in parts:
            await conn.execute(
                "insert into segment_shares (segment_id, ride_id, share_id,"
                " base_amount, remainder_won) values (%s, %s, %s, %s, %s)",
                (segment_id, ride_id, share_id, base, left),
            )
        if not is_held:
            await add_finalized_event(conn, share_id)
