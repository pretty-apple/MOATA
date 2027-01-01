"""지점별 목표와 공급, 지금까지의 추천을 보고 무엇을 닫고 누구에게 새로 추천할지 정한다. DB·시계를 쓰지 않는다.

확보(secured)는 수락했거나 현장에 있는 차로 채운 대수이고, 제안 중(pending)은 답을 기다리는 차다. 제안을 확보로 세지 않는다.
"""
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction

from planning.contract import DEFAULTS, SLOT_SECONDS, PlanningError, check_document, is_count, parse, shift, slot_starts
from planning.supply.assignment import assign

FRESH_SECONDS = 90  # 인계 규격의 기준. 실제 기사는 dispatch.rules의 더 짧은 기준을 먼저 통과한다
OFFER_SECONDS = 30
COOLDOWN_SECONDS = 300
REPLY_MARGIN_SECONDS = 30  # 새로 추천하는 차는 답하는 시간만큼 늦게 출발한다

Key = tuple[str, str]  # (구간 시작, 지점)
Need = tuple[bool, int]  # 차 한 대의 조건: (확정된 동승인지, 좌석)


@dataclass
class Decision:
    closed: list[dict] = field(default_factory=list)  # {id, reason}
    kept: list[dict] = field(default_factory=list)  # {id, eta_sec, distance_m, leave_by}
    moved: list[dict] = field(default_factory=list)  # {id, slot}
    offers: list[dict] = field(default_factory=list)
    rows: list[dict] = field(default_factory=list)
    unverified: list = field(default_factory=list)  # 수락했지만 지금 도착할 수 있는지 확인되지 않은 추천


