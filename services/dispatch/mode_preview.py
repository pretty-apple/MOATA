"""호출 방식 전환 전에 대표가 동의할 새 금액과 시간을 확인하는 내부 계산 (#301). 읽기만 하며 공개 API는 #339(A)가 맡는다.

load() -> (conversion_rules.judge의 facts, DB 현재 시각)
supply(basis) -> {amount_krw, duration_seconds, headcount, route_plan_id, route_version, quote_ref, valid_until}
  amount_krw는 혜택 차감 전 일행 예상 총액(원)이고 route_plan_id는 일행 전용일 때만 있다.

전환용 견적 참조와 유효기한은 아직 발급하는 곳이 없다. 공급에 없으면 여기서 만들지 않고 QUOTE_INVALID로 막는다.
"""
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import NamedTuple

from dispatch.conversion_rules import judge


class Preview(NamedTuple):
    reason: str | None  # conversion_rules의 사유, VERSION_CONFLICT, SUPPLY_FAILED, QUOTE_INVALID, BASIS_CHANGED, QUOTE_EXPIRED
    data: dict | None


async def preview(load: Callable[[], Awaitable[tuple[dict, datetime]]], supply: Callable[[dict], Awaitable[dict]],
                  member_id: str, state_version: int, target_mode: str) -> Preview:
    facts, now = await load()
    first = judge(facts, member_id, target_mode, now)
    if not first.allowed:
        return Preview(first.reason, None)
    basis = first.basis
    if type(state_version) is not int or state_version != basis["state_version"]:
        return Preview("VERSION_CONFLICT", None)
    try:
        quote = await supply(basis)
    except Exception:
        return Preview("SUPPLY_FAILED", None)
    if not _is_quote(quote, basis):
        return Preview("QUOTE_INVALID", None)

    facts, now = await load()  # 공급을 기다리는 사이 바뀌었으면 받은 견적을 버린다
    again = judge(facts, member_id, target_mode, now)
    if not again.allowed:
        return Preview(again.reason, None)
    if again.basis != basis:
        return Preview("BASIS_CHANGED", None)
    until = min(quote["valid_until"], basis["wait_limit_at"])
    if now >= until:
        return Preview("QUOTE_EXPIRED", None)
    return Preview(None, {
        "call_id": basis["call_id"], "target_mode": target_mode, "state_version": basis["state_version"], "valid_until": until,
        **{name: quote[name] for name in ("headcount", "amount_krw", "duration_seconds", "quote_ref", "route_plan_id")}})


def _is_quote(quote, basis: dict) -> bool:
    """단위와 정수, 참조와 기한, 판정한 인원·확정 경로와의 일치."""
    try:
        until, ref = quote["valid_until"], quote["quote_ref"]
        return (all(type(quote[name]) is int and quote[name] > 0 for name in ("amount_krw", "duration_seconds"))
                and isinstance(ref, str) and bool(ref.strip()) and isinstance(until, datetime) and until.utcoffset() is not None
                and quote["headcount"] == basis["headcount"] and quote["route_version"] == basis["route_version"]
                and quote["route_plan_id"] == basis["conditions"]["route_plan_id"])
    except (KeyError, TypeError):
        return False
