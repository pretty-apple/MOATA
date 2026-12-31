"""격자별 일행을 승차 지점에 나누고 지점마다 필요한 차량 수를 정한다. 넘겨받은 값만 계산한다.

일행은 쪼개지 않고, 이미 약속한 승차 지점을 묻지 않고 바꾸지 않는다. 자리가 없는 일행은 다음 구간으로 한 번 넘긴다.
"""
from collections import Counter
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field
from itertools import combinations
from math import floor

from planning.contract import (CALL_SOURCES, SLOT_COUNT, SLOT_SECONDS, PlanningError, check_document, fingerprint, group_units, is_count,
                               parse, shift, slot_starts)
from planning.spatial.curb import generate, is_permitted

# 아래 세 값은 시연 기준이며 현장에서 잰 값이 아니다
CROWD_PER_TURN = 650  # 같은 출구로 이만큼 나올 때마다 처리 대수를 하나 줄인다
WAITING_PER_CAR = 4  # 차 한 대를 기다리는 사람 수
OPENING_COST_SECONDS = 180  # 지점을 하나 더 열 때 더하는 비용. 걷는 시간과 같은 단위다
MAX_EXACT_SITES = 10  # 이보다 많으면 모든 조합 대신 열 수 있는 지점을 모두 쓴다
COPIED = ("passenger_point", "driver_point", "approach", "side", "policy_revision")
OPTIONAL = ("dispatch_zone_id", "heading")


@dataclass
class Board:
    """구간별로 지금까지 배치한 일행. (구간, 지점)과 (구간, 진입로)마다 차량 단위로 센다."""
    placed: dict[tuple[int, str], list[list[dict]]] = field(default_factory=dict)
    lanes: Counter = field(default_factory=Counter)
    asked: Counter = field(default_factory=Counter)  # 재동의를 물어 비워 둔 자리

    def copy(self) -> "Board":
        return Board({k: list(v) for k, v in self.placed.items()}, Counter(self.lanes), Counter(self.asked))

    def count(self, slot: int, site_id: str) -> int:
        return len(self.placed.get((slot, site_id), ()))

    def put(self, slot: int, site: Mapping, unit: list[dict]) -> None:
        self.placed.setdefault((slot, site["candidate_id"]), []).append(unit)
        self.lanes[slot, site["lane"]] += 1


def count_cars(parties: list[dict], pool_success: float, max_seats: int) -> dict:
    """목표 = 팀 수 − 확정된 묶음 − 내림(서로 겹치지 않는 가상 쌍 × 성사율)."""
    confirmed = len(parties) - len(group_units(parties, max_seats))
    sizes = sorted(p["size"] for p in parties if p.get("pool") and p["source"] == "ESTIMATE")
    possible = 0
    while len(sizes) > 1:
        largest = sizes.pop()
        if largest + sizes[0] <= max_seats:
            sizes.pop(0)
            possible += 1
    savings = confirmed + floor(possible * pool_success)
    return {"teams": len(parties), "confirmed_pairs": confirmed, "candidate_pairs": possible, "pair_savings": savings,
            "target_cars": len(parties) - savings, "solo_cars": len(parties)}


