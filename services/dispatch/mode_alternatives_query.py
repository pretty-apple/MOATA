"""배차를 기다리는 본인 호출에 보여 줄 다른 호출 방식을 조회한다 (#308). 저장하지 않으며 공개 응답(P18)은 A의 몫이다.

load() -> (conversion_rules.judge의 facts, DB 현재 시각)
supply({방식: basis}) -> {"candidates", "scope", "known_units"}  # #301과 같은 견적에서 만든다
select(basis, current, open_modes, candidates, scope, known_units, now)  # #307
reason이 None이고 offers가 비면 정상적으로 대안이 없는 것이다. 자료를 못 받은 것은 SUPPLY_FAILED다.
"""
from collections.abc import Awaitable, Callable, Mapping
from typing import NamedTuple

from dispatch.conversion_rules import HEADCOUNTS, judge

FIXED = ("call_id", "mode", "status", "version", "state_version", "route_version", "dispatch_generation", "wait_limit_at")


class Answer(NamedTuple):
    reason: str | None  # #300의 사유, VERSION_CONFLICT, SUPPLY_FAILED, BASIS_CHANGED, #307이 버린 사유
    offers: list
    shortages: dict


async def query(load: Callable[[], Awaitable], supply: Callable[[dict], Awaitable[dict]], select: Callable,
                member_id: str | None, state_version: int) -> Answer:
    facts, now = await load()
    reason, open_modes = _judge(facts, member_id, now)
    if reason:
        return Answer(reason, [], {})
    if type(state_version) is not int or state_version != facts["call"].get("state_version"):
        return Answer("VERSION_CONFLICT", [], {})  # 대안이 없다는 답도 지금 버전에만 한다
    basis = next(iter(open_modes.values()), None)
    if basis is None:
        return Answer(None, [], {})
    try:
        supplied = await supply(open_modes)
    except Exception:
        return Answer("SUPPLY_FAILED", [], {})
    if not (isinstance(supplied, Mapping) and isinstance(supplied.get("candidates"), Mapping) and {"scope", "known_units"} <= supplied.keys()):
        return Answer("SUPPLY_FAILED", [], {})

    facts, now = await load()  # 견적을 기다리는 사이 바뀌었으면 버린다
    reason, again = _judge(facts, member_id, now)
    if reason:
        return Answer(reason, [], {})
    if again != open_modes:
        return Answer("BASIS_CHANGED", [], {})
    fixed = {name: basis["from_mode" if name == "mode" else name] for name in FIXED}
    found = select(fixed, facts["call"], tuple(open_modes), supplied["candidates"], supplied["scope"], supplied["known_units"], now)
    if found.discarded:
        return Answer(found.discarded, [], {})
    return Answer("SUPPLY_FAILED" if found.shortages and not found.offers else None, found.offers, found.shortages)


def _judge(facts, member_id, now) -> tuple[str | None, dict]:
    """(전체를 막는 사유, {열린 방식: basis}). 조합이 맞지 않는 것은 막는 사유가 아니다."""
    verdicts = {target: judge(facts, member_id, target, now) for _, target in HEADCOUNTS}
    for verdict in verdicts.values():
        if not verdict.allowed and verdict.reason != "TARGET_INELIGIBLE":
            return verdict.reason, {}
    return None, {target: v.basis for target, v in verdicts.items() if v.allowed}
