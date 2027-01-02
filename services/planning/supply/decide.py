"""지점별 목표와 공급, 지금까지의 추천을 보고 무엇을 닫고 누구에게 새로 추천할지 정한다. DB·시계를 쓰지 않는다.

확보(secured)는 수락했거나 현장에 있는 차로 채운 대수이고, 제안 중(pending)은 답을 기다리는 차다. 제안을 확보로 세지 않는다.
"""
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from typing import NamedTuple

from dispatch import rules
from planning.contract import CALL_SOURCES, DEFAULTS, SLOT_SECONDS, PlanningError, check_document, is_count, parse, shift, slot_starts
from planning.spatial.zones import pair_up
from planning.supply.assignment import Assignment

FRESH_SECONDS = 90  # 인계 규격의 기준. 실제 기사는 dispatch.rules의 더 짧은 기준을 먼저 통과한다
OFFER_SECONDS = 30
COOLDOWN_SECONDS = 300
REPLY_MARGIN_SECONDS = 30  # 새로 추천하는 차는 답하는 시간만큼 늦게 출발한다

Key = tuple[str, str]  # (구간 시작, 지점)


class Need(NamedTuple):
    """차 한 대의 조건. 예측 일행은 중형으로 본다."""
    is_pool: bool
    seats: int
    taxi_type: str = rules.TAXI_TYPE


class _Seat(NamedTuple):
    key: Key
    need: Need
    calls: tuple[str, ...]

    @property
    def node(self) -> tuple[Key, tuple[Need, bool]]:
        # 조건이 같아도 실제 호출 수만큼만 우선한다.
        return self.key, (self.need, not self.calls)


@dataclass
class Decision:
    calls: dict[str, tuple[str, ...]] = field(default_factory=dict)  # 새 추천은 ID를 받기 전까지 offers에 둔다
    closed: list[dict] = field(default_factory=list)  # {id, reason}
    kept: list[dict] = field(default_factory=list)  # {id, slot, need, until, eta_sec, distance_m}. 경로를 모르면 뒤의 둘이 None이다
    moved: list[dict] = field(default_factory=list)  # {id, slot, need}. 수락한 채 다음 구간으로 넘어간 추천
    offers: list[dict] = field(default_factory=list)
    rows: list[dict] = field(default_factory=list)
    unverified: list = field(default_factory=list)  # 수락했지만 지금 도착할 수 있는지 확인되지 않은 추천
    near: set[str] | None = None  # 고른 지점에 제시간에 닿는 빈 차. 추천을 이미 받았거나 쉬는 차도 있다. 고른 지점이 없으면 잴 곳이 없어 None이다


def read_goals(doc: dict, context: dict) -> dict[Key, dict]:
    starts = slot_starts(context)
    if [r["start"] for r in doc["rows"]] != starts:
        raise PlanningError("WINDOW")
    goals: dict[Key, dict] = {}
    for row in doc["rows"]:
        for site in row["selected"]:
            key = row["start"], site.get("candidate_id")
            if (not key[1] or key in goals or {key[1], site["zone"], site.get("dispatch_zone_id")} & set(doc["closed"])
                    or not is_count(site["target_cars"]) or not is_count(site["capacity"]) or site["target_cars"] > site["capacity"]):
                raise PlanningError("TARGET")
            goals[key] = site
    return goals


def read_drivers(fleet: Mapping, context: Mapping) -> dict[str, dict]:
    """{차량: 기사}. 공급을 모르는 것과 0대인 것을 구분한다. 같은 차나 기사가 두 근무에 있으면 믿지 않는다."""
    if (fleet.get("map_version"), fleet.get("snapshot_id")) != (context["map_version"], context["fleet_id"]) or not isinstance(fleet.get("drivers"), list):
        raise PlanningError("SUPPLY_UNKNOWN")
    for key in ("driver_id", "vehicle_id", "shift_id"):
        ids = [d.get(key) for d in fleet["drivers"]]
        if not all(ids) or len(set(ids)) != len(ids):
            raise PlanningError(f"DUPLICATE_OR_MISSING_{key.upper()}")
    return {d["vehicle_id"]: d for d in fleet["drivers"]}