class _Planner:
    def __init__(self, context: dict, settings: Mapping, geo: Mapping, sites: list[dict], closed: Collection[str], rows: list[dict]):
        self.settings, self.sites = settings, {s["candidate_id"]: s for s in sites}
        self.lane_limits = geo.get("lane_limits", {"AB": settings["shared_limit"]})
        self.open: list[dict[str, dict]] = []
        self.capacity: list[dict[str, int]] = []
        for slot, start in enumerate(slot_starts(context)):
            crowd = {r["origin"]: r["exits"] for r in rows if r["slot"] == slot}
            found = {k: s for k, s in self.sites.items() if self._is_open(s, slot, start, context["mode"], closed)}
            self.open.append(found)
            self.capacity.append({k: self._capacity(s, slot, crowd) for k, s in found.items()})

    def _is_open(self, site: dict, slot: int, start: str, mode: str, closed: Collection[str]) -> bool:
        begin, end = parse(start), parse(shift(start, SLOT_SECONDS))
        return (not {site["candidate_id"], site["zone_id"], site.get("dispatch_zone_id")} & set(closed)
                and _bays(site, slot) > 0 and is_permitted(site, mode) and (site.get("policy_revision") or 0) > 0
                and parse(site["valid_from"]) <= begin and (site["valid_to"] is None or end <= parse(site["valid_to"]))
                and not any((a is None or parse(a) < end) and (b is None or parse(b) > begin) for a, b in site.get("blocked_windows", [])))

    def _capacity(self, site: dict, slot: int, crowd: Mapping[str, int]) -> int:
        turns = SLOT_SECONDS // max(self.settings["turn_sec"], site["turn_sec"])
        cars = min(self.settings["bays"], _bays(site, slot)) * turns - crowd.get(site["access_origin"], 0) // CROWD_PER_TURN
        return max(0, min(cars, site["waiting_space_people"] // WAITING_PER_CAR))

    def _delay(self, unit: list[dict], walk: int, waited: int) -> int:
        """격자를 떠난 구간보다 몇 구간 늦게 승차 지점에 닿는지. 구간 한가운데에 떠난다고 본다. 호출한 승객은 승차 시각으로 온다."""
        if not self.settings.get("is_walk_aligned") or unit[0]["source"] in CALL_SOURCES:
            return 0
        return max(0, (SLOT_SECONDS // 2 + walk) // SLOT_SECONDS - waited)

    def options(self, unit: list[dict], slot: int, *, is_released: bool = False) -> list[tuple[int, str, int]]:
        """[(걷는 시간의 합, 지점, 승차 구간)]. 계산 범위를 넘어 닿는 지점의 구간은 SLOT_COUNT 이상이다."""
        found = []
        for k, site in self.sites.items():
            if not is_released and any(p["hold"] not in (None, k) for p in unit):
                continue
            walks = [site["walk_sec"].get(p["origin"]) for p in unit]
            if any(w is None or not 0 <= w <= self.settings["walk_limit_s"] for w in walks):
                continue
            at = slot + self._delay(unit, max(walks), slot - unit[0]["exit_slot"])
            if at >= SLOT_COUNT or k in self.open[at]:
                found.append((sum(walks), k, at))
        return sorted(found)

    def has_room(self, board: Board, slot: int, site_id: str) -> bool:
        lane = self.sites[site_id]["lane"]
        used = board.count(slot, site_id) + board.asked[slot, site_id]
        return used < self.capacity[slot][site_id] and board.lanes[slot, lane] < self.lane_limits.get(lane, float("inf"))

    def fill(self, board: Board, slot: int, work: list[tuple[list[dict], list]]) -> tuple[Board, list, list]:
        """(배치판, 자리가 없는 일행, 약속한 지점에 못 태우는 일행). 여는 지점의 조합을 바꿔 가며 가장 나은 것을 고른다."""
        best = None
        for chosen in self._choices(slot, work):
            tried, missed, broken, walked, opened = board.copy(), [], [], 0, set()
            for unit, options in work:
                for cost, k, at in options:
                    if k in chosen and self.has_room(tried, at, k):
                        tried.put(at, self.sites[k], unit)
                        walked, opened = walked + cost, opened | {(at, k)}
                        break
                else:
                    (broken if unit[0]["hold"] else missed).append(unit)
            score = (len(broken), sum(u[0]["source"] != "ESTIMATE" for u in missed), len(missed),
                     walked + OPENING_COST_SECONDS * len(opened), chosen)
            if best is None or score < best[0]:
                best = score, tried, missed, broken
        return best[1:]

    def _choices(self, slot: int, work: list) -> Iterator[tuple[str, ...]]:
        usable = {k for _, options in work for _, k, _ in options}
        sites = tuple(k for k in self.sites if k in usable)
        if len(sites) > MAX_EXACT_SITES:
            return iter([sites])
        return (chosen for n in range(len(sites) + 1) for chosen in combinations(sites, n))


def _bays(site: Mapping, slot: int) -> int:
    return site["bays_by_slot"][slot] if "bays_by_slot" in site else site["bays"]


def _read_units(rows: list[dict], origins: list[str], starts: list[str], max_seats: int) -> list[list[list[dict]]]:
    """구간마다 차량 단위로 묶은 일행. 격자·구간이 빠지거나 겹치면 받지 않는다."""
    if sorted((r["slot"], r["origin"]) for r in rows) != [(i, g) for i in range(SLOT_COUNT) for g in sorted(origins)]:
        raise PlanningError("GRID_ROWS")
    seen: set[str] = set()
    pools: set[str] = set()
    found = []
    for slot, start in enumerate(starts):
        parties = []
        for row in (r for r in rows if r["slot"] == slot):
            if row["start"] != start:
                raise PlanningError("CLOCK")
            if not is_count(row["exits"]):
                raise PlanningError("EXITS")
            for p in row["parties"]:
                if p["id"] in seen or type(p["size"]) is not int or not 1 <= p["size"] <= 4:
                    raise PlanningError("PARTY")
                seen.add(p["id"])
                parties.append({**p, "origin": row["origin"], "exit_slot": slot})
        units = group_units(parties, max_seats)
        for unit in units:
            if pool_id := unit[0].get("pool_id"):
                if pool_id in pools:
                    raise PlanningError("DUPLICATE_POOL")
                pools.add(pool_id)
        found.append(units)
    return found


def build_zones(forecast: dict, settings: Mapping, geo: dict, closed: Collection[str] = (), previous: Mapping[str, int] | None = None) -> dict:
    """forecast 문서와 지도로 zones 문서를 만든다. previous = {도로 구간: 지금 쓰는 지점의 거리}.

    settings의 is_walk_aligned를 켜면 걸어서 다음 구간에 닿는 예측 일행을 그 구간의 수요로 센다.
    """
    context = dict(check_document(forecast, "forecast"))
    if geo["map_version"] != context["map_version"]:
        raise PlanningError("MAP")
    if not 0 <= settings["pool_success"] <= 1:
        raise PlanningError("POOL_SUCCESS")
    context["generation"] = max(context["generation"], settings.get("generation", 1))
    context["control_version"] = settings.get("control_version", context["control_version"])
    generated = generate(forecast, geo, previous)
    sites = geo["candidates"] + generated
    if len({s["candidate_id"] for s in sites}) != len(sites) or not all(s["candidate_id"] for s in sites):
        raise PlanningError("DUPLICATE_CANDIDATE")
    closed = sorted({*closed, *(s["candidate_id"] for s in sites if s["closed"])})
    max_seats = settings["max_pool_seats"]
    context["plan_id"] = "p-" + fingerprint([context, geo, closed, dict(settings), previous or {}, forecast["rows"]])

    starts = slot_starts(context)
    fresh = _read_units(forecast["rows"], context["origins"], starts, max_seats)
    planner = _Planner(context, settings, geo, sites, closed, forecast["rows"])
    board, carried, review, later, unplaced = Board(), [], [], [], []
    for slot in range(SLOT_COUNT):
        work = []
        for unit in carried + fresh[slot]:
            options = planner.options(unit, slot)
            inside = [o for o in options if o[2] < SLOT_COUNT]
            if options and not inside:  # 어느 지점이든 계산 범위 뒤에야 닿는다. 자리가 모자란 것과 다르다
                later.append(unit)
            else:
                work.append((unit, inside))
        work.sort(key=lambda w: (not w[0][0]["hold"], w[0][0]["source"] == "ESTIMATE", len(w[1]), w[0][0]["id"]))
        board, carried, broken = planner.fill(board, slot, work)
        for unit in broken:
            review += _ask_again(planner, board, slot, unit, context, closed)
        unplaced.append([p["id"] for unit in carried for p in unit])

    rows = [{"start": start, "selected": [_view(planner, board, slot, k, settings, max_seats) for k in planner.open[slot] if board.count(slot, k)],
             "unplaced": unplaced[slot], "capacity": planner.capacity[slot]} for slot, start in enumerate(starts)]
    doc = {"context": context, "stage": "zones", "closed": closed, "rows": rows, "review": review,
           "road_controls": {s["road_id"]: {"blocked_m": s["blocked_m"], "half": s["bays"] * s["bay_m"] / 2} for s in geo.get("curbs", [])},
           "generated": generated}
    if settings.get("is_walk_aligned"):
        doc["later"] = [p["id"] for unit in later for p in unit]
    _check_balance(fresh, rows, review, later)
    return doc


def _ask_again(planner: _Planner, board: Board, slot: int, unit: list[dict], context: dict, closed: list[str]) -> list[dict]:
    """약속한 지점에 태울 수 없는 일행에게 물을 내용. 대체 지점의 자리는 답을 받을 때까지 비워 둔다."""
    alternative = next((k for _, k, at in planner.options(unit, slot, is_released=True)
                        if k != unit[0]["hold"] and at == slot and planner.has_room(board, slot, k)), None)
    if alternative:
        board.asked[slot, alternative] += 1
        board.lanes[slot, planner.sites[alternative]["lane"]] += 1
    return [{**{k: v for k, v in p.items() if k != "exit_slot"}, "state": "RECONSENT_REQUIRED", "alternative": alternative, "version": p["version"],
             "reason": "REVIEW" if alternative else "NO_ALTERNATIVE", "control_version": context["control_version"],
             "generation": context["generation"], "closed": closed} for p in unit]


def _view(planner: _Planner, board: Board, slot: int, site_id: str, settings: Mapping, max_seats: int) -> dict:
    site = planner.sites[site_id]
    parties = [{**{k: v for k, v in p.items() if k != "exit_slot"}, "walk_sec": site["walk_sec"][p["origin"]]}
               for unit in board.placed[slot, site_id] for p in unit]
    return {"zone": site["zone_id"], "candidate_id": site_id, "cutoff_lead_seconds": site.get("cutoff_lead_seconds", 0),
            "capacity": planner.capacity[slot][site_id], "parties": parties, **count_cars(parties, settings["pool_success"], max_seats),
            **{k: site[k] for k in COPIED}, **{k: site[k] for k in OPTIONAL if k in site}}


def _check_balance(fresh: list, rows: list[dict], review: list, later: list) -> None:
    """들어온 일행이 배치·미수용·재동의·범위 밖 가운데 정확히 한 곳에 있어야 한다."""
    asked = sorted(p["id"] for units in fresh for unit in units for p in unit)
    ended = [p["id"] for row in rows for s in row["selected"] for p in s["parties"]]
    ended += rows[-1]["unplaced"] + [p["id"] for p in review] + [p["id"] for unit in later for p in unit]
    if sorted(ended) != asked:
        raise PlanningError("UNBALANCED")
