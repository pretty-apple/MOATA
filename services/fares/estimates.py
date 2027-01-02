from datetime import datetime, time, timedelta, timezone
from fractions import Fraction
from typing import Annotated, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

KOREA = timezone(timedelta(hours=9))
Count = Annotated[int, Field(ge=0)]
Positive = Annotated[int, Field(gt=0)]
Percent = Annotated[int, Field(ge=0, le=100)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Surcharge(Strict):
    starts: time
    ends: time
    percent: Percent


class Meter(Strict):
    base_krw: Positive
    base_meters: Count
    step_krw: Positive
    step_meters: Positive
    step_seconds: Positive
    slow_percent: Percent
    surcharges: list[Surcharge]


class Level(Strict):
    waiting_per_taxi: Count
    driver_percent: Percent
    idle_seconds: Count
    extra_seconds: Count


class Pool(Strict):
    levels: Annotated[list[Level], Field(min_length=1)]
    min_discount_percent: Percent
    min_driver_gain_percent: Count
    cap_margin_krw: Count
    fee_cap_krw: Count | None
    pickup_seconds: Positive
    return_percent: Percent


class FareRule(Strict):
    meters: dict[str, Meter]
    pool: Pool
    cancel_fee_krw: Count


class Leg(NamedTuple):
    meters: int
    seconds: int
    on_board: tuple[str, ...]


class Party(NamedTuple):
    call_id: str
    rule: FareRule
    solo_legs: list[Leg]
    invited: list[str]
    agreed_cap: int | None


def allocate(total: int, weights: list) -> list[int]:
    whole = sum(weights)
    shares = [int(total * Fraction(w) / whole) for w in weights]
    left = total - sum(shares)
    for i, weight in enumerate(weights):
        if left and weight:
            shares[i] += 1
            left -= 1
    return shares


def meter_fare(meter: Meter, meters: int, seconds: int, at: datetime) -> int:
    ticks = int(Fraction(max(0, meters - meter.base_meters), meter.step_meters) + Fraction(seconds * meter.slow_percent, meter.step_seconds * 100))
    return ((meter.base_krw + ticks * meter.step_krw) * (100 + surcharge_percent(meter, at)) + 5000) // 10000 * 100


def surcharge_percent(meter: Meter, at: datetime) -> int:
    clock = at.astimezone(KOREA).time()
    return max((s.percent for s in meter.surcharges if _is_between(clock, s.starts, s.ends)), default=0)


def _is_between(clock: time, starts: time, ends: time) -> bool:
    return starts <= clock < ends if starts < ends else clock >= starts or clock < ends


def leg_fares(meter: Meter, legs: list[Leg], at: datetime) -> list[int]:
    fares, meters, seconds, before = [], 0, 0, 0
    for leg in legs:
        meters, seconds = meters + leg.meters, seconds + leg.seconds
        fare = meter_fare(meter, meters, seconds, at)
        fares.append(fare - before)
        before = fare
    return fares


def pick_level(pool: Pool, waiting: int, taxis: int) -> Level:
    levels = sorted(pool.levels, key=lambda level: level.waiting_per_taxi)
    return next((level for level in reversed(levels) if waiting >= level.waiting_per_taxi * taxis), levels[0])


def quote_alone(party: Party, taxi_type: str, at: datetime) -> dict:
    fares = leg_fares(party.rule.meters[taxi_type], party.solo_legs, at)
    metered = sum(fares)
    cap = metered + party.rule.pool.cap_margin_krw
    return {"leg_fares_krw": fares, "estimated_income_krw": metered, "metered_krw": metered, "pool_fee_krw": 0, "driver_percent": 0,
            "parties": [_party_quote(party, taxi_type, at, metered, metered, cap)]}


def quote_pool(parties: list[Party], taxi_type: str, legs: list[Leg], at: datetime, level: Level) -> dict | None:
    rule = parties[0].rule
    if any(p.rule != rule for p in parties):
        return None
    pool, meter = rule.pool, rule.meters[taxi_type]
    solos = [sum(leg_fares(meter, p.solo_legs, at)) for p in parties]
    seconds = [sum(leg.seconds for leg in p.solo_legs) for p in parties]
    fares = leg_fares(meter, legs, at)
    metered, whole = sum(fares), sum(solos)
    if metered >= whole:
        return None

    around = level.idle_seconds + pool.pickup_seconds
    best = max(solo / (Fraction(s * (100 + pool.return_percent), 100) + around) for solo, s in zip(solos, seconds))
    busy = sum(leg.seconds for leg in legs) + Fraction(max(seconds) * pool.return_percent, 100) + around + level.extra_seconds
    least = -int(-best * busy * (100 + pool.min_driver_gain_percent) // 100)
    fee = max(metered + (whole - metered) * level.driver_percent // 100, least) - metered
    if pool.fee_cap_krw is not None:
        # 호출료는 미터 요금만큼 커진다. 상한도 같은 할증률로 올리지 않으면 심야에 기사 최소 수입을 못 채워 제안이 사라진다
        cap = pool.fee_cap_krw * (100 + surcharge_percent(meter, at)) // 100
        fee = min(fee, cap * whole // max(solos))
    income = metered + fee
    paid = allocate(income, solos)
    limits = [solo * (100 - pool.min_discount_percent) // 100 for solo in solos]
    if income < least or any(pay > limit for pay, limit in zip(paid, limits)):
        return None
    return {"leg_fares_krw": fares, "estimated_income_krw": income, "metered_krw": metered, "pool_fee_krw": fee, "driver_percent": level.driver_percent,
            "parties": [_party_quote(p, taxi_type, at, solo, pay, min(pay + pool.cap_margin_krw, limit))
                        for p, solo, pay, limit in zip(parties, solos, paid, limits)]}


def _party_quote(party: Party, taxi_type: str, at: datetime, solo: int, pay: int, cap: int) -> dict:
    if party.agreed_cap is not None:
        cap = min(cap, party.agreed_cap)
    pay = min(pay, cap)
    weights = dict.fromkeys(party.invited, Fraction(0))
    for fare, leg in zip(leg_fares(party.rule.meters[taxi_type], party.solo_legs, at), party.solo_legs):
        for participant in leg.on_board:
            weights[participant] += Fraction(fare, len(leg.on_board))
    shares = allocate(pay, list(weights.values()))
    return {"call_id": party.call_id, "solo_estimate_krw": solo, "pooled_estimate_krw": pay, "saving_krw": solo - pay, "offered_cap_krw": cap,
            "shares": [{"participant_id": i, "estimate_krw": won} for i, won in zip(weights, shares)]}


def has_cancel_fee(mode: str, taxi_type: str | None, *, is_reserved: bool, is_assigned: bool, is_by_customer: bool) -> bool | None:
    """수수료가 붙는 취소인지. 택시 종류를 몰라 정할 수 없으면 None이다."""
    if not (is_assigned and is_by_customer and mode == "SOLO"):
        return False
    if is_reserved:
        return True
    return None if taxi_type is None else taxi_type == "DELUXE"


def cancel_fee(rule: FareRule, mode: str, taxi_type: str, *, is_reserved: bool, is_assigned: bool, is_by_customer: bool) -> int:
    is_charged = has_cancel_fee(mode, taxi_type, is_reserved=is_reserved, is_assigned=is_assigned, is_by_customer=is_by_customer)
    return rule.cancel_fee_krw if is_charged else 0