def read_needs(key: Key, site: Mapping) -> list[_Seat]:
    """차 한 대마다 조건과 함께 탈 호출. 예측 일행은 이을 호출이 없다."""
    pools: dict[str, list] = defaultdict(list)
    alone = []
    for p in site["parties"]:
        if p.get("pool_id"):
            pools[p["pool_id"]].append(p)
        else:
            alone.append(p)
    pairs = pair_up([p for p in alone if is_virtual(p)], site.get("max_pool_seats", DEFAULTS["max_pool_seats"]))
    pairs = pairs[:max(0, site.get("pair_savings", 0) - len(pools))]
    paired = {p["id"] for pair in pairs for p in pair}
    seats = [_Seat(key, Need(True, sum(p["size"] for p in pair)), tuple(sorted(p["id"] for p in pair))) for pair in pools.values()]
    seats += [_Seat(key, Need(True, sum(p["size"] for p in pair)), ()) for pair in pairs]
    seats += [_Seat(key, Need(False, p["size"], p.get("taxi_type", rules.TAXI_TYPE)), (p["id"],) if p["source"] in CALL_SOURCES else ())
              for p in alone if p["id"] not in paired]
    seats.sort(key=lambda s: not s.calls)
    seats.extend([_Seat(key, Need(False, 1), ())] * (site["target_cars"] - len(seats)))
    return seats[:site["target_cars"]]


def is_virtual(party: Mapping) -> bool:
    return bool(party.get("pool")) and party["source"] == "ESTIMATE"


def can_take(driver: Mapping, need: Need) -> bool:
    return (driver["seats"] >= need.seats and (not need.is_pool or driver.get("can_pool", True))
            and driver.get("taxi_type", rules.TAXI_TYPE) == need.taxi_type)


def _is_same(driver: Mapping | None, offer: Mapping) -> bool:
    return driver is not None and all(driver[k] == offer[k] for k in ("driver_id", "vehicle_id", "shift_id"))


class _Supply:
    def __init__(self, goals: Mapping[Key, dict], starts: Sequence[str], at: str, fresh_seconds: int):
        self.goals, self.starts, self.at, self.fresh_seconds = goals, starts, at, fresh_seconds

    def _is_fresh(self, driver: Mapping) -> bool:
        seen, received, at = parse(driver["observed_at"]), parse(driver["received_at"]), parse(self.at)
        return seen <= received <= at and (at - seen).total_seconds() < self.fresh_seconds

    def leave_by(self, driver: Mapping, key: Key) -> str:
        """이때까지 떠나야 구간이 시작하기 전에 닿는다."""
        return shift(key[0], -driver["routes"][key[1]]["eta_sec"] - self.goals[key].get("cutoff_lead_seconds", 0))

    def _has_route(self, driver: Mapping, key: Key) -> bool:
        goal, route = self.goals.get(key), driver["routes"].get(key[1])
        return bool(goal and route and self._is_fresh(driver) and route["approach"] == goal["approach"]
                    and is_count(route["eta_sec"]) and is_count(route["distance_m"]))

    def reaches(self, driver: Mapping, key: Key, margin: int = 0) -> bool:
        """구간이 시작하기 전에 맞는 방향으로 닿는지. 경로를 모르면 닿지 못하는 것으로 본다."""
        return self._has_route(driver, key) and parse(shift(self.at, margin)) <= parse(self.leave_by(driver, key))

    def can_offer(self, driver: Mapping, key: Key) -> bool:
        # 방금 거둔 추천 덕분에 도착 시간을 알아도 새 추천에는 거리 제한을 둔다
        return self.reaches(driver, key, REPLY_MARGIN_SECONDS) and not driver["routes"][key[1]].get("is_far")

    def is_unknown(self, driver: Mapping, key: Key) -> bool:
        """위치는 보이는데 도착 시간만 모르는지. 내비가 답하지 못했거나, 계산하는 동안 멀리 움직였거나 다시 보였다."""
        return bool(driver.get("has_moved")) or key[1] in driver.get("unknown", ())

    def may_reach(self, driver: Mapping, key: Key) -> bool:
        """수락한 차가 아직 올 수 있는지. 위치는 보이는데 도착 시간만 모르면 오는 것으로 본다. 그때마다 다른 차를 부르면 한 팀에 두 대가 간다."""
        return self.reaches(driver, key) or key in self.goals and self.is_unknown(driver, key) and self._is_fresh(driver)

    def may_come(self, driver: Mapping, key: Key) -> bool:
        """늦더라도 구간이 끝나기 전에는 올 수 있는지. 확보로 세지는 않아도 그 자리에 다른 차를 더 부르지 않는다."""
        return self.may_reach(driver, key) or self._has_route(driver, key) and (
            parse(shift(self.at, driver["routes"][key[1]]["eta_sec"])) < parse(shift(key[0], SLOT_SECONDS)))

    def slots_at(self, driver: Mapping, candidate_id: str | None) -> list[Key]:
        """driver가 그 지점에서 태울 수 있는 구간. 이른 것부터 준다."""
        return [key for key in sorted(self.goals) if key[1] == candidate_id and self.reaches(driver, key)]


