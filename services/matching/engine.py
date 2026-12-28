"""중형 외부 동승 후보 계산 (1+1, 2+1). DB와 네트워크를 쓰지 않는다.

match_contract는 B(배차)와 주고받는 계약 0.1(Job, JobResult)을, match는 우리 DB에서 읽은 호출(MatchInput)을 받는다.
형식은 나뉘어 있고 경로, 짝 조건, 순위 계산은 같이 쓴다. 시각은 UTC, 시간은 초, 거리는 m이다.
이동 시간은 받은 값만 쓴다. 없는 구간은 어림하지 않고 그 경로를 버린다.
"""
import hashlib
import json
import logging
import time
from bisect import insort
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import accumulate, combinations, permutations
from typing import Annotated, Any, Literal, Self

from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

logger = logging.getLogger(__name__)

CONTRACT_VERSION = "0.1"
MAX_PARTY, MAX_PEOPLE = 2, 3
LIMIT = 20  # 승차 지점과 합계 인원마다 남기는 후보 수
SPOTS_PER_CHECK = 256  # 공통 지점을 찾는 동안 이만큼 볼 때마다 남은 시간을 확인한다
LEAD_SECONDS = 1  # DB 후보의 승차 시각을 출력 시각보다 이만큼은 뒤로 잡는다. 0초를 걷는 일행도 적는 사이에 늦지 않는다
DEADLINE_EXCEEDED, ROUTE_COST_MISSING = "DEADLINE_EXCEEDED", "ROUTE_COST_MISSING"
# 뒤에 있을수록 더 많은 조건을 통과한 것이다. 지점마다 이유가 다르면 가장 뒤의 것을 알린다
POINT_REASONS = ("NO_COMMON_POINT", "WALK_LIMIT", "WINDOW_CLOSED", "WAIT_LIMIT", ROUTE_COST_MISSING, "DETOUR_LIMIT")

Count = Annotated[int, Field(ge=1)]
Amount = Annotated[int, Field(ge=0)]
Legs = dict[tuple[str, str], tuple[int, int]]
OrderCosts = dict[tuple[str, ...], tuple[tuple[int, int], ...]]  # (승차 지점, 하차 순서대로) 한 번에 달린 길의 구간별 (초, m)


class Budget:
    """계산에 쓸 시간. 한 번 다 쓰면 계속 다 쓴 것으로 본다."""

    def __init__(self, deadline: float | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.deadline, self.clock, self.stopped = deadline, clock, False

    def spent(self) -> bool:
        self.stopped = self.stopped or (self.deadline is not None and self.clock() >= self.deadline)
        return self.stopped


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class PickupOption(Model):
    pickup_point_id: str
    walk_seconds: Amount


class Request(Model):
    call_id: str
    party_id: str
    representative_id: str
    version: Count
    headcount: Count
    gender: Literal["FEMALE", "MALE", "MIXED"]
    gender_rule: Literal["SAME", "ANY"]
    taxi_type: str
    pool_consent: bool
    eligible: bool
    max_size: Count
    walk_limit_seconds: Amount
    wait_limit_seconds: Amount
    detour_limit_seconds: Amount
    requested_at: AwareDatetime
    ready_at: AwareDatetime
    wait_limit_at: AwareDatetime
    pickups: tuple[PickupOption, ...]
    member_ids: tuple[str, ...]  # 일행마다 참여자 ID가 새로 생기므로 겹친 사람은 회원 ID로 찾는다
    dropoffs: tuple[str, ...]  # 승객마다 하나. 같은 곳에 내리면 같은 값을 두 번 적는다

    @property
    def matching_group(self) -> str:
        return f"MEDIUM:{self.gender}"


class Travel(Model):
    from_: str = Field(alias="from")
    to: str
    seconds: Amount
    meters: Amount


class MatchInput(Model):
    contract_version: Literal["0.1"]
    now: AwareDatetime
    requests: tuple[Request, ...]
    travel: tuple[Travel, ...]
    excluded_pairs: tuple[tuple[str, str], ...] = ()

    @model_validator(mode="after")
    def calls_are_unique(self) -> Self:
        if len({q.call_id for q in self.requests}) != len(self.requests):
            raise ValueError("같은 호출이 두 번 들어 있다")
        return self


class Window(Model):
    """[start_at, end_at). end_at에는 이미 늦었다."""
    start_at: AwareDatetime
    end_at: AwareDatetime


class Stop(Model):
    sequence: Count
    point_id: str
    arrival_seconds: Amount
    call_ids: tuple[str, ...]


class PartyPlan(Model):
    call_id: str
    party_id: str
    version: Count
    headcount: Count
    eligible: bool
    pool_consent: bool
    matching_group: str
    requested_at: AwareDatetime
    walk_seconds: Amount
    wait_seconds: Amount
    detour_seconds: Amount


class Candidate(Model):
    candidate_id: str
    route_plan_id: str  # 요금 견적이 같은 경로를 보고 계산했는지 확인할 때 쓴다
    route_plan_version: Count = 1
    matching_group: str
    pickup_point_id: str
    headcount: Count
    window: Window
    pickup_at: AwareDatetime
    duration_seconds: Amount
    distance_meters: Amount
    max_detour_seconds: Amount
    total_wait_seconds: Amount
    stops: tuple[Stop, ...]
    parties: tuple[PartyPlan, ...]


class Ineligible(Model):
    call_id: str
    reason: str


class MatchResult(Model):
    contract_version: Literal["0.1"] = CONTRACT_VERSION
    status: Literal["OK", "PARTIAL"]
    computed_at: AwareDatetime
    candidates: tuple[Candidate, ...]
    ineligible: tuple[Ineligible, ...]
    unevaluated_call_ids: tuple[str, ...] = ()  # PARTIAL일 때 차례가 오지 않은 호출. 다음 계산의 first로 준다


# 아래부터 B와 주고받는 계약 0.1. 칸을 더하거나 빼려면 B와 먼저 맞춘다

def parse_utc(value: Any) -> Any:
    """2026-12-24T13:04:01Z 꼴만 받는다."""
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or len(value) != 20:
        raise ValueError("UTC 초 단위 시각이 아니다")
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


Utc = Annotated[AwareDatetime, BeforeValidator(parse_utc)]
RouteVersion = Count | Annotated[str, Field(min_length=1)]  # 같은지만 비교하고 받은 그대로 돌려준다


class Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True, strict=True)


