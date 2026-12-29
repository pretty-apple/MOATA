"""대기 중인 호출에 지금 보여 줄 수 있는 다른 호출 방식을 고르는 읽기 전용 판정.

#301의 견적 형태가 정해지기 전이라 내부 원시값만 받는다. 견적·예측 조회, 전환, 저장은 하지 않는다.

basis = 열림을 판정할 때 본 {"call_id", "mode", "status", "version", "state_version", "route_version", "dispatch_generation", "wait_limit_at"}
current = 지금 저장된 같은 항목(마감 제외), open_modes = #300이 허용한 목표 방식
candidates = {방식: {"ref", "duration_seconds", "amount", "amount_unit", "quote_expires_at", "forecast_expires_at", "forecast_scope",
                     "within_limits": 도보·도착·정원·요금 제한을 모두 지키는가}}  # 자료를 못 받은 방식은 빠지거나 None
scope = 지금 호출의 (행사, 구역, 시간대). 예측은 세 값이 모두 있는 같은 범위의 것만 쓴다.
known_units = 근거가 있는 금액 적용 단위. 정해진 목록이 없어 부르는 쪽이 주며, 그 밖의 단위는 쓰지 않는다.
"""
from collections.abc import Collection, Mapping
from datetime import datetime
from typing import NamedTuple

FIXED = ("call_id", "mode", "status", "version", "state_version", "route_version", "dispatch_generation")


class Alternatives(NamedTuple):
    discarded: str | None  # 전체를 버리는 사유: BASIS_CHANGED, WAIT_EXPIRED, BASIS_INSUFFICIENT
    offers: list[dict]
    shortages: dict[str, str]  # {방식: MISSING | INCOMPLETE | UNKNOWN_UNIT | EXPIRED | FORECAST_MISMATCH}. 정상 탈락은 넣지 않는다


def select(basis: Mapping, current: Mapping, open_modes: Collection[str], candidates: Mapping, scope: tuple, known_units: Collection[str],
           now: datetime) -> Alternatives:
    try:
        if any(basis[name] != current[name] for name in FIXED):
            return Alternatives("BASIS_CHANGED", [], {})
        deadline = basis["wait_limit_at"]
        if not (_is_aware(deadline) and _is_aware(now) and _is_scope(scope) and _is_units(known_units)):
            return Alternatives("BASIS_INSUFFICIENT", [], {})
        if now >= deadline:
            return Alternatives("WAIT_EXPIRED", [], {})
    except (KeyError, TypeError):
        return Alternatives("BASIS_INSUFFICIENT", [], {})

    offers, shortages = [], {}
    for mode in sorted(set(open_modes) - {current["mode"]}):
        found = candidates.get(mode)
        if found is None:
            shortages[mode] = "MISSING"
        elif not _is_complete(found):
            shortages[mode] = "INCOMPLETE"
        elif found["amount_unit"] not in known_units:
            shortages[mode] = "UNKNOWN_UNIT"
        elif tuple(found["forecast_scope"]) != tuple(scope):
            shortages[mode] = "FORECAST_MISMATCH"
        elif now >= (expires_at := min(deadline, found["quote_expires_at"], found["forecast_expires_at"])):
            shortages[mode] = "EXPIRED"
        elif found["within_limits"]:
            offers.append({"mode": mode, **{name: found[name] for name in ("ref", "duration_seconds", "amount", "amount_unit")},
                           "expires_at": expires_at})
    return Alternatives(None, offers, shortages)


def _is_aware(moment) -> bool:
    return isinstance(moment, datetime) and moment.utcoffset() is not None


def _is_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_units(value) -> bool:
    """문자열 하나는 부분 일치로 통과하므로 모음만 받는다."""
    return isinstance(value, (tuple, list, set, frozenset)) and all(map(_is_text, value))


def _is_scope(value) -> bool:
    return isinstance(value, (tuple, list)) and len(value) == 3 and all(map(_is_text, value))


def _is_complete(found) -> bool:
    """방식 하나의 응답. 모양이 다르면 그 방식만 자료 부족이다."""
    return (isinstance(found, Mapping) and all(_is_text(found.get(name)) for name in ("ref", "amount_unit"))
            and all(type(found.get(name)) is int and found[name] >= 0 for name in ("duration_seconds", "amount"))
            and all(_is_aware(found.get(name)) for name in ("quote_expires_at", "forecast_expires_at"))
            and isinstance(found.get("within_limits"), bool) and _is_scope(found.get("forecast_scope")))