@dataclass
class _Claims:
    """이미 잡혀 있는 차가 태울 수 있는 구간. 추천 없이 와 있는 차는 offers에 없다."""
    own: dict[str, _Seat] = field(default_factory=dict)
    absent: set[str] = field(default_factory=set)
    secured: dict[str, list[Key]] = field(default_factory=dict)
    expected: dict[str, list[Key]] = field(default_factory=dict)  # 수락했고 아직 올 수 있는 차. 확보로 세지 못할 때만 쓴다
    pending: dict[str, list[Key]] = field(default_factory=dict)
    offers: dict[str, dict] = field(default_factory=dict)
    ended: set[str] = field(default_factory=set)  # 구간이 끝나, 다음 구간에 자리가 없으면 닫을 추천의 차
    early: set[str] = field(default_factory=set)  # 이 계획보다 앞선 구간으로 가고 있어, 자리가 없으면 그대로 둘 추천의 차
    waiting: set[str] = field(default_factory=set)  # expected로 자리를 비워 둔 차

    def link_count(self, v: str) -> int:
        """이번 자리에 이미 이어져 있던 호출 수. 임시로 맡긴 호출은 세지 않는다."""
        if v not in self.own:
            return 0
        return len(set(self.own[v].calls).intersection(self.offers[v].get("calls", ())))

    def can_link(self, v: str, key: Key) -> bool:
        return v not in self.waiting or v in self.own or self.offers[v]["slot"] == key[0]

    def follows(self, v: str, key: Key) -> bool:
        """이음이 끊기면 다음 계획에서 이 지점·구간의 차로 셀 수 없는 수락 차량."""
        offer = self.offers.get(v)
        return bool(offer and offer["status"] == "ACCEPTED" and self.can_link(v, key) and (
            offer["candidate_id"] != key[1] or offer["slot"] != key[0] and v not in self.ended))