class Span(Wire):
    """[from, until). 걷는 시간은 이미 들어 있다."""
    from_: Utc = Field(alias="from")
    until: Utc


class PickupCandidate(Wire):
    zone_id: str
    pickup_point_id: str
    walk_seconds: Amount
    boarding_window: Span


class JobCall(Wire):
    call_id: str
    version: Count
    party_id: str
    requested_at: Utc
    wait_limit_at: Utc
    policy_id: str
    party_route_version: RouteVersion
    pickup_candidates: tuple[PickupCandidate, ...]


class Participant(Wire):
    participant_id: str
    invite_seq: Amount
    dropoff_id: str
    eligible: bool
    pool_consent: bool
    matching_group: str | None


class PartySnapshot(Wire):
    party_id: str
    rep_id: str
    route_version: RouteVersion
    mode: str
    taxi_type: str
    gender_rule: str
    headcount: Count
    max_size: Count
    ready_at: Utc
    walk_limit_seconds: Amount
    wait_limit_seconds: Amount
    detour_limit_seconds: Amount
    participants: tuple[Participant, ...]

    @property
    def member_ids(self) -> tuple[str, ...]:
        return tuple(p.participant_id for p in self.participants)

    @property
    def matching_group(self) -> str | None:
        """모두 같은 그룹일 때만 그 값을 준다."""
        groups = {p.matching_group for p in self.participants}
        return groups.pop() if len(groups) == 1 else None


class RouteCost(Wire):
    from_: str = Field(alias="from")
    to: str
    duration_seconds: Amount
    distance_m: Amount


class Job(Wire):
    contract_version: Literal["0.1"]
    job_id: str
    route_cost_version: RouteVersion
    as_of: Utc
    deadline: Utc
    excluded_combinations: tuple[tuple[str, str], ...]
    max_candidates_per_bucket: Count
    calls: tuple[JobCall, ...]
    party_snapshots: tuple[PartySnapshot, ...]
    route_costs: tuple[RouteCost, ...]

    @model_validator(mode="after")
    def is_consistent(self) -> Self:
        if len({c.call_id for c in self.calls}) != len(self.calls):
            raise ValueError("같은 호출이 두 번 들어 있다")
        if len({p.party_id for p in self.party_snapshots}) != len(self.party_snapshots):
            raise ValueError("같은 일행이 두 번 들어 있다")
        costs: dict[tuple[str, str], RouteCost] = {}
        if any(costs.setdefault((cost.from_, cost.to), cost) != cost for cost in self.route_costs):
            raise ValueError("같은 구간의 비용이 서로 다르다")
        return self


class CallRef(Wire):
    call_id: str
    version: Count
    party_route_version: RouteVersion


class PlanStop(Wire):
    sequence: Count
    stop_id: str
    alight: tuple[str, ...]
    eta: Utc


class PlanLeg(Wire):
    from_: str = Field(alias="from")
    to: str
    distance_m: Amount
    duration_seconds: Amount
    on_board: tuple[str, ...]


class PassengerTime(Wire):
    participant_id: str
    solo_seconds: Amount
    pooled_seconds: Amount
    detour_seconds: Amount


