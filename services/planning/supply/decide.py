"""지점별 목표와 공급, 지금까지의 추천을 보고 무엇을 닫고 누구에게 새로 추천할지 정한다. DB·시계를 쓰지 않는다.

확보(secured)는 수락했거나 현장에 있는 차이고, 제안 중(pending)은 답을 기다리는 차다. 제안을 확보로 세지 않는다.
"""
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from fractions import Fraction

from planning.contract import SLOT_SECONDS, PlanningError, check_document, is_count, parse, shift, slot_starts
from planning.supply.assignment import assign

FRESH_SECONDS = 90  # 인계 규격의 시연 기준. 실제 기사는 dispatch.rules의 더 짧은 기준을 먼저 통과한다
OFFER_SECONDS = 30
COOLDOWN_SECONDS = 300
REPLY_MARGIN_SECONDS = 30  # 새로 추천하는 차는 답하는 시간만큼 늦게 출발한다

Key = tuple[str, str]  # (구간 시작, 지점)


@dataclass
class Decision:
    closed: list[dict] = field(default_factory=list)  # {id, reason}
    kept: list[dict] = field(default_factory=list)  # {id, eta_sec, distance_m}
    moved: list[dict] = field(default_factory=list)  # {id, slot}
    offers: list[dict] = field(default_factory=list)
    rows: list[dict] = field(default_factory=list)
    unverified: list = field(default_factory=list)  # 수락했지만 지금 도착할 수 있는지 확인되지 않은 추천