def decide(doc: dict, fleet: Mapping, book: list[dict], at: str, *, busy: Collection[str] = (), blocked: Collection[str] = (),
           fresh_seconds: int = FRESH_SECONDS) -> Decision:
    """book은 이 장소의 열린 추천(OFFERED·ACCEPTED)이다. busy는 실제 배차에 들어간 기사·차량·근무, blocked는 새로 추천하지 않을 ID다.

    fleet의 lost는 위치가 끊긴 근무, uncounted는 위치는 보이지만 배차 요청에 답하는 중인 {근무: 차의 조건},
    기사의 unknown은 내비가 답하지 못한 지점이다. 모르는 것은 못 가는 것과 다르다.
    """
    context, uncounted = check_document(doc, "zones"), fleet.get("uncounted", {})
    if not parse(context["issued_at"]) <= parse(at) < parse(context["valid_until"]):
        raise PlanningError("STALE_PLAN")
    goals, drivers = read_goals(doc, context), read_drivers(fleet, context)
    supply, made, claims = _Supply(goals, slot_starts(context), at, fresh_seconds), Decision(), _Claims()
    seats = [s for key, goal in goals.items() for s in read_needs(key, goal)]
    _follow(seats, book, drivers, uncounted, supply, claims, set(busy), set(fleet.get("lost", ())), made)
    held = _ids(busy, book, made)
    for d in drivers.values():  # 추천 없이 이미 와 있거나 오는 차
        if d["state"] in ("WAITING", "INBOUND") and not held & _ids_of(d) and (keys := supply.slots_at(d, d.get("candidate_id"))):
            claims.secured[d["vehicle_id"]] = keys
    plan = Assignment(Counter(s.node for s in seats))
    _settle(plan, claims, drivers, uncounted, made)
    _rearrange(plan, claims)
    settled = set(plan.held)
    # 방금 닫은 추천의 차를 새로 부르더라도 이전 추천의 수락이나 이음을 물려주지 않는다.
    for v in claims.offers.keys() - settled:
        del claims.offers[v]
        claims.own.pop(v, None)
    held = _ids(busy, book, made) | set(blocked)  # 방금 닫은 추천의 차는 다시 고를 수 있다
    idle = [d for d in drivers.values() if d["state"] == "IDLE" and not held & _ids_of(d)]
    if goals:
        made.near = {d["vehicle_id"] for d in drivers.values() if d["state"] == "IDLE" and any(supply.can_offer(d, key) for key in goals)}
    # 도착 시간 합이 같으면 실제 호출을 먼저 채우고 기존 이음을 지킨다. 두 비용을 다 합쳐도 1초보다 작다.
    forecast_cost = 1
    for v, seat in claims.own.items():
        if plan.held.get(v) == seat.node and (links := claims.link_count(v)):
            plan.costs[seat.node][v] = -links
            forecast_cost += links
    scale = (len(seats) + 1) * forecast_cost
    costs = {}
    for node in plan.room:
        key, (need, forecast) = node
        costs[node] = {d["vehicle_id"]: d["routes"][key[1]]["eta_sec"] * scale for d in idle
                       if can_take(d, need) and supply.can_offer(d, key)}
        if forecast:
            # 실제 호출에서 예측으로 옮길 때만 새 차와 같은 비용을 매긴다. 예측끼리 바꾸면 비용은 그대로다.
            for v in costs[node].keys() | plan.costs[node].keys():
                if (v not in plan.held or not plan.held[v][1][1]) and claims.can_link(v, key):
                    costs[node][v] = costs[node].get(v, 0) + forecast_cost
    plan.fill(costs, lambda key, count: (key[0], Fraction(count, goals[key]["target_cars"]), count - goals[key]["target_cars"]))
    _rearrange(plan, claims, final=True)
    calls = _share(seats, plan, claims, settled)
    # 추천 없이 현장에 온 차도 호출을 맡는다. 대체할 차가 없으면 원래 이음을 남긴다.
    assigned = {c for group in calls.values() for c in group}
    for offer in book:
        previous = offer.get("calls", ())
        if offer.get("has_departed") or assigned.intersection(previous):
            made.calls[offer["id"]] = tuple(c for c in previous if c not in assigned)
    for vehicle_id, (key, (need, _)) in sorted(plan.held.items(), key=lambda x: (x[1][0], x[0])):
        if vehicle_id not in settled:
            made.offers.append({**_offer(drivers[vehicle_id], key, need, goals[key], supply, context), "calls": calls.get(vehicle_id, ())})
        elif offer := claims.offers.get(vehicle_id):
            if vehicle_id in calls:
                made.calls[offer["id"]] = calls[vehicle_id]
            if vehicle_id not in claims.waiting or vehicle_id in claims.ended:
                _keep(offer, drivers.get(vehicle_id), key, need, supply, context, made, vehicle_id in claims.ended)
    for key in sorted(goals):
        cars = [v for v, (k, _) in plan.held.items() if k == key]
        waiting = len(claims.waiting.intersection(cars))
        secured, target = sum(v in claims.secured and v in settled for v in cars if v not in claims.waiting), goals[key]["target_cars"]
        made.rows.append({"start": key[0], "zone": goals[key]["zone"], "candidate_id": key[1], "target": target, "secured": secured,
                          "pending": len(cars) - secured - waiting, "unsecured": target - secured, "no_candidate": target - len(cars)})
    return made


def _ability(offer: Mapping, drivers: Mapping, uncounted: Mapping) -> Mapping:
    return drivers.get(offer["vehicle_id"]) or uncounted.get(offer["shift_id"]) or {
        "seats": offer["seat_count"], "can_pool": offer["is_pool"], "taxi_type": offer["taxi_type"]}


def _withdraw(offer: Mapping, seat: _Seat) -> bool:
    return offer["status"] == "OFFERED" and offer["candidate_id"] != seat.key[1]