class RoutePlan(Wire):
    pickup_at: Utc
    stops: tuple[PlanStop, ...]
    legs: tuple[PlanLeg, ...]
    passenger_times: tuple[PassengerTime, ...]


class JobCandidate(Wire):
    candidate_id: str
    route_plan_id: str
    route_plan_version: Count
    calls: tuple[CallRef, ...]
    zone_id: str
    pickup_point_id: str
    boarding_window: Span
    seat_count: Count
    route_plan: RoutePlan


class PairReason(Wire):
    call_ids: tuple[str, str]
    reason: str


class JobResult(Wire):
    contract_version: Literal["0.1"] = CONTRACT_VERSION
    job_id: str
    route_cost_version: RouteVersion
    computed_at: Utc
    candidates: tuple[JobCandidate, ...]
    rejected: tuple[PairReason, ...]
    unevaluated: tuple[PairReason, ...]


def _floor(at: datetime) -> datetime:
    return at.astimezone(timezone.utc).replace(microsecond=0)


def _ceil(at: datetime) -> datetime:
    return _floor(at + timedelta(microseconds=999_999))


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]


def ineligible_reason(q: Request, now: datetime) -> str | None:
    if q.taxi_type != "MEDIUM":
        return "NOT_MEDIUM"
    if q.gender_rule != "SAME":
        return "GENDER_RULE"
    if not q.eligible:
        return "NOT_ELIGIBLE"
    if not q.pool_consent:
        return "NO_POOL_CONSENT"
    if q.gender == "MIXED":
        return "MIXED_PARTY"
    if q.headcount > MAX_PARTY:
        return "HEADCOUNT"
    if len(q.member_ids) != q.headcount or len(set(q.member_ids)) != q.headcount:
        return "DUPLICATE_PARTICIPANT"
    if q.max_size <= q.headcount:
        return "MAX_SIZE"
    if len(q.dropoffs) != q.headcount:
        return "DROPOFF_MISSING"
    if q.ready_at > now:
        return "NOT_READY"
    if q.wait_limit_at <= now:
        return "WAIT_EXPIRED"
    return None


def mismatch(a: Request | PartySnapshot, b: Request | PartySnapshot) -> str | None:
    """각자는 괜찮은 두 일행이 함께 탈 수 없는 이유."""
    if a.party_id == b.party_id:
        return "SAME_PARTY"
    if set(a.member_ids) & set(b.member_ids):
        return "DUPLICATE_PARTICIPANT"
    if a.matching_group != b.matching_group:
        return "GROUP_MISMATCH"
    if a.headcount + b.headcount > min(MAX_PEOPLE, a.max_size, b.max_size):
        return "MAX_SIZE"
    return None


def _in_turn(calls: Iterable[Any], first: Collection[str]) -> list[Any]:
    """first에 든 호출, 그다음 먼저 접수한 호출 순. 계산하는 차례일 뿐이고 후보의 순위와는 상관없다."""
    return sorted(calls, key=lambda c: (c.call_id not in first, c.requested_at, c.call_id))


def compatible_pairs(requests: Iterable[Request], excluded_pairs: Iterable[tuple[str, str]], now: datetime, budget: Budget | None = None,
                     first: Collection[str] = ()) -> Iterator[tuple[Request, Request]]:
    """먼저 접수한 호출이 든 짝부터 준다. 중간에 멈춰도 오래 기다린 쪽이 남는다."""
    budget = budget or Budget()
    excluded = {frozenset(pair) for pair in excluded_pairs}
    for pair in combinations(_in_turn((q for q in requests if ineligible_reason(q, now) is None), first), 2):
        if budget.spent():
            return
        a, b = sorted(pair, key=lambda q: (q.requested_at, q.call_id))
        if mismatch(a, b) is None and frozenset((a.call_id, b.call_id)) not in excluded:
            yield a, b


def common_points(a: Request, b: Request) -> dict[str, tuple[int, int]]:
    """둘 다 한도 안에 걸어갈 수 있는 승차 지점과 각자 걷는 시간."""
    walks = [{p.pickup_point_id: p.walk_seconds for p in q.pickups if p.walk_seconds <= q.walk_limit_seconds} for q in (a, b)]
    return {point: (walks[0][point], walks[1][point]) for point in sorted(walks[0].keys() & walks[1].keys())}


def needed_legs(requests: Iterable[Request], excluded_pairs: Iterable[tuple[str, str]], now: datetime, budget: Budget | None = None,
                first: Collection[str] = ()) -> list[tuple[str, str]]:
    """match가 찾아볼 구간. 급한 짝의 구간이 앞에 온다. 시간이 다 되면 거기까지만 준다."""
    legs: dict[tuple[str, str], None] = {}
    for a, b in compatible_pairs(requests, excluded_pairs, now, budget, first):
        drops = sorted({*a.dropoffs, *b.dropoffs})
        if points := common_points(a, b):
            legs.update(dict.fromkeys((start, to) for start in [*points, *drops] for to in drops if start != to))
    return list(legs)