def read_goals(doc: dict, context: dict) -> dict[Key, dict]:
    starts = slot_starts(context)
    if [r["start"] for r in doc["rows"]] != starts:
        raise PlanningError("WINDOW")
    goals: dict[Key, dict] = {}
    closed = set(doc["closed"])
    for row in doc["rows"]:
        for site in row["selected"]:
            key = row["start"], site.get("candidate_id")
            if (not key[1] or key in goals or closed & {key[1], site["zone"], site.get("dispatch_zone_id")}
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


def _seats_needed(site: Mapping) -> int:
    """이 지점의 가장 큰 일행이 탈 수 있는 좌석. 확정된 동승은 두 팀을 합친다."""
    sizes: dict = {}
    for number, p in enumerate(site["parties"]):
        key = p.get("pool_id") or number
        sizes[key] = sizes.get(key, 0) + p["size"]
    return max(sizes.values(), default=1)


def _is_same(driver: Mapping | None, offer: Mapping) -> bool:
    return driver is not None and all(driver[k] == offer[k] for k in ("driver_id", "vehicle_id", "shift_id"))


class _Supply:
    def __init__(self, goals: Mapping[Key, dict], at: str, fresh_seconds: int):
        self.goals, self.at, self.fresh_seconds = goals, at, fresh_seconds

    def _is_fresh(self, driver: Mapping) -> bool:
        seen, received, at = parse(driver["observed_at"]), parse(driver["received_at"]), parse(self.at)
        return seen <= received <= at and (at - seen).total_seconds() < self.fresh_seconds

    def reaches(self, driver: Mapping, key: Key, margin: int = 0) -> bool:
        """구간이 시작하기 전에 맞는 방향으로 닿는지. 경로를 모르면 닿지 못하는 것으로 본다."""
        goal, route = self.goals.get(key), driver["routes"].get(key[1])
        if not goal or not route or driver["seats"] < _seats_needed(goal) or not self._is_fresh(driver):
            return False
        if route["approach"] != goal["approach"] or not (is_count(route["eta_sec"]) and is_count(route["distance_m"])):
            return False
        return parse(shift(self.at, route["eta_sec"] + margin + goal.get("cutoff_lead_seconds", 0))) <= parse(key[0])


def decide(doc: dict, fleet: Mapping, book: list[dict], at: str, *, busy: Collection[str] = (), blocked: Collection[str] = (),
           fresh_seconds: int = FRESH_SECONDS) -> Decision:
    """book은 이 장소의 열린 추천(OFFERED·ACCEPTED)이다. busy는 실제 배차에 들어간 기사·차량·근무, blocked는 새로 추천하지 않을 ID다."""
    context = check_document(doc, "zones")
    if not parse(context["issued_at"]) <= parse(at) < parse(context["valid_until"]):
        raise PlanningError("STALE_PLAN")
    goals, drivers = read_goals(doc, context), read_drivers(fleet, context)
    supply, made = _Supply(goals, at, fresh_seconds), Decision()
    secured: dict[Key, set[str]] = {key: set() for key in goals}
    pending: dict[Key, list[dict]] = {key: [] for key in goals}
    held = set(busy)
    for offer in book:
        _review(offer, drivers, supply, set(busy), made, secured, pending)
        held |= {offer["driver_id"], offer["vehicle_id"], offer["shift_id"]}
    for vehicle_id, d in drivers.items():  # 추천 없이 이미 와 있거나 오는 차
        key = d.get("start"), d.get("candidate_id")
        if d["state"] in ("WAITING", "INBOUND") and not held & {d["driver_id"], vehicle_id, d["shift_id"]} and supply.reaches(d, key):
            secured[key].add(vehicle_id)
    held |= set(blocked)

    gaps = {}
    for key in sorted(goals):
        gap = max(0, goals[key]["target_cars"] - len(secured[key]))
        made.closed += [{"id": o["id"], "reason": "EXCESS"} for o in pending[key][gap:]]
        pending[key] = pending[key][:gap]
        gaps[key] = gap - len(pending[key])
    idle = [d for d in drivers.values() if d["state"] == "IDLE" and not held & {d["driver_id"], d["vehicle_id"], d["shift_id"]}]
    costs = {key: {d["vehicle_id"]: d["routes"][key[1]]["eta_sec"] for d in idle if supply.reaches(d, key, REPLY_MARGIN_SECONDS)}
             for key in goals if gaps[key]}
    found = assign(_order(gaps, goals), costs)
    for vehicle_id, key in sorted(found.items(), key=lambda x: (x[1], costs[x[1]][x[0]], x[0])):
        made.offers.append(_offer(drivers[vehicle_id], key, goals[key], at, context))
    for key in sorted(goals):
        new = sum(k == key for k in found.values())
        made.rows.append({"start": key[0], "zone": goals[key]["zone"], "candidate_id": key[1], "target": goals[key]["target_cars"],
                          "secured": len(secured[key]), "pending": len(pending[key]) + new, "unsecured": gaps[key] + len(pending[key]),
                          "no_candidate": gaps[key] - new})
    kept = {o["id"] for offers in pending.values() for o in offers}
    made.kept = [k for k in made.kept if k["id"] in kept]
    return made


def _review(offer: dict, drivers: Mapping, supply: _Supply, busy: set[str], made: Decision, secured: dict, pending: dict) -> None:
    """열린 추천 하나를 확보·제안 중·종료·미확인 가운데 하나로 나눈다."""
    driver, key = drivers.get(offer["vehicle_id"]), (offer["slot"], offer["candidate_id"])
    is_same = _is_same(driver, offer)

    def close(reason: str) -> None:
        made.closed.append({"id": offer["id"], "reason": reason})

    if busy & {offer["driver_id"], offer["vehicle_id"], offer["shift_id"]} or is_same and driver["state"] == "BUSY":
        return close("ACTUAL_DISPATCH")
    if parse(shift(offer["slot"], SLOT_SECONDS)) <= parse(supply.at):
        # 구간이 끝나도 손님을 못 태운 채 그 지점에 있는 차는 다음 구간의 확보로 이어 간다. 닫으면 온 차에게 다시 추천한다
        later = next((k for k in sorted(supply.goals) if k[1] == offer["candidate_id"]), None)
        if offer["status"] != "ACCEPTED" or not later or not is_same or not supply.reaches(driver, later):
            return close("WINDOW_END")
        key = later
    if (goal := supply.goals.get(key)) and (goal["policy_revision"], goal["zone"]) != (offer["policy_revision"], offer["zone"]):
        return close("POLICY_CHANGED")
    if offer["status"] == "OFFERED":
        if not is_same or driver["state"] != "IDLE" or not supply.reaches(driver, key):
            return close("RECHECK")
        route = driver["routes"][key[1]]
        made.kept.append({"id": offer["id"], "eta_sec": route["eta_sec"], "distance_m": route["distance_m"]})
        pending[key].append(offer)
        return None
    is_there = is_same and (driver["state"] == "IDLE" or driver["state"] in ("WAITING", "INBOUND") and driver.get("candidate_id") == key[1])
    if is_there and supply.reaches(driver, key):
        secured[key].add(offer["vehicle_id"])
        if key[0] != offer["slot"]:
            made.moved.append({"id": offer["id"], "slot": key[0]})
    else:
        made.unverified.append(offer["id"])
    return None


def _order(gaps: Mapping[Key, int], goals: Mapping[Key, dict]) -> list[Key]:
    """채울 자리의 순서. 이른 구간이 먼저고, 같은 구간에서는 목표를 가장 덜 채운 지점, 더 많이 모자란 지점 순서다."""
    order = []
    left = dict(gaps)
    while short := [key for key, count in left.items() if count]:
        key = min(short, key=lambda k: (k[0], Fraction(goals[k]["target_cars"] - left[k], goals[k]["target_cars"]), -left[k], k[1]))
        order.append(key)
        left[key] -= 1
    return order


def _offer(driver: Mapping, key: Key, goal: Mapping, at: str, context: Mapping) -> dict:
    route = driver["routes"][key[1]]
    return {"driver_id": driver["driver_id"], "vehicle_id": driver["vehicle_id"], "shift_id": driver["shift_id"], "zone": goal["zone"],
            "dispatch_zone_id": goal.get("dispatch_zone_id"), "candidate_id": key[1], "slot": key[0], "status": "OFFERED",
            "expires_at": min(shift(at, OFFER_SECONDS), context["valid_until"]), "eta_sec": route["eta_sec"], "distance_m": route["distance_m"],
            "leave_by": shift(key[0], -route["eta_sec"] - goal.get("cutoff_lead_seconds", 0)), "policy_revision": goal["policy_revision"]}