def _follow(seats: list[_Seat], book: list[dict], drivers: Mapping, uncounted: Mapping, supply: _Supply, claims: _Claims,
            busy: set[str], lost: set[str], made: Decision) -> None:
    """동승이 깨지면 원래 자리의 호출부터, 합쳐지면 제시간에 닿는 수락 차, 늦는 수락 차, 답을 기다리는 차 순으로 검토한다."""
    def fits(offer: dict, seat: _Seat) -> bool:
        driver = drivers.get(offer["vehicle_id"])
        return can_take(_ability(offer, drivers, uncounted), seat.need) and (
            offer["status"] == "OFFERED" or offer["shift_id"] in uncounted or driver is not None and supply.may_come(driver, seat.key))

    def review(offer: dict, seat: _Seat | None = None) -> None:
        v = offer["vehicle_id"]
        _review(offer, drivers, supply, busy, lost, uncounted, made, claims, seat)
        # 거둘 추천이 동승 상대의 차를 막지 않도록 검토를 통과한 차만 자리를 잡는다.
        if seat and (claims.secured.get(v) or claims.pending.get(v) or claims.expected.get(v)):
            claims.own[v] = seat
            taken.add(seat)

    by_call = {c: s for s in seats for c in s.calls}
    taken = set()
    linked = []
    for o in book:
        if not o.get("calls"):
            continue
        v, key = o["vehicle_id"], (o["slot"], o["candidate_id"])
        found = [c for c in o["calls"] if c in by_call]
        if not found:
            claims.absent.add(v)
            continue
        options = [by_call[c] for c in sorted(found, key=lambda c: (by_call[c].key != key, c)) if fits(o, by_call[c])]
        if not options:
            continue
        if _withdraw(o, options[0]):  # 동승 상대가 자리를 잡기 전에 지점이 바뀐 제안을 거둔다.
            review(o, options[0])
            continue
        if o["status"] == "OFFERED":
            rank = 2
        else:
            rank = 0 if v in drivers and supply.may_reach(drivers[v], options[0].key) else 1
        linked.append((rank, o, options))
    # 같은 순위면 원장에서 읽은 추천 생성 순서를 지킨다.
    for _, o, options in sorted(linked, key=lambda item: item[0]):
        if seat := next((s for s in options if s not in taken), None):
            review(o, seat)

    overdue = {p["id"] for goal in supply.goals.values() for p in goal["parties"] if p.get("is_overdue")}
    left = [s for s in seats if s not in taken and overdue.intersection(s.calls)]
    choices = []
    for o in book:
        v = o["vehicle_id"]
        if v in claims.offers or v in claims.absent or o["slot"] >= supply.starts[0] or shift(o["slot"], SLOT_SECONDS) <= supply.at:
            continue
        choices.append((o, [s for s in left if s.key[1] == o["candidate_id"] and fits(o, s)]))
    for o, options in sorted(choices, key=lambda x: (len(x[1]), x[0]["vehicle_id"])):
        review(o, next((s for s in options if s not in taken), None))
    for o in book:
        if o["vehicle_id"] not in claims.offers:
            review(o)


def _rearrange(plan: Assignment, claims: _Claims, *, final: bool = False) -> None:
    """앉은 차는 빼지 않고, 같은 지점·구간 안에서만 자리를 다시 고른다."""
    for key, nodes in plan.nodes.items():
        cars = set().union(*(plan.members[n] for n in nodes))
        if not cars or len(nodes) == 1:
            continue
        links = {(v, claims.own[v].node): claims.link_count(v) for v in cars if v in claims.own}
        # 동승 한 대의 이음은 두 건일 수 있다. 어느 단계의 합도 한 자리의 범위를 넘지 않게 한다.
        base = max(len(cars), sum(links.values())) + 1
        # 새 차가 들어올 때까지는 저장된 이음을 지킨다. 그 뒤에는 실제 호출을 최대한 채운다.
        real, link = (base ** 2, base) if final else (base, base ** 2)

        def cost(v, node):
            _, (_, forecast) = node
            if not claims.can_link(v, key):
                return 0 if forecast else 1  # 동점이면 실제 호출 자리를 새 차에 남긴다.
            if forecast:
                return 0
            return -(base ** 3 * claims.follows(v, key) + real + link * links.get((v, node), 0))

        local = Assignment({n: plan.room[n] + len(plan.members[n]) for n in nodes})
        local.fill({n: {v: cost(v, n) for v in cars.intersection(plan.costs[n])} for n in nodes}, lambda *_: ())
        # 새 차를 넣으면서 동승 두 호출을 지킨 배치가 이미 최선이면 그대로 둔다.
        if final and any(count == 2 and plan.held[v] == n for (v, n), count in links.items()):
            if sum(local.costs[plan.held[v]][v] for v in cars) == sum(local.costs[n][v] for v, n in local.held.items()):
                continue
        for v, node in local.held.items():
            plan._move(v, node)
        if final:
            continue
        # 미응답 차나 새 차를 넣으려고 따라온 차를 예측 자리로 밀지 않는다.
        protected = {v for v in cars if not plan.held[v][1][1] and claims.follows(v, key)}
        for node in nodes:
            if node[1][1]:
                for v in protected:
                    plan.costs[node].pop(v, None)