def needed_orders(requests: Iterable[Request], excluded_pairs: Iterable[tuple[str, str]], now: datetime, budget: Budget | None = None,
                  first: Collection[str] = ()) -> Iterator[tuple[str, ...]]:
    """OrderCosts를 채울 길 (승차 지점, 하차 순서대로). 혼자 곧장 가는 길도 준다. 급한 짝의 것이 앞에 오고 같은 길은 한 번만 준다."""
    seen: set[tuple[str, ...]] = set()
    for a, b in compatible_pairs(requests, excluded_pairs, now, budget, first):
        drops = sorted({*a.dropoffs, *b.dropoffs})
        for point in common_points(a, b):
            for order in (*((drop,) for drop in drops), *permutations(drops)):
                if (stops := (point, *order)) not in seen:
                    seen.add(stops)
                    yield stops


@dataclass(frozen=True)
class Route:
    hops: tuple[tuple[str, str, int, int], ...]  # 출발, 도착, 초, m
    reached: dict[str, int]  # 하차 지점마다 걸린 시간. 들르는 순서대로 들어 있다
    solo: dict[str, int]  # 승차 지점에서 곧장 갈 때
    detours: dict[str, int]


def best_route(point: str, limits: dict[str, int], legs: Legs, is_complete: bool = True, order_costs: OrderCosts | None = None) -> Route | str:
    """모든 하차 순서 가운데 가장 많이 돌아가는 사람의 우회가 가장 짧은 것. 없으면 그 이유. limits는 하차 지점마다 우회 한도다.

    order_costs를 주면 legs 대신 쓴다. 같은 두 지점 사이라도 앞에서 온 방향에 따라 길이 달라 순서마다 따로 구한 값이다.
    비용을 다 구하지 못했으면(is_complete=False) 비용을 모르는 순서가 가능할 수도 있어 DETOUR_LIMIT로 단정하지 않는다.
    """
    def costs(order: tuple[str, ...]) -> tuple[tuple[int, int], ...] | None:
        if order_costs is not None:
            return order_costs.get((point, *order))
        found = tuple((0, 0) if start == to else legs.get((start, to)) for start, to in zip((point, *order), order))
        return None if None in found else found

    stops = sorted(limits)
    direct = {d: costs((d,)) for d in stops}
    if None in direct.values():
        return ROUTE_COST_MISSING
    solo = {d: cost[0][0] for d, cost in direct.items()}
    best, reason, has_unknown = None, ROUTE_COST_MISSING, False
    for order in permutations(stops):
        moved = costs(order)
        if moved is None:
            has_unknown = True
            continue
        reached = dict(zip(order, accumulate(seconds for seconds, _ in moved)))
        detours = {d: max(0, reached[d] - solo[d]) for d in stops}
        if any(detours[d] > limits[d] for d in stops):
            reason = "DETOUR_LIMIT"
            continue
        key = (max(detours.values()), reached[order[-1]], order)
        if best is None or key < best[0]:
            hops = tuple((here, stop, *cost) for here, stop, cost in zip((point, *order), order, moved))
            best = key, Route(hops, reached, solo, detours)
    if best:
        return best[1]
    return ROUTE_COST_MISSING if has_unknown and not is_complete else reason


def _stop_limits(drops: Iterable[tuple[str, int]]) -> dict[str, int]:
    """같은 곳에 내리는 사람들은 가장 짧은 한도를 따른다."""
    limits: dict[str, int] = {}
    for stop, limit in drops:
        limits[stop] = min(limit, limits.get(stop, limit))
    return limits


def _rank(max_detour: int, total_wait: int, calls: Iterable[Any]) -> tuple:
    calls = list(calls)
    return max_detour, total_wait, sorted(c.requested_at for c in calls), sorted(c.call_id for c in calls)


class Shortlist:
    """지점과 인원마다 순위가 앞선 후보만 남긴다."""

    def __init__(self, limit: int) -> None:
        self.limit, self.dropped, self.buckets = limit, 0, {}

    def add(self, name: tuple, rank: tuple, found: Any) -> None:
        bucket = self.buckets.setdefault(name, [])
        insort(bucket, (rank, found), key=lambda item: item[0])
        self.dropped += len(bucket[self.limit:])
        del bucket[self.limit:]

    def finish(self) -> tuple:
        if self.dropped:
            logger.info("상한을 넘어 뺀 후보 %d개", self.dropped)
        return tuple(found for name in sorted(self.buckets) for _, found in self.buckets[name])


