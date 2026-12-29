"""호출 방식 전환 전에 대표가 동의할 새 금액과 시간을 확인하는 내부 계산 (#301). 읽기만 하며 공개 API는 #339(A)가 맡는다.

load() -> (conversion_rules.judge의 facts, DB 현재 시각)
supply(basis) -> {quote_id, issued_at, quote_ref, valid_until, rep_id, policy_version, amount_krw, own_amount_krw,
                  duration_seconds, headcount, route_plan_id, route_version}
  quote_id는 A가 발급하는 불투명한 동의 대상이고 quote_ref는 원 요금 계산의 참조다. amount_krw는 혜택 차감 전 일행 총액(원),
  own_amount_krw는 대표 본인이 낼 금액이다. route_plan_id는 일행 전용일 때만 있다.
기한은 발급 후 60초, 최초 절대 마감, 원 견적 기한 가운데 가장 이른 시각이다.

발급하는 곳이 아직 없는 값은 만들지 않고 QUOTE_INVALID로 막는다. preview가 돌려준 data를 보관하는 일은 호출자 몫이다.
"""
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import NamedTuple

from dispatch.conversion_rules import judge

LIFETIME = timedelta(seconds=60)
QUOTED = ("headcount", "amount_krw", "own_amount_krw", "duration_seconds", "quote_id", "quote_ref", "policy_version",
          "rep_id", "route_plan_id", "route_version")


class Preview(NamedTuple):
    # conversion_rules의 사유, VERSION_CONFLICT, SUPPLY_FAILED, QUOTE_INVALID, BASIS_CHANGED, QUOTE_EXPIRED, QUOTE_CHANGED, PRICE_INCREASED
    reason: str | None
    data: dict | None


async def preview(load: Callable[[], Awaitable[tuple[dict, datetime]]], supply: Callable[[dict], Awaitable[dict]],
                  member_id: str, state_version: int, target_mode: str) -> Preview:
    return (await _quoted(load, supply, member_id, state_version, target_mode))[0]


async def recheck(load: Callable[[], Awaitable[tuple[dict, datetime]]], supply: Callable[[dict], Awaitable[dict]],
                  member_id: str, state_version: int, shown: dict, quote_id: str, total_krw: int) -> Preview:
    """대표가 동의한 시점의 재검사. shown은 preview가 돌려준 data다.

    조건이 같고 총액과 본인액이 늘지 않았을 때만 지금 금액으로 받는다. 동의 대상은 처음 보여 준 것을 유지하고, 기한은 두 견적 가운데 이른 쪽이다.
    """
    fresh, now = await _quoted(load, supply, member_id, state_version, shown["target_mode"])
    if fresh.reason:
        return fresh
    data = fresh.data
    if quote_id != shown["quote_id"] or type(total_krw) is not int or total_krw != shown["amount_krw"]:
        return Preview("QUOTE_INVALID", None)
    if data["basis"] != shown["basis"]:
        return Preview("BASIS_CHANGED", None)
    if now >= shown["valid_until"]:
        return Preview("QUOTE_EXPIRED", None)
    if data["policy_version"] != shown["policy_version"]:
        return Preview("QUOTE_CHANGED", None)
    if data["amount_krw"] > shown["amount_krw"] or data["own_amount_krw"] > shown["own_amount_krw"]:
        return Preview("PRICE_INCREASED", None)
    return Preview(None, data | {"quote_id": shown["quote_id"], "valid_until": min(shown["valid_until"], data["valid_until"])})


async def _quoted(load, supply, member_id: str, state_version: int, target_mode: str) -> tuple[Preview, datetime | None]:
    facts, now = await load()
    first = judge(facts, member_id, target_mode, now)
    if not first.allowed:
        return Preview(first.reason, None), None
    basis = first.basis
    if type(state_version) is not int or state_version != basis["state_version"]:
        return Preview("VERSION_CONFLICT", None), None
    try:
        quote = await supply(basis)
    except Exception:
        return Preview("SUPPLY_FAILED", None), None
    if not _is_quote(quote, basis):
        return Preview("QUOTE_INVALID", None), None

    facts, now = await load()  # 공급을 기다리는 사이 바뀌었으면 받은 견적을 버린다
    again = judge(facts, member_id, target_mode, now)
    if not again.allowed:
        return Preview(again.reason, None), None
    if again.basis != basis:
        return Preview("BASIS_CHANGED", None), None
    if quote["issued_at"] > now:
        return Preview("QUOTE_INVALID", None), None
    until = min(quote["issued_at"] + LIFETIME, quote["valid_until"], basis["wait_limit_at"])
    if now >= until:
        return Preview("QUOTE_EXPIRED", None), None
    return Preview(None, {
        "call_id": basis["call_id"], "target_mode": target_mode, "state_version": basis["state_version"], "valid_until": until,
        "basis": basis, **{name: quote[name] for name in QUOTED}}), now


def _is_quote(quote, basis: dict) -> bool:
    """단위와 정수, 참조와 시각, 판정한 대표·인원·확정 경로와의 일치."""
    try:
        policy = quote["policy_version"]
        return (all(type(quote[name]) is int and quote[name] > 0 for name in ("amount_krw", "duration_seconds"))
                and type(quote["own_amount_krw"]) is int and 0 <= quote["own_amount_krw"] <= quote["amount_krw"]
                and all(type(quote[name]) is int for name in ("headcount", "route_version"))
                and all(_is_text(quote[name]) for name in ("quote_id", "quote_ref"))
                and (_is_text(policy) or type(policy) is int and policy > 0)
                and all(isinstance(quote[name], datetime) and quote[name].utcoffset() is not None for name in ("issued_at", "valid_until"))
                and quote["rep_id"] == basis["rep_id"] and quote["headcount"] == basis["headcount"]
                and quote["route_version"] == basis["route_version"] and quote["route_plan_id"] == basis["conditions"]["route_plan_id"])
    except (KeyError, TypeError):
        return False


def _is_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())