def read_goals(doc: dict, context: dict) -> dict[Key, dict]:
    starts = slot_starts(context)
    if [r["start"] for r in doc["rows"]] != starts:
        raise PlanningError("WINDOW")
    goals: dict[Key, dict] = {}
    for row in doc["rows"]:
        for site in row["selected"]:
            key = row["start"], site.get("candidate_id")
            if (not key[1] or key in goals or key[1] in doc["closed"]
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


def read_needs(site: Mapping) -> list[Need]:
    """목표 대수만큼의 차마다 필요한 조건. 채우기 어려운 것부터 준다. 줄인 가상 쌍은 두 팀이 함께 탈 좌석으로 센다."""
    pools: dict[str, int] = {}
    fixed, free = [], []  # 가상 쌍을 만들 수 없는 일행과 만들 수 있는 일행
    for p in site["parties"]:
        if p.get("pool_id"):
            pools[p["pool_id"]] = pools.get(p["pool_id"], 0) + p["size"]
        else:
            (free if p.get("pool") and p["source"] == "ESTIMATE" else fixed).append(p["size"])
    free.sort()
    pairs = []
    while len(free) > 1 and len(pools) + len(pairs) < site.get("pair_savings", 0):
        largest = free.pop()
        if largest + free[0] <= DEFAULTS["max_pool_seats"]:
            pairs.append(largest + free.pop(0))
        else:
            fixed.append(largest)
    alone = (pairs + sorted(fixed + free, reverse=True) + [1] * site["target_cars"])[:max(0, site["target_cars"] - len(pools))]
    return sorted([(True, n) for n in pools.values()] + [(False, n) for n in alone], reverse=True)


def can_take(driver: Mapping, need: Need) -> bool:
    return driver["seats"] >= need[1] and (not need[0] or driver.get("can_pool", True))


def fill_needs(needs: Sequence[Need], drivers: Sequence[Mapping]) -> tuple[list[Need], list[Mapping]]:
    """(채우지 못한 조건, 쓰이지 않은 차). 어려운 조건부터 채우고, 막히면 앞의 차를 다른 조건으로 옮긴다."""
    taken: dict[int, int] = {}  # {차의 순번: 조건의 순번}

    def find(n: int, seen: set[int]) -> bool:
        for i, d in enumerate(drivers):
            if i not in seen and can_take(d, needs[n]):
                seen.add(i)
                if i not in taken or find(taken[i], seen):
                    taken[i] = n
                    return True
        return False

    left = [need for n, need in enumerate(needs) if not find(n, set())]
    return left, [d for i, d in enumerate(drivers) if i not in taken]


def _is_same(driver: Mapping | None, offer: Mapping) -> bool:
    return driver is not None and all(driver[k] == offer[k] for k in ("driver_id", "vehicle_id", "shift_id"))


class _Supply:
    def __init__(self, goals: Mapping[Key, dict], at: str, fresh_seconds: int):
        self.goals, self.at, self.fresh_seconds = goals, at, fresh_seconds

    def _is_fresh(self, driver: Mapping) -> bool:
        seen, received, at = parse(driver["observed_at"]), parse(driver["received_at"]), parse(self.at)
        return seen <= received <= at and (at - seen).total_seconds() < self.fresh_seconds

    def leave_by(self, driver: Mapping, key: Key) -> str:
        """이때까지 떠나야 구간이 시작하기 전에 닿는다."""
        return shift(key[0], -driver["routes"][key[1]]["eta_sec"] - self.goals[key].get("cutoff_lead_seconds", 0))

    def reaches(self, driver: Mapping, key: Key, margin: int = 0) -> bool:
        """구간이 시작하기 전에 맞는 방향으로 닿는지. 경로를 모르면 닿지 못하는 것으로 본다."""
        goal, route = self.goals.get(key), driver["routes"].get(key[1])
        if not goal or not route or not self._is_fresh(driver) or route["approach"] != goal["approach"]:
            return False
        return is_count(route["eta_sec"]) and is_count(route["distance_m"]) and parse(shift(self.at, margin)) <= parse(self.leave_by(driver, key))

    def slots_at(self, candidate_id: str | None) -> list[Key]:
        return [key for key in sorted(self.goals) if key[1] == candidate_id]


def _is_there(driver: Mapping, candidate_id: str) -> bool:
    """그 지점에 이미 와 있는지. 가겠다고 한 것이나 가는 중인 것은 도착이 아니다."""
    return driver["state"] == "WAITING" and driver.get("candidate_id") == candidate_id or driver.get("near") == candidate_id


def decide(doc: dict, fleet: Mapping, book: list[dict], at: str, *, busy: Collection[str] = (), blocked: Collection[str] = (),
           fresh_seconds: int = FRESH_SECONDS) -> Decision:
    """book은 이 장소의 열린 추천(OFFERED·ACCEPTED)이다. busy는 실제 배차에 들어간 기사·차량·근무, blocked는 새로 추천하지 않을 ID다."""
    context = check_document(doc, "zones")
    if not parse(context["issued_at"]) <= parse(at) < parse(context["valid_until"]):
        raise PlanningError("STALE_PLAN")
    goals, drivers = read_goals(doc, context), read_drivers(fleet, context)
    supply, made = _Supply(goals, at, fresh_seconds), Decision()
    secured: dict[Key, list[dict]] = {key: [] for key in goals}
    pending: dict[Key, list[dict]] = {key: [] for key in goals}
    for offer in book:
        _review(offer, drivers, supply, set(busy), made, secured, pending)
    held = _ids(busy, book, made)
    for d in drivers.values():  # 추천 없이 이미 와 있거나 오는 차. 닿을 수 있는 가장 이른 구간에 센다
        if d["state"] in ("WAITING", "INBOUND") and not held & _ids_of(d):
            if key := next((k for k in supply.slots_at(d.get("candidate_id")) if supply.reaches(d, k)), None):
                secured[key].append(d)
    gaps, filled, asked = {}, {}, {}
    for key in sorted(goals):
        needs = read_needs(goals[key])
        left, _ = fill_needs(needs, secured[key])
        gaps[key], extra = fill_needs(left, [drivers[o["vehicle_id"]] for o in pending[key]])
        filled[key], asked[key] = len(needs) - len(left), len(left) - len(gaps[key])
        made.closed += [{"id": o["id"], "reason": "EXCESS"} for o in pending[key] if any(o["vehicle_id"] == d["vehicle_id"] for d in extra)]
    held = _ids(busy, book, made) | set(blocked)  # 방금 닫은 추천의 차는 다시 고를 수 있다
    idle = [d for d in drivers.values() if d["state"] == "IDLE" and not held & _ids_of(d)]
    costs = {(key, need): {d["vehicle_id"]: d["routes"][key[1]]["eta_sec"] for d in idle
                           if can_take(d, need) and supply.reaches(d, key, REPLY_MARGIN_SECONDS)} for key, left in gaps.items() for need in left}
    found = {vehicle_id: key for vehicle_id, (key, _) in assign(_levels(gaps, goals), costs).items()}
    for vehicle_id, key in sorted(found.items(), key=lambda x: (x[1], drivers[x[0]]["routes"][x[1][1]]["eta_sec"], x[0])):
        made.offers.append(_offer(drivers[vehicle_id], key, goals[key], supply, context))
    for key in sorted(goals):
        new = sum(k == key for k in found.values())
        made.rows.append({"start": key[0], "zone": goals[key]["zone"], "candidate_id": key[1], "target": goals[key]["target_cars"],
                          "secured": filled[key], "pending": asked[key] + new, "unsecured": len(gaps[key]) + asked[key],
                          "no_candidate": len(gaps[key]) - new})
    gone = {c["id"] for c in made.closed}
    made.kept = [k for k in made.kept if k["id"] not in gone]
    return made


def _ids_of(item: Mapping) -> set[str]:
    return {item["driver_id"], item["vehicle_id"], item["shift_id"]}


def _ids(busy: Collection[str], book: list[dict], made: Decision) -> set[str]:
    """배차에 들어갔거나 아직 열린 추천이 쥔 기사·차량·근무."""
    gone = {c["id"] for c in made.closed}
    return set(busy).union(*(_ids_of(o) for o in book if o["id"] not in gone))


def _review(offer: dict, drivers: Mapping, supply: _Supply, busy: set[str], made: Decision, secured: dict, pending: dict) -> None:
    """열린 추천 하나를 확보·제안 중·종료·미확인 가운데 하나로 나눈다."""
    driver, key = drivers.get(offer["vehicle_id"]), (offer["slot"], offer["candidate_id"])
    is_same = _is_same(driver, offer)

    def close(reason: str) -> None:
        made.closed.append({"id": offer["id"], "reason": reason})

    if busy & _ids_of(offer) or is_same and driver["state"] == "BUSY":
        return close("ACTUAL_DISPATCH")
    if parse(shift(offer["slot"], SLOT_SECONDS)) <= parse(supply.at):
        # 구간이 끝나도 손님을 못 태운 채 그 지점에 와 있는 차만 다음 구간으로 잇는다. 오지 않은 차를 계속 확보로 세면 빈자리가 가려진다
        later = is_same and offer["status"] == "ACCEPTED" and _is_there(driver, offer["candidate_id"]) and next(
            (k for k in supply.slots_at(offer["candidate_id"]) if supply.reaches(driver, k)), None)
        if not later:
            return close("WINDOW_END")
        key = later
    if (goal := supply.goals.get(key)) and (goal["policy_revision"], goal["zone"]) != (offer["policy_revision"], offer["zone"]):
        return close("POLICY_CHANGED")
    if offer["status"] == "OFFERED":
        if not is_same or driver["state"] != "IDLE" or not supply.reaches(driver, key):
            return close("RECHECK")
        route = driver["routes"][key[1]]
        made.kept.append({"id": offer["id"], "eta_sec": route["eta_sec"], "distance_m": route["distance_m"], "leave_by": supply.leave_by(driver, key)})
        pending[key].append(offer)
        return None
    is_coming = is_same and (driver["state"] == "IDLE" or driver["state"] in ("WAITING", "INBOUND") and driver.get("candidate_id") == key[1])
    if is_coming and supply.reaches(driver, key):
        secured[key].append(driver)
        if key[0] != offer["slot"]:
            made.moved.append({"id": offer["id"], "slot": key[0]})
    else:
        made.unverified.append(offer["id"])
    return None


def _levels(gaps: Mapping[Key, list[Need]], goals: Mapping[Key, dict]) -> list[list[tuple[Key, Need]]]:
    """채울 자리의 순서. 이른 구간이 먼저고, 같은 구간에서는 목표를 가장 덜 채운 지점, 더 많이 모자란 지점 순서다. 모두 같으면 한 묶음이다."""
    levels, left = [], {key: list(needs) for key, needs in gaps.items()}

    def rank(key: Key) -> tuple:
        target = goals[key]["target_cars"]
        return key[0], Fraction(target - len(left[key]), target), -len(left[key])

    while short := [key for key, needs in left.items() if needs]:
        first = min(map(rank, short))
        levels.append([(key, left[key].pop(0)) for key in [k for k in short if rank(k) == first]])
    return levels


def _offer(driver: Mapping, key: Key, goal: Mapping, supply: _Supply, context: Mapping) -> dict:
    route, leave_by = driver["routes"][key[1]], supply.leave_by(driver, key)
    return {"driver_id": driver["driver_id"], "vehicle_id": driver["vehicle_id"], "shift_id": driver["shift_id"], "zone": goal["zone"],
            "dispatch_zone_id": goal.get("dispatch_zone_id"), "candidate_id": key[1], "slot": key[0], "status": "OFFERED",
            "expires_at": min(shift(supply.at, OFFER_SECONDS), context["valid_until"], leave_by), "eta_sec": route["eta_sec"],
            "distance_m": route["distance_m"], "leave_by": leave_by, "policy_revision": goal["policy_revision"]}