def _candidate(point: str, walks: tuple[int, int], parties: tuple[Request, Request], legs: Legs, now: datetime, is_complete: bool,
               order_costs: OrderCosts | None, lead_seconds: int) -> Candidate | str:
    start, end = _ceil(now + timedelta(seconds=lead_seconds + max(walks))), _floor(min(q.wait_limit_at for q in parties))
    if start >= end:
        return "WINDOW_CLOSED"
    route = best_route(point, _stop_limits((d, q.detour_limit_seconds) for q in parties for d in q.dropoffs), legs, is_complete, order_costs)
    if isinstance(route, str):
        return route
    waits = [max(0, int((start - q.requested_at).total_seconds())) for q in parties]
    detours = [max(route.detours[d] for d in q.dropoffs) for q in parties]
    # 시각을 넣으면 다시 계산할 때마다 ID가 바뀐다. 조건이 바뀌면 version이 올라 새 ID가 된다
    identity = [point, list(route.reached), sorted((q.call_id, q.version) for q in parties)]
    return Candidate(
        candidate_id="cand_" + _digest(*identity), route_plan_id="route_" + _digest(*identity, route.hops),
        matching_group=parties[0].matching_group, pickup_point_id=point, headcount=sum(q.headcount for q in parties),
        window=Window(start_at=start, end_at=end), pickup_at=start, duration_seconds=sum(hop[2] for hop in route.hops),
        distance_meters=sum(hop[3] for hop in route.hops), max_detour_seconds=max(detours), total_wait_seconds=sum(waits),
        stops=tuple(Stop(sequence=i, point_id=stop, arrival_seconds=seconds,
                         call_ids=tuple(q.call_id for q in parties if stop in q.dropoffs)) for i, (stop, seconds) in enumerate(route.reached.items(), 1)),
        parties=tuple(PartyPlan(call_id=q.call_id, party_id=q.party_id, version=q.version, headcount=q.headcount, eligible=True,
                                pool_consent=q.pool_consent, matching_group=q.matching_group, requested_at=_floor(q.requested_at),
                                walk_seconds=walk, wait_seconds=wait, detour_seconds=detour)
                      for q, walk, wait, detour in zip(parties, walks, waits, detours)))


def match(data: MatchInput, limit: int = LIMIT, budget: Budget | None = None, first: Collection[str] = (), is_complete: bool = True,
          order_costs: OrderCosts | None = None, lead_seconds: int = 0) -> MatchResult:
    """시간이 다 되면 그때까지 찾은 후보를 PARTIAL로 돌려준다. 필요한 비용을 다 구하지 못했으면 is_complete를 False로 준다.

    order_costs를 주면 data.travel은 보지 않는다. lead_seconds는 승차 시각에 더 두는 여유다.
    """
    budget = budget or Budget()
    legs = {(t.from_, t.to): (t.seconds, t.meters) for t in data.travel}
    best, judged = Shortlist(limit), set()
    for pair in compatible_pairs(data.requests, data.excluded_pairs, data.now, budget, first):
        is_possible = has_unknown = False
        for point, walks in common_points(*pair).items():
            if budget.spent():
                has_unknown = True
                break
            found = _candidate(point, walks, pair, legs, data.now, is_complete, order_costs, lead_seconds)
            if isinstance(found, Candidate):
                is_possible = True
                best.add((point, found.headcount), _rank(found.max_detour_seconds, found.total_wait_seconds, pair), found)
            elif found == ROUTE_COST_MISSING and not is_complete:
                has_unknown = True  # 길이 없는 것이 아니라 아직 찾지 못한 것이다
        # 한 지점이라도 가능했거나 모든 지점을 판정했을 때만 이 짝을 다 본 것이다
        if is_possible or not has_unknown:
            judged |= {q.call_id for q in pair}
    is_partial = budget.stopped or not is_complete
    refused = {q.call_id: ineligible_reason(q, data.now) for q in data.requests}
    return MatchResult(
        status="PARTIAL" if is_partial else "OK", computed_at=_floor(data.now), candidates=best.finish(),
        ineligible=tuple(Ineligible(call_id=call_id, reason=reason) for call_id, reason in refused.items() if reason),
        unevaluated_call_ids=tuple(sorted(c for c, reason in refused.items() if not reason and c not in judged)) if is_partial else ())