def _share(seats: list[_Seat], plan: Assignment, claims: _Claims, settled: set[str]) -> dict[str, tuple[str, ...]]:
    """같은 자리 안에서만 호출을 나눈다. 추천 없이 와 있는 차도 한 팀을 태운다."""
    calls = {v: s.calls for v, s in claims.own.items() if plan.held.get(v) == s.node}
    taken = set(calls.values())
    left = defaultdict(list)
    for s in seats:
        if s.calls and s.calls not in taken:
            left[s.key, s.need].append(s.calls)
    for (key, need), groups in left.items():
        members = plan.members[key, (need, False)] | plan.members[key, (need, True)]
        cars = [v for v in members - calls.keys() if claims.can_link(v, key)]
        cars.sort(key=lambda v: (not claims.follows(v, key), v not in settled, v in claims.pending, v in claims.waiting, v))
        calls.update(zip(cars, groups))
    return calls


def _settle(plan: Assignment, claims: _Claims, drivers: Mapping, uncounted: Mapping, made: Decision) -> None:
    """확보한 차, 수락했고 아직 올 수 있는 차, 제안 중인 차 순서로 자리에 넣는다. 이른 구간부터 채운다."""
    def settle(vehicle_id: str, keys: list[Key]) -> bool:
        driver = drivers.get(vehicle_id) or _ability(claims.offers[vehicle_id], drivers, uncounted)
        nodes = [n for key in keys for n in plan.nodes.get(key, ()) if can_take(driver, n[1][0])]
        # 자기 호출을 먼저 맡기되, 같은 지점·구간의 다른 조건으로 옮길 길은 남긴다.
        if (own := claims.own.get(vehicle_id)) and own.key in keys and plan.settle(vehicle_id, [own.node]):
            for node in nodes:
                plan.costs[node][vehicle_id] = 0
            return True
        return plan.settle(vehicle_id, nodes)

    for group in (claims.secured, claims.expected, claims.pending):
        if group is claims.pending and group:
            _rearrange(plan, claims)
        for start in sorted({key[0] for keys in group.values() for key in keys}):  # 뒤 구간의 빈자리로 먼저 보내면 앞 구간이 빈다
            for vehicle_id, keys in sorted(group.items(), key=lambda x: (not claims.link_count(x[0]), len(x[1]), x[0])):
                if vehicle_id not in plan.held and settle(vehicle_id, [k for k in keys if k[0] <= start]) and group is claims.expected:
                    claims.waiting.add(vehicle_id)
    for vehicle_id in sorted({*claims.ended, *claims.pending} - set(plan.held) - claims.early):
        made.closed.append({"id": claims.offers[vehicle_id]["id"], "reason": "WINDOW_END" if vehicle_id in claims.ended else "EXCESS"})
    made.unverified += sorted(claims.offers[v]["id"] for v in claims.early - (set(plan.held) - claims.waiting))


def _keep(offer: Mapping, driver: Mapping | None, key: Key, need: Need, supply: _Supply, context: Mapping, made: Decision, is_ended: bool) -> None:
    """이어 가는 추천에 이번 계획이 맡긴 구간과 일행의 조건. 수락할 때 이 조건으로 다시 확인한다.

    수락한 구간은 그 구간이 끝났을 때만 바꾼다. 미리 미루면 오지 않는 차의 자리를 끝없이 지킨다.
    """
    if offer["status"] == "ACCEPTED":
        if is_ended:
            made.moved.append({"id": offer["id"], "slot": key[0], "need": need})
        return
    route = driver and supply.reaches(driver, key) and driver["routes"][key[1]]
    until = min(supply.leave_by(driver, key), context["valid_until"]) if route else context["valid_until"]
    made.kept.append({"id": offer["id"], "slot": key[0], "need": need, "until": until, "eta_sec": route["eta_sec"] if route else None,
                      "distance_m": route["distance_m"] if route else None})


def _ids_of(item: Mapping) -> set[str]:
    return {item["driver_id"], item["vehicle_id"], item["shift_id"]}


