"""하차 순서 계산 (P06). DB와 네트워크를 쓰지 않는다.

한 일행 최대 3명이거나, 두 일행 1+1 또는 2+1이다. 이동 시간은 받은 방향별 초만 쓰고, 없는 구간은 어림하지 않는다.
"""
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from itertools import accumulate, permutations
from types import MappingProxyType
from typing import Any

Costs = Mapping[tuple[str, str], int]  # (출발, 도착) → 초. 방향마다 다르다

COST_MISSING, COST_INVALID = "ROUTE_COST_MISSING", "ROUTE_COST_INVALID"
RIDERS_INVALID, ORDER_INVALID = "RIDERS_INVALID", "ROUTE_ORDER_INVALID"
DETOUR_LIMIT, NOT_FEASIBLE, NOT_EDITABLE = "DETOUR_LIMIT", "ROUTE_NOT_FEASIBLE", "ROUTE_NOT_EDITABLE"
PARTY_SIZES = ([1], [2], [3], [1, 1], [1, 2])


class RouteError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Rider:
    member_id: str
    party_id: str
    stop_id: str
    detour_limit_seconds: int | None = None  # 개인 한도. 없으면 공통 한도만 따른다


@dataclass(frozen=True)
class Stop:
    sequence: int
    stop_id: str
    arrival_seconds: int
    member_ids: tuple[str, ...]


@dataclass(frozen=True)
class RiderTime:
    member_id: str
    stop_id: str
    arrival_seconds: int
    direct_seconds: int
    detour_seconds: int


@dataclass(frozen=True)
class Route:
    stops: tuple[Stop, ...]
    times: tuple[RiderTime, ...]
    total_seconds: int

    @property
    def order(self) -> tuple[str, ...]:
        return tuple(stop.stop_id for stop in self.stops)


def _is_seconds(value: Any) -> bool:
    return type(value) is int and value >= 0  # bool도 int라서 isinstance로는 걸러지지 않는다


def freeze_costs(costs: Costs) -> Costs:
    """값을 검사하고, 원본을 고쳐도 바뀌지 않는 읽기 전용 표를 준다."""
    table = dict(costs)
    for leg, seconds in table.items():
        is_leg = isinstance(leg, tuple) and len(leg) == 2 and all(isinstance(point, str) and point for point in leg)
        if not is_leg or not _is_seconds(seconds):
            raise RouteError(COST_INVALID)
    return MappingProxyType(table)


def _seconds(costs: Costs, start: str, to: str) -> int:
    if (start, to) not in costs:
        raise RouteError(COST_MISSING)
    seconds = costs[start, to]
    if not _is_seconds(seconds):
        raise RouteError(COST_INVALID)
    return seconds


def _checked(origin_id: str, riders: Iterable[Rider], common_limit_seconds: int) -> tuple[Rider, ...]:
    riders = tuple(riders)
    is_valid = (
        sorted(Counter(r.party_id for r in riders).values()) in PARTY_SIZES
        and len({r.member_id for r in riders}) == len(riders)
        and all(r.stop_id and r.stop_id != origin_id for r in riders)
        and all(r.detour_limit_seconds is None or _is_seconds(r.detour_limit_seconds) for r in riders)
        and _is_seconds(common_limit_seconds))
    if not is_valid:
        raise RouteError(RIDERS_INVALID)
    return riders


def evaluate(origin_id: str, riders: Iterable[Rider], costs: Costs, common_limit_seconds: int, order: Iterable[str]) -> Route:
    """이 순서로 갈 때의 시간. 한 사람이라도 개인 한도나 공통 한도를 넘으면 DETOUR_LIMIT다."""
    riders, order = _checked(origin_id, riders, common_limit_seconds), tuple(order)
    if sorted(order) != sorted({r.stop_id for r in riders}):
        raise RouteError(ORDER_INVALID)
    reached = dict(zip(order, accumulate(_seconds(costs, start, to) for start, to in zip((origin_id, *order), order))))
    direct = {stop: _seconds(costs, origin_id, stop) for stop in order}
    times = tuple(RiderTime(r.member_id, r.stop_id, reached[r.stop_id], direct[r.stop_id], max(0, reached[r.stop_id] - direct[r.stop_id]))
                  for r in riders)
    for rider, time in zip(riders, times):
        personal = common_limit_seconds if rider.detour_limit_seconds is None else rider.detour_limit_seconds
        if time.detour_seconds > min(personal, common_limit_seconds):
            raise RouteError(DETOUR_LIMIT)
    stops = tuple(Stop(i, stop, reached[stop], tuple(r.member_id for r in riders if r.stop_id == stop)) for i, stop in enumerate(order, 1))
    return Route(stops, times, reached[order[-1]])


def recommend(origin_id: str, riders: Iterable[Rider], costs: Costs, common_limit_seconds: int) -> Route:
    """한도를 지키는 순서 가운데 총 시간이 가장 짧은 것. 같으면 정차 ID 사전순이다.

    모르는 구간이 하나라도 있으면 그 순서가 더 나을 수 있으므로 남은 것 중에서 고르지 않고 막는다.
    """
    riders = _checked(origin_id, riders, common_limit_seconds)
    possible = []
    for order in permutations(sorted({r.stop_id for r in riders})):
        try:
            possible.append(evaluate(origin_id, riders, costs, common_limit_seconds, order))
        except RouteError as error:
            if error.code != DETOUR_LIMIT:
                raise
    if not possible:
        raise RouteError(NOT_FEASIBLE)
    return min(possible, key=lambda route: (route.total_seconds, route.order))


def reorder(origin_id: str, riders: Iterable[Rider], costs: Costs, common_limit_seconds: int, order: Iterable[str]) -> Route:
    """일행끼리만 타고 정차가 둘 이상일 때 전체 순서를 바꾼다. 추천으로 되돌릴 때도 추천 순서를 넣어 부른다."""
    riders = _checked(origin_id, riders, common_limit_seconds)
    if len({r.party_id for r in riders}) != 1 or len({r.stop_id for r in riders}) < 2:
        raise RouteError(NOT_EDITABLE)
    return evaluate(origin_id, riders, costs, common_limit_seconds, order)