def recheck(data: MatchInput, result: MatchResult, now: datetime, limit: int = LIMIT, budget: Budget | None = None, first: Collection[str] = (),
            is_complete: bool = True, order_costs: OrderCosts | None = None) -> MatchResult:
    """match가 계산하는 사이 흐른 시간을 반영한다. now는 출력하는 시각이고 나머지는 match에 준 것과 같다.

    지금 걷기 시작해 닿을 수 있게 승차 시각을 다시 잡고, 그러면 구간이 닫히는 후보를 뺀다. 모든 후보의 대기가 똑같이 늘어 순위는 그대로다.
    뺀 후보가 있으면 상한에 밀렸던 짝이 들어올 수 있어 같은 비용으로 다시 계산한다. 그럴 시간이 없으면 남은 후보만 PARTIAL로 준다.
    """
    calls = {q.call_id: q for q in data.requests}
    kept, lost = [], set()
    for found in result.candidates:
        start = _ceil(now + timedelta(seconds=LEAD_SECONDS + max(p.walk_seconds for p in found.parties)))
        if start >= found.window.end_at:
            lost |= {p.call_id for p in found.parties}
            continue
        waits = [max(0, int((start - calls[p.call_id].requested_at).total_seconds())) for p in found.parties]
        kept.append(found.model_copy(update={
            "window": Window(start_at=start, end_at=found.window.end_at), "pickup_at": start, "total_wait_seconds": sum(waits),
            "parties": tuple(p.model_copy(update={"wait_seconds": wait}) for p, wait in zip(found.parties, waits))}))
    refused = {i.call_id: i.reason for i in result.ineligible}
    refused = {c: refused.get(c, "WAIT_EXPIRED") for c, q in calls.items() if c in refused or q.wait_limit_at <= now}
    status, unevaluated = result.status, set(result.unevaluated_call_ids)
    if lost:
        # 처음에 빠진 호출은 그사이 준비 시각이 됐어도 길 비용을 묻지 않았으므로 넣지 않는다
        alive = tuple(q for q in data.requests if q.call_id not in refused)
        again = match(data.model_copy(update={"now": now, "requests": alive}), limit, budget, first, is_complete, order_costs, LEAD_SECONDS)
        best, possible = Shortlist(limit), set()
        for found in {found.candidate_id: found for found in (*kept, *again.candidates)}.values():
            pair = [calls[p.call_id] for p in found.parties]
            possible |= {q.call_id for q in pair}
            best.add((found.pickup_point_id, found.headcount), _rank(found.max_detour_seconds, found.total_wait_seconds, pair), found)
        kept, status, unevaluated = best.finish(), again.status, set(again.unevaluated_call_ids)
        if status == "PARTIAL":  # 가능한 지점이 있어 다 본 것으로 쳤던 짝이다. 보지 못한 지점이 남아 있을 수 있다
            unevaluated |= lost
        unevaluated -= possible
    return result.model_copy(update={
        "status": status, "computed_at": _floor(now), "candidates": tuple(kept),
        "ineligible": tuple(Ineligible(call_id=call_id, reason=reason) for call_id, reason in refused.items()),
        "unevaluated_call_ids": tuple(sorted(unevaluated - refused.keys()))})


def is_on_time(result: MatchResult, now: datetime) -> bool:
    """모든 후보의 승차 시각이 아직 오지 않았고, 지금 걷기 시작해도 닿는지."""
    return all(found.pickup_at > now and now + timedelta(seconds=max(p.walk_seconds for p in found.parties)) <= found.pickup_at
               for found in result.candidates)


def _call_reason(call: JobCall, party: PartySnapshot, as_of: datetime, now: datetime) -> str | None:
    """준비 시각은 B가 자료를 읽은 as_of와, 대기 한도는 지금 시각과 비교한다."""
    if call.party_route_version != party.route_version:
        return "ROUTE_VERSION_MISMATCH"
    if party.mode != "EXTERNAL_POOL":
        return "NOT_POOL"
    if party.taxi_type != "MEDIUM":
        return "NOT_MEDIUM"
    if party.gender_rule != "SAME":
        return "GENDER_RULE"
    if party.headcount > MAX_PARTY or len(party.participants) != party.headcount:
        return "HEADCOUNT"
    if len(set(party.member_ids)) != party.headcount:
        return "DUPLICATE_PARTICIPANT"
    if party.rep_id not in party.member_ids:
        return "REP_MISSING"
    if not all(p.eligible for p in party.participants):
        return "NOT_ELIGIBLE"
    if not all(p.pool_consent for p in party.participants):
        return "NO_POOL_CONSENT"
    if not party.matching_group:
        return "MIXED_PARTY"
    if party.max_size <= party.headcount:
        return "MAX_SIZE"
    if party.ready_at > as_of:
        return "NOT_READY"
    if call.wait_limit_at <= now:
        return "WAIT_EXPIRED"
    return None


