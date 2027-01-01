"""격자별 일행을 승차 지점에 나누고 지점마다 필요한 차량 수를 정한다. 넘겨받은 값만 계산한다.

일행은 쪼개지 않고, 이미 약속한 승차 지점을 묻지 않고 바꾸지 않는다. 자리가 없는 일행은 다음 구간으로 한 번 넘긴다.
"""
from collections.abc import Collection, Mapping
from math import floor

from planning.contract import (CALL_SOURCES, SLOT_COUNT, SLOT_SECONDS, WAITING_PER_CAR, PlanningError, check_document, fingerprint, group_units,
                               is_count, parse, shift, slot_starts)
from planning.spatial.curb import generate, is_permitted
from planning.spatial.placement import Group, Rooms, place
from planning.spatial.site_map import place_key

# 아래 두 값은 시연 기준이며 현장에서 잰 값이 아니다
CROWD_PER_TURN = 650  # 같은 출구로 이만큼 나올 때마다 처리 대수를 하나 줄인다
OPENING_COST_SECONDS = 180  # 지점을 하나 더 열 때 더하는 비용. 걷는 시간과 같은 단위다
CARRY_COST_SECONDS = 10_000  # 제때 탈 자리가 있으면 다음 구간으로 넘기지 않는다
SAME_QUESTION_SECONDS = 120  # 이미 물은 대체 지점을 이만큼 가깝다고 본다. 조금 나은 곳이 생길 때마다 다시 묻지 않는다
# 약속한 일행 → 약속이 막혀 대체 지점을 물을 일행 → 기다리는 호출 → 예측. 뒤의 일행은 앞의 일행을 내보내지 못한다
PROMISED, ASKED, CALLED, EXPECTED = range(4)
COPIED = ("passenger_point", "driver_point", "approach", "side", "policy_revision")
OPTIONAL = ("dispatch_zone_id", "heading")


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
        self.settings, self.sites, self.now = settings, {s["candidate_id"]: s for s in sites}, context["issued_at"]
        self.open: list[dict[str, dict]] = []
        self.capacity: list[dict[str, int]] = []
        for slot, start in enumerate(slot_starts(context)):
            crowd = {r["origin"]: r["exits"] for r in rows if r["slot"] == slot}
            found = {k: s for k, s in self.sites.items() if self._is_open(s, slot, start, closed)}
            self.open.append(found)
            self.capacity.append({k: self._capacity(s, slot, crowd) for k, s in found.items()})
        limits = geo["lane_limits"] if "lane_limits" in geo else {"AB": settings["shared_limit"]}
        self.rooms = Rooms({(n, k): c for n, found in enumerate(self.capacity) for k, c in found.items()},
                           {k: s["lane"] for k, s in self.sites.items()}, limits)

    def _is_open(self, site: dict, slot: int, start: str, closed: Collection[str]) -> bool:
        """통제는 지금부터 본다. 구간 전에 풀릴 예정이어도 지금 막힌 곳으로 차를 보내지 않는다. 종료하는 기준과 같아야 한다."""
        begin, end = parse(start), parse(shift(start, SLOT_SECONDS))
        return (not site["closed"] and not {site["candidate_id"], site["zone_id"], site.get("dispatch_zone_id")} & set(closed)
                and _bays(site, slot) > 0 and is_permitted(site) and (site.get("policy_revision") or 0) > 0
                and parse(site["valid_from"]) <= begin and (site["valid_to"] is None or end <= parse(site["valid_to"]))
                and not any((a is None or parse(a) < end) and (b is None or parse(b) > parse(self.now)) for a, b in site.get("blocked_windows", [])))

    def _capacity(self, site: dict, slot: int, crowd: Mapping[str, int]) -> int:
        turns = SLOT_SECONDS // max(self.settings["turn_sec"], site["turn_sec"])
        cars = min(self.settings["bays"], _bays(site, slot)) * turns - crowd.get(site["access_origin"], 0) // CROWD_PER_TURN
        return max(0, min(cars, site["waiting_space_people"] // WAITING_PER_CAR))

    def _delay(self, unit: list[dict], walk: int) -> int:
        """격자를 떠난 구간보다 몇 구간 늦게 승차 지점에 닿는지. 구간 한가운데에 떠난다고 본다. 호출한 승객은 승차 시각으로 온다."""
        if not self.settings.get("is_walk_aligned") or unit[0]["source"] in CALL_SOURCES:
            return 0
        return (SLOT_SECONDS // 2 + walk) // SLOT_SECONDS

    def options(self, unit: list[dict], *, is_released: bool = False) -> dict[tuple[int, str], int]:
        """{(승차 구간, 지점): 걷는 시간의 합}. 계산 범위를 넘어 닿는 지점의 구간은 SLOT_COUNT 이상이다."""
        found = {}
        for k, site in self.sites.items():
            if not is_released and any(p["hold"] not in (None, k) for p in unit):
                continue
            walks = [site["walk_sec"].get(p["origin"]) for p in unit]
            if any(w is None or not 0 <= w <= self.settings["walk_limit_s"] for w in walks):
                continue
            at = unit[0]["exit_slot"] + self._delay(unit, max(walks))
            if k in self.open[min(at, SLOT_COUNT - 1)]:  # 범위 뒤라도 지금 못 쓰는 지점으로는 셈하지 않는다
                found[at, k] = sum(walks)
        return found


def _arrange(planner: _Planner, units: list[list[dict]], asked: Mapping[str, str]) -> tuple[dict, dict, set]:
    """({일행: 자리}, {약속이 막힌 일행: 물어볼 자리 또는 None}, 계산 범위 뒤에 닿는 일행). 일행은 첫 팀의 ID로 가리킨다.

    모든 구간을 한 번에 푼다. 구간마다 따로 풀면 앞 구간에서 걸어 넘어온 예측 일행이 뒤 구간의 약속을 밀어낸다.
    """
    later, work = set(), []
    for unit in units:
        name, options = unit[0]["id"], planner.options(unit)
        inside = {n: c for n, c in options.items() if n[0] < SLOT_COUNT}
        if options and not inside:  # 어느 지점이든 계산 범위 뒤에야 닿는다. 자리가 모자란 것과 다르다
            later.add(name)
            continue
        rank = PROMISED if unit[0]["hold"] else EXPECTED + unit[0]["exit_slot"] if unit[0]["source"] == "ESTIMATE" else CALLED
        if rank != PROMISED:  # 자리가 없으면 다음 구간에 한 번 더 찾는다
            for (at, k), cost in options.items():
                for n in range(at + 1, min(unit[0]["exit_slot"] + 2, SLOT_COUNT)):
                    if k in planner.open[n]:
                        inside.setdefault((n, k), cost + CARRY_COST_SECONDS)
        work.append((name, rank, inside))
    kept = _assign(planner, [w for w in work if w[1] == PROMISED])
    broken = {name for name, rank, _ in work if rank == PROMISED and name not in kept}
    work = [w for w in work if w[0] not in broken]
    for unit in (u for u in units if u[0]["id"] in broken):
        work.append((unit[0]["id"], ASKED, {
            (at, k): cost - SAME_QUESTION_SECONDS * (k == asked.get(unit[0]["id"])) for (at, k), cost in planner.options(unit, is_released=True).items()
            if k != unit[0]["hold"] and at < SLOT_COUNT}))
    placed = _assign(planner, work)
    return {k: n for k, n in placed.items() if k not in broken}, {k: placed.get(k) for k in broken}, later


def _assign(planner: _Planner, work: list[tuple[str, int, dict]]) -> dict[str, tuple[int, str]]:
    same: dict[tuple, list[str]] = {}
    for name, rank, options in work:
        same.setdefault((rank, tuple(sorted(options.items()))), []).append(name)
    groups = [Group(key, len(names), key[0], dict(key[1])) for key, names in same.items()]
    found = {}
    for key, counts in place(groups, planner.rooms, OPENING_COST_SECONDS).items():
        nodes = [n for n, _ in sorted(key[1], key=lambda o: (o[0][0], o[1], o[0][1])) for _ in range(counts[n])]
        found |= dict(zip(sorted(same[key]), nodes))
    return found


def _bays(site: Mapping, slot: int) -> int:
    return site["bays_by_slot"][slot] if "bays_by_slot" in site else site["bays"]


def _read_units(rows: list[dict], origins: list[str], starts: list[str], max_seats: int) -> list[list[dict]]:
    """차량 단위로 묶은 일행. 격자·구간이 빠지거나 겹치면 받지 않는다."""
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
                if p["source"] in CALL_SOURCES and p.get("slot", slot) != slot:  # 약속한 시각과 다른 구간의 차를 줄이면 안 된다
                    raise PlanningError("PARTY_SLOT")
                seen.add(p["id"])
                parties.append({**p, "origin": row["origin"], "exit_slot": slot})
        units = group_units(parties, max_seats)
        for unit in units:
            if pool_id := unit[0].get("pool_id"):
                if pool_id in pools:
                    raise PlanningError("DUPLICATE_POOL")
                pools.add(pool_id)
        found += units
    return found


def build_zones(forecast: dict, settings: Mapping, geo: dict, closed: Collection[str] = (), previous: Mapping[str, int] | None = None, *,
                generated: list[dict] | None = None, asked: Mapping[str, str] | None = None) -> dict:
    """forecast 문서와 지도로 zones 문서를 만든다. previous = {도로 구간: 지금 쓰는 지점의 거리}, asked = {호출: 이미 물은 대체 지점}.

    settings의 is_walk_aligned를 켜면 걸어서 다음 구간에 닿는 예측 일행을 그 구간의 수요로 센다.
    generated는 curb.generate의 결과다. 주지 않으면 여기서 만든다.
    """
    context = dict(check_document(forecast, "forecast"))
    if geo["map_version"] != context["map_version"]:
        raise PlanningError("MAP")
    if not 0 <= settings["pool_success"] <= 1:
        raise PlanningError("POOL_SUCCESS")
    context["generation"] = max(context["generation"], settings.get("generation", 1))
    context["control_version"] = settings.get("control_version", context["control_version"])
    generated = generate(forecast, geo, previous) if generated is None else generated
    sites = geo["candidates"] + generated
    if len({s["candidate_id"] for s in sites}) != len(sites) or not all(s["candidate_id"] for s in sites):
        raise PlanningError("DUPLICATE_CANDIDATE")
    max_seats = settings["max_pool_seats"]
    context["plan_id"] = "p-" + fingerprint([context, geo, sorted(closed), dict(settings), generated, asked or {}, forecast["rows"]])

    starts = slot_starts(context)
    units = _read_units(forecast["rows"], context["origins"], starts, max_seats)
    planner = _Planner(context, settings, geo, sites, closed, forecast["rows"])
    closed = sorted({*closed, *(s["candidate_id"] for s in sites if s["closed"])})
    placed, questions, later = _arrange(planner, units, asked or {})
    order = sorted(units, key=lambda u: (not u[0]["hold"], u[0]["source"] == "ESTIMATE", u[0]["id"]))
    parties = {(slot, k): [p for u in order if placed.get(u[0]["id"]) == (slot, k) for p in u] for slot in range(SLOT_COUNT) for k in planner.open[slot]}
    review = [q for u in order if u[0]["id"] in questions for q in _ask_again(planner, u, questions[u[0]["id"]], context, closed)]
    waiting = [u for u in order if u[0]["id"] not in {*questions, *later}]
    unplaced = [[p["id"] for u in waiting if u[0]["exit_slot"] <= slot and _is_left(planner, u, placed.get(u[0]["id"]), slot) for p in u]
                for slot in range(SLOT_COUNT)]
    rows = [{"start": start, "selected": [_view(planner, slot, k, parties[slot, k], settings, max_seats) for k in planner.open[slot] if parties[slot, k]],
             "unplaced": unplaced[slot], "capacity": planner.capacity[slot]} for slot, start in enumerate(starts)]
    doc = {"context": context, "stage": "zones", "closed": closed, "rows": rows, "review": review,
           "road_controls": {s["road_id"]: {"blocked_m": s["blocked_m"], "half": s["bays"] * s["bay_m"] / 2} for s in geo.get("curbs", [])},
           "generated": generated}
    if settings.get("is_walk_aligned"):
        doc["later"] = [p["id"] for u in order if u[0]["id"] in later for p in u]
    _check_balance(units, rows, review, doc.get("later", []))
    return doc


def _is_left(planner: _Planner, unit: list[dict], node: tuple[int, str] | None, slot: int) -> bool:
    """이 구간이 끝났을 때 자리를 못 얻은 채 남아 있는지. 걸어오느라 다음 구간에 타는 일행은 남은 것이 아니다."""
    return node is None or node[0] > slot and node not in planner.options(unit)


def _ask_again(planner: _Planner, unit: list[dict], node: tuple[int, str] | None, context: dict, closed: list[str]) -> list[dict]:
    """약속한 지점에 태울 수 없는 일행에게 물을 내용. 대체 지점의 자리는 답을 받을 때까지 비워 둔다."""
    alternative = node and node[1]
    return [{**{k: v for k, v in p.items() if k != "exit_slot"}, "state": "RECONSENT_REQUIRED", "alternative": alternative, "version": p["version"],
             "alternative_key": place_key(planner.sites[alternative]) if alternative else None,
             "reason": "REVIEW" if alternative else "NO_ALTERNATIVE", "control_version": context["control_version"],
             "generation": context["generation"], "closed": closed} for p in unit]


def _view(planner: _Planner, slot: int, site_id: str, placed: list[dict], settings: Mapping, max_seats: int) -> dict:
    site = planner.sites[site_id]
    parties = [{**{k: v for k, v in p.items() if k != "exit_slot"}, "walk_sec": site["walk_sec"][p["origin"]]} for p in placed]
    return {"zone": site["zone_id"], "candidate_id": site_id, "cutoff_lead_seconds": site.get("cutoff_lead_seconds", 0),
            "capacity": planner.capacity[slot][site_id], "parties": parties, **count_cars(parties, settings["pool_success"], max_seats),
            **{k: site[k] for k in COPIED}, **{k: site[k] for k in OPTIONAL if k in site}}


def _check_balance(units: list, rows: list[dict], review: list, later: list) -> None:
    """들어온 일행이 배치·미수용·재동의·범위 밖 가운데 정확히 한 곳에 있어야 한다."""
    ended = [p["id"] for row in rows for s in row["selected"] for p in s["parties"]] + rows[-1]["unplaced"] + [p["id"] for p in review] + later
    if sorted(ended) != sorted(p["id"] for unit in units for p in unit):
        raise PlanningError("UNBALANCED")