def _ids(busy: Collection[str], book: list[dict], made: Decision) -> set[str]:
    """배차에 들어갔거나 아직 열린 추천이 쥔 기사·차량·근무."""
    gone = {c["id"] for c in made.closed}
    return set(busy).union(*(_ids_of(o) for o in book if o["id"] not in gone))


def _review(offer: dict, drivers: Mapping, supply: _Supply, busy: set[str], lost: set[str], uncounted: Mapping, made: Decision,
            claims: _Claims, own: _Seat | None) -> None:
    """열린 추천 하나를 확보·제안 중·종료·미확인 가운데 하나로 나눈다."""
    driver, key, vehicle_id = drivers.get(offer["vehicle_id"]), (offer["slot"], offer["candidate_id"]), offer["vehicle_id"]
    driver = driver if _is_same(driver, offer) else None
    claims.offers[vehicle_id] = offer

    def close(reason: str) -> None:
        made.closed.append({"id": offer["id"], "reason": reason})

    if busy & _ids_of(offer) or driver and driver["state"] == "BUSY":
        return close("ACTUAL_DISPATCH")
    here = [k for k in sorted(supply.goals) if k[1] == key[1]]
    if any((supply.goals[k]["policy_revision"], supply.goals[k]["zone"]) != (offer["policy_revision"], offer["zone"]) for k in here):
        return close("POLICY_CHANGED")
    ended = shift(offer["slot"], SLOT_SECONDS) <= supply.at
    if ended and not (driver and offer["status"] == "ACCEPTED" and key[1] in driver.get("near", ())):
        return close("WINDOW_END")
    if vehicle_id in claims.absent:
        made.unverified.append(offer["id"])
        return
    if own and _withdraw(offer, own):
        return close("RECHECK")
    is_early = offer["slot"] < supply.starts[0]
    expected = [own.key] if own else here
    if ended:
        if own and own.key[0] in offer.get("blocked_slots", ()):
            return close("WINDOW_END")
        claims.secured[vehicle_id] = [k for k in expected if supply.may_reach(driver, k)]
        if own and not claims.secured[vehicle_id]:
            claims.expected[vehicle_id] = expected
            made.unverified.append(offer["id"])
        claims.ended.add(vehicle_id)
        return
    if is_early and not own:
        claims.early.add(vehicle_id)
        return
    keys = [own.key] if own else [k for k in here if k == key]
    if offer["status"] == "ACCEPTED":
        is_coming = driver and (driver["state"] == "IDLE" or driver["state"] in ("WAITING", "INBOUND") and driver.get("candidate_id") == key[1])
        claims.expected[vehicle_id] = expected if driver is None and offer["shift_id"] in uncounted else [
            k for k in expected if is_coming and supply.may_come(driver, k)]
        if found := [k for k in keys if is_coming and supply.may_reach(driver, k)]:
            claims.secured[vehicle_id] = found
        elif not is_early:
            made.unverified.append(offer["id"])
    elif not keys:
        return close("EXCESS")
    elif found := [k for k in keys if driver is None and offer["shift_id"] in lost or driver and driver["state"] == "IDLE" and (
            supply.is_unknown(driver, k) or supply.reaches(driver, k) and parse(supply.at) < parse(supply.leave_by(driver, k)))]:
        claims.pending[vehicle_id] = found  # 확인하지 못했을 뿐인 차도 보낼 때 정한 시한까지 그대로 둔다
    else:
        return close("RECHECK")
    if is_early:
        claims.early.add(vehicle_id)
    return None


def _offer(driver: Mapping, key: Key, need: Need, goal: Mapping, supply: _Supply, context: Mapping) -> dict:
    route, leave_by = driver["routes"][key[1]], supply.leave_by(driver, key)
    return {"driver_id": driver["driver_id"], "vehicle_id": driver["vehicle_id"], "shift_id": driver["shift_id"], "zone": goal["zone"],
            "dispatch_zone_id": goal.get("dispatch_zone_id"), "candidate_id": key[1], "slot": key[0], "status": "OFFERED",
            "expires_at": min(shift(supply.at, OFFER_SECONDS), context["valid_until"], leave_by), "eta_sec": route["eta_sec"],
            "distance_m": route["distance_m"], "leave_by": leave_by, "policy_revision": goal["policy_revision"], "seat_count": need.seats,
            "is_pool": need.is_pool, "taxi_type": need.taxi_type}