def _job_candidate(job: Job, calls: tuple[JobCall, JobCall], parties: tuple[PartySnapshot, PartySnapshot],
                   spots: tuple[PickupCandidate, PickupCandidate], legs: Legs, now: datetime) -> JobCandidate | str:
    """만들 수 없으면 그 이유."""
    if any(spot.walk_seconds > party.walk_limit_seconds for spot, party in zip(spots, parties)):
        return "WALK_LIMIT"
    # 탑승 구간에는 걷는 시간이 이미 들어 있다. 여기서 더하면 두 번 세게 된다
    start, end = max(s.boarding_window.from_ for s in spots), min(s.boarding_window.until for s in spots)
    if start >= end or start <= now:  # start가 승차 시각이다. B는 이미 된 승차 시각을 받지 않는다
        return "WINDOW_CLOSED"
    waits = [int((start - call.requested_at).total_seconds()) for call in calls]
    if any(start >= call.wait_limit_at or wait > party.wait_limit_seconds for call, party, wait in zip(calls, parties, waits)):
        return "WAIT_LIMIT"
    zone, point = spots[0].zone_id, spots[0].pickup_point_id
    route = best_route(point, _stop_limits((p.dropoff_id, party.detour_limit_seconds) for party in parties for p in party.participants), legs)
    if isinstance(route, str):
        return route

    riders = [(p.participant_id, p.dropoff_id) for party in parties for p in sorted(party.participants, key=lambda p: (p.invite_seq, p.participant_id))]
    order = list(route.reached)
    plan = RoutePlan(
        pickup_at=start,
        stops=tuple(PlanStop(sequence=i, stop_id=stop, alight=tuple(who for who, drop in riders if drop == stop),
                             eta=start + timedelta(seconds=seconds)) for i, (stop, seconds) in enumerate(route.reached.items(), 1)),
        legs=tuple(PlanLeg(from_=here, to=to, distance_m=meters, duration_seconds=seconds, on_board=tuple(who for who, drop in riders if drop in order[i:]))
                   for i, (here, to, seconds, meters) in enumerate(route.hops)),
        passenger_times=tuple(PassengerTime(participant_id=who, solo_seconds=route.solo[drop], pooled_seconds=route.reached[drop],
                                            detour_seconds=route.detours[drop]) for who, drop in riders))
    refs = tuple(CallRef(call_id=c.call_id, version=c.version, party_route_version=c.party_route_version) for c in calls)
    window = Span(from_=start, until=end)
    route_plan_id = "route_" + _digest(job.route_cost_version, zone, point, [r.model_dump() for r in refs], plan.model_dump(mode="json", by_alias=True))
    return JobCandidate(
        candidate_id="cand_" + _digest(job.job_id, route_plan_id, window.model_dump(mode="json", by_alias=True)), route_plan_id=route_plan_id,
        route_plan_version=1, calls=refs, zone_id=zone, pickup_point_id=point, boarding_window=window, seat_count=len(riders), route_plan=plan)


def _add_job_candidate(best: Shortlist, found: JobCandidate, calls: dict[str, JobCall]) -> None:
    pair, plan = [calls[ref.call_id] for ref in found.calls], found.route_plan
    wait = sum(int((plan.pickup_at - call.requested_at).total_seconds()) for call in pair)
    rank = _rank(max(p.detour_seconds for p in plan.passenger_times), wait, pair)
    # B는 구역을 나누지 않고 지점과 인원으로만 상한을 센다. 구역은 같은 짝의 순위가 같을 때 순서를 정하는 데만 쓴다
    best.add((found.pickup_point_id, found.seat_count), (*rank, found.zone_id), found)


def _common_spots(a: JobCall, b: JobCall, budget: Budget) -> Iterator[tuple[PickupCandidate, PickupCandidate]]:
    """구역과 지점이 모두 같은 승차 후보. 시간이 다 되면 도중에 끝나고 budget.stopped가 참이 된다."""
    others: dict[tuple[str, str], list[PickupCandidate]] = {}
    for i, spot in enumerate(b.pickup_candidates, 1):
        if i % SPOTS_PER_CHECK == 0 and budget.spent():
            return
        others.setdefault((spot.zone_id, spot.pickup_point_id), []).append(spot)
    for i, spot in enumerate(a.pickup_candidates, 1):
        if i % SPOTS_PER_CHECK == 0 and budget.spent():
            return
        for other in others.get((spot.zone_id, spot.pickup_point_id), ()):
            yield spot, other


def _judge_spots(job: Job, calls: tuple[JobCall, JobCall], parties: tuple[PartySnapshot, PartySnapshot], legs: Legs, now: datetime, budget: Budget,
                 keep: Callable[[JobCandidate], None]) -> str | None:
    """공통 지점마다 만든 후보를 keep에 준다. 한 지점도 되지 않으면 그 이유를 돌려준다."""
    reasons, is_possible = ["NO_COMMON_POINT"], False
    for spots in _common_spots(*calls, budget):
        if budget.spent():
            break
        found = _job_candidate(job, calls, parties, spots, legs, now)
        if isinstance(found, str):
            reasons.append(found)
            continue
        is_possible = True
        keep(found)
    if is_possible:
        return None
    return DEADLINE_EXCEEDED if budget.stopped else max(reasons, key=POINT_REASONS.index)


def match_contract(job: Job, now: datetime, budget: Budget | None = None, first: Collection[str] = ()) -> JobResult:
    """호출 쌍마다 후보를 찾는다. 후보가 없는 쌍은 rejected, 끝까지 보지 못한 쌍은 unevaluated에 한 번만 적는다.

    한 지점이라도 가능했던 쌍은 상한에 밀려 후보에서 빠졌어도 두 곳에 적지 않는다.
    """
    budget = budget or Budget()
    legs = {(cost.from_, cost.to): (cost.duration_seconds, cost.distance_m) for cost in job.route_costs}
    parties = {party.party_id: party for party in job.party_snapshots}
    # 일행 정보가 없는 호출이 rejected나 unevaluated에라도 나오면 B가 결과를 통째로 버린다. 그래서 짝을 만들기 전에 뺀다
    calls = [call for call in job.calls if call.party_id in parties]
    refused = {call.call_id: _call_reason(call, parties[call.party_id], job.as_of, now) for call in calls}
    excluded = {frozenset(pair) for pair in job.excluded_combinations}
    best, by_id = Shortlist(job.max_candidates_per_bucket), {call.call_id: call for call in calls}

    def keep(found: JobCandidate) -> None:
        _add_job_candidate(best, found, by_id)

    def judge(a: JobCall, b: JobCall) -> str | None:
        if budget.spent():
            return DEADLINE_EXCEEDED
        if reason := refused[a.call_id] or refused[b.call_id]:
            return reason
        if frozenset((a.call_id, b.call_id)) in excluded:
            return "EXCLUDED"
        pair = parties[a.party_id], parties[b.party_id]
        if reason := mismatch(*pair):
            return reason
        return _judge_spots(job, (a, b), pair, legs, now, budget, keep)

    failed = []
    for pair in combinations(_in_turn(calls, first), 2):
        a, b = sorted(pair, key=lambda call: call.call_id)
        if reason := judge(a, b):
            failed.append(PairReason(call_ids=(a.call_id, b.call_id), reason=reason))
    return _job_result(job, now, best.finish(), failed)


def _job_result(job: Job, now: datetime, candidates: tuple[JobCandidate, ...], failed: Iterable[PairReason]) -> JobResult:
    failed = sorted(failed, key=lambda pair: pair.call_ids)
    return JobResult(
        job_id=job.job_id, route_cost_version=job.route_cost_version, computed_at=_floor(now), candidates=candidates,
        rejected=tuple(pair for pair in failed if pair.reason != DEADLINE_EXCEEDED),
        unevaluated=tuple(pair for pair in failed if pair.reason == DEADLINE_EXCEEDED))


def recheck_contract(job: Job, result: JobResult, now: datetime, budget: Budget | None = None, first: Collection[str] = ()) -> JobResult:
    """match_contract가 계산하는 사이 흐른 시간을 반영한다. now는 출력하는 시각이고 budget과 first는 match_contract에 준 것과 같다.

    승차 시각이 된 후보가 있으면 상한에 밀렸던 쌍이 들어올 수 있어 지금 시각으로 다시 계산한다.
    도중에 시간이 다 되면 남은 후보와 이미 난 거절은 그대로 두고, 다시 보지 못한 쌍은 unevaluated에 적는다.
    """
    budget = budget or Budget()
    kept = tuple(found for found in result.candidates if found.route_plan.pickup_at > now)
    if len(kept) == len(result.candidates):
        return _job_result(job, now, kept, [*result.rejected, *result.unevaluated])
    again = match_contract(job, now, budget, first)
    if not budget.stopped:
        return again
    calls = {call.call_id: call for call in job.calls}
    best, possible = Shortlist(job.max_candidates_per_bucket), set()
    for found in {found.candidate_id: found for found in (*kept, *again.candidates)}.values():
        possible.add(tuple(ref.call_id for ref in found.calls))
        _add_job_candidate(best, found, calls)
    # 시간이 흘러 거절이 풀리는 일은 없다. 다시 판정한 이유가 있으면 그것을 쓴다
    failed = {pair.call_ids: pair for pair in (*again.unevaluated, *result.rejected, *again.rejected)}
    return _job_result(job, now, best.finish(), [pair for ids, pair in failed.items() if ids not in possible])


def is_on_time_contract(result: JobResult, now: datetime) -> bool:
    """모든 후보의 승차 시각이 아직 오지 않았는지. 걷는 시간은 탑승 구간에 이미 들어 있다."""
    return all(found.route_plan.pickup_at > now for found in result.candidates)
