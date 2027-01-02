"""격자별 일행을 승차 지점에 나누고 지점마다 필요한 차량 수를 정한다. 넘겨받은 값만 계산한다.

일행은 쪼개지 않고, 이미 약속한 승차 지점을 묻지 않고 바꾸지 않는다. 자리가 없는 일행은 다음 구간으로 한 번 넘긴다.
"""
from collections.abc import Collection, Mapping
from math import floor

from planning.contract import CALL_SOURCES, SLOT_COUNT, SLOT_SECONDS, WAITING_PER_CAR, PlanningError, check_document, fingerprint, group_units, is_count, parse, shift, slot_starts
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
HIDDEN = ("exit_slot", "walks")  # 계산에만 쓰고 문서에 싣지 않는다


def count_cars(parties: list[dict], pool_success: float, max_seats: int) -> dict:
    """목표 = 팀 수 − 확정된 묶음 − 내림(서로 겹치지 않는 가상 쌍 × 성사율)."""
    confirmed = len(parties) - len(group_units(parties, max_seats))
    possible = len(pair_up([p for p in parties if p.get("pool") and p["source"] == "ESTIMATE"], max_seats))
    savings = confirmed + floor(possible * pool_success)
    return {"teams": len(parties), "confirmed_pairs": confirmed, "candidate_pairs": possible, "pair_savings": savings,
            "target_cars": len(parties) - savings, "solo_cars": len(parties)}


def pair_up(parties: list[dict], max_seats: int) -> list[list[dict]]:
    """함께 탈 수 있는 두 팀씩의 묶음. 가장 큰 팀에 가장 작은 팀을 붙일 때 묶음이 가장 많다."""
    left, pairs = sorted(parties, key=lambda p: p["size"]), []
    while len(left) > 1:
        largest = left.pop()
        if largest["size"] + left[0]["size"] <= max_seats:
            pairs.append([largest, left.pop(0)])
    return pairs


def count_capacity(settings: Mapping, bays: int, turn_seconds: int, crowd: int, waiting_people: int) -> int:
    """한 구간에 처리할 수 있는 차량 수. crowd는 같은 출구로 나오는 사람 수다."""
    cars = min(settings["bays"], bays) * (SLOT_SECONDS // max(settings["turn_sec"], turn_seconds)) - crowd // CROWD_PER_TURN
    return max(0, min(cars, waiting_people // WAITING_PER_CAR))


class _Planner:
    def __init__(self, context: dict, settings: Mapping, geo: Mapping, sites: list[dict], closed: Collection[str], rows: list[dict],
                 fixed: Collection[str]):
        self.fixed = fixed  # 지점이 많아 추릴 때도 빼지 않는다
        self.settings, self.sites, self.now = settings, {s["candidate_id"]: s for s in sites}, context["issued_at"]
        self.open: list[dict[str, dict]] = []
        self.capacity: list[dict[str, int]] = []
        self.crowd: list[dict[str, int]] = []
        for slot, start in enumerate(slot_starts(context)):
            crowd = {r["origin"]: r["exits"] for r in rows if r["slot"] == slot}
            found = {k: s for k, s in self.sites.items() if self._is_open(s, slot, start, closed)}
            self.open.append(found)
            self.crowd.append({k: crowd.get(s["access_origin"], 0) for k, s in found.items()})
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
        return count_capacity(self.settings, _bays(site, slot), site["turn_sec"], crowd.get(site["access_origin"], 0), site["waiting_space_people"])

    def _delay(self, unit: list[dict], walk: int) -> int:
        """격자를 떠난 구간보다 몇 구간 늦게 승차 지점에 닿는지. 구간 한가운데에 떠난다고 본다. 호출한 승객은 승차 시각으로 온다."""
        if not self.settings.get("is_walk_aligned") or unit[0]["source"] in CALL_SOURCES:
            return 0
        return (SLOT_SECONDS // 2 + walk) // SLOT_SECONDS

    def reach(self, unit: list[dict], *, is_released: bool = False) -> dict[str, tuple[int, int]]:
        """{지점: (닿는 구간, 걷는 시간의 합)}. 지점이 열려 있는지는 보지 않는다.

        이미 약속한 지점은 걷는 시간으로 다시 거르지 않는다. 승객이 희망 구역을 정했으면 묻지 않고 다른 구역에 넣지 않는다.
        """
        found = {}
        for k, site in self.sites.items():
            is_promised = not is_released and all(p["hold"] == k and not p.get("is_hold_moved") for p in unit)
            walks = [_walk(site, p) for p in unit]
            if is_promised:
                walks = [w or 0 for w in walks]
            elif (not is_released and any(p["hold"] or p.get("only_zone") not in (None, site.get("dispatch_zone_id")) for p in unit)
                  or any(w is None or not 0 <= w <= _walk_limit(self.settings, p) for w, p in zip(walks, unit, strict=True))):
                continue
            found[k] = unit[0]["exit_slot"] + self._delay(unit, max(walks)), sum(walks)
        return found

    def nodes(self, unit: list[dict], *, is_released: bool = False, can_wait: bool = False) -> dict[tuple[int, str], int]:
        """{(승차 구간, 지점): 비용}. can_wait이면 제때 자리가 없을 때 다음 구간에서 한 번 더 찾는다. 호출이 기다리는 마감은 넘기지 않는다."""
        last = min(p.get("last_slot", SLOT_COUNT - 1) for p in unit)
        found = {}
        for k, (at, cost) in self.reach(unit, is_released=is_released).items():
            until = max(at, unit[0]["exit_slot"] + 1) if can_wait else at
            for n in range(at, min(until, last, SLOT_COUNT - 1) + 1):
                if k in self.open[n]:
                    found[n, k] = cost + CARRY_COST_SECONDS * (n > at)
        return found

    def is_out_of_range(self, unit: list[dict]) -> bool:
        """쓸 수 있는 지점이 있지만 모두 계산 범위 뒤에야 닿는지. 자리가 모자란 것과 다르다."""
        return any(at >= SLOT_COUNT and k in self.open[-1] for k, (at, _) in self.reach(unit).items())


def _arrange(planner: _Planner, units: list[list[dict]], asked: Mapping[str, str]) -> tuple[dict, dict, set]:
    """({일행: 자리}, {약속이 막힌 일행: 물어볼 자리 또는 None}, 계산 범위 뒤에 닿는 일행). 일행은 첫 팀의 ID로 가리킨다.

    모든 구간을 한 번에 푼다. 구간마다 따로 풀면 앞 구간에서 걸어 넘어온 예측 일행이 뒤 구간의 약속을 밀어낸다.
    """
    later, work = set(), []
    for unit in units:
        rank = PROMISED if unit[0]["hold"] else EXPECTED + unit[0]["exit_slot"] if unit[0]["source"] == "ESTIMATE" else CALLED
        nodes = planner.nodes(unit, can_wait=rank != PROMISED)
        if not nodes and rank != PROMISED and planner.is_out_of_range(unit):
            later.add(unit[0]["id"])
        else:
            work.append((unit[0]["id"], rank, nodes))
    kept = _assign(planner, [w for w in work if w[1] == PROMISED])
    broken = {name for name, rank, _ in work if rank == PROMISED and name not in kept}
    work = [w for w in work if w[0] not in broken]
    for unit in (u for u in units if u[0]["id"] in broken):
        is_moved = any(p.get("is_hold_moved") for p in unit)  # 자리가 바뀐 같은 지점도 다시 물어볼 수 있다
        work.append((unit[0]["id"], ASKED, {
            n: cost - SAME_QUESTION_SECONDS * (n[1] == asked.get(unit[0]["id"])) for n, cost in planner.nodes(unit, is_released=True).items()
            if is_moved or n[1] != unit[0]["hold"]}))
    placed = _assign(planner, work)
    return {k: n for k, n in placed.items() if k not in broken}, {k: placed.get(k) for k in broken}, later


def _assign(planner: _Planner, work: list[tuple[str, int, dict]]) -> dict[str, tuple[int, str]]:
    same: dict[tuple, list[str]] = {}
    for name, rank, options in work:
        same.setdefault((rank, tuple(sorted(options.items()))), []).append(name)
    groups = [Group(i, len(names), rank, dict(options)) for i, ((rank, options), names) in enumerate(same.items())]
    placed, found = place(groups, planner.rooms, OPENING_COST_SECONDS, planner.fixed), {}
    for i, ((_, options), names) in enumerate(same.items()):
        nodes = [n for n, _ in sorted(options, key=lambda o: (o[0][0], o[1], o[0][1])) for _ in range(placed[i][n])]
        found |= dict(zip(sorted(names), nodes, strict=False))
    return found


def _walk(site: Mapping, party: Mapping) -> int | None:
    return party["walks"].get(site["candidate_id"]) if "walks" in party else site["walk_sec"].get(party["origin"])


def _walk_limit(settings: Mapping, party: Mapping) -> int:
    own = party.get("walk_limit_s")
    return settings["walk_limit_s"] if own is None else min(own, settings["walk_limit_s"])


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
            if not is_count(row.get("exits")):
                raise PlanningError("EXITS")
            for p in row["parties"]:
                if p["id"] in seen or type(p["size"]) is not int or not 1 <= p["size"] <= 4:
                    raise PlanningError("PARTY")
                if p["source"] not in (*CALL_SOURCES, "ESTIMATE") or p["source"] == "ESTIMATE" and p.get("hold"):  # 예측 일행은 약속이 없다
                    raise PlanningError("PARTY")
                if p["source"] in CALL_SOURCES and p.get("slot") != slot:  # 약속한 시각과 다른 구간의 차를 줄이거나 통제를 보면 안 된다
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
                generated: list[dict] | None = None, asked: Mapping[str, str] | None = None, accepted: Collection[str] = ()) -> dict:
    """forecast 문서와 지도로 zones 문서를 만든다. previous = {도로 구간: 지금 쓰는 지점의 거리}, asked = {호출: 이미 물은 대체 지점},
    accepted = 추천을 수락한 기사가 가는 지점.

    settings의 is_walk_aligned를 켜면 걸어서 다음 구간에 닿는 예측 일행을 그 구간의 수요로 센다.
    generated는 curb.generate의 결과다. 주지 않으면 여기서 만든다.
    """
    context = dict(check_document(forecast, "forecast"))
    if geo["map_version"] != context["map_version"]:
        raise PlanningError("MAP")
    if not 0 <= settings["pool_success"] <= 1:
        raise PlanningError("POOL_SUCCESS")
    generated = generate(forecast, geo, previous) if generated is None else generated
    sites = geo["candidates"] + generated
    if len({s["candidate_id"] for s in sites}) != len(sites) or not all(s["candidate_id"] for s in sites):
        raise PlanningError("DUPLICATE_CANDIDATE")
    max_seats = settings["max_pool_seats"]
    context["plan_id"] = "p-" + fingerprint([context, geo, sorted(closed), dict(settings), generated, asked or {}, sorted(accepted), forecast["rows"]])

    starts = slot_starts(context)
    units = _read_units(forecast["rows"], context["origins"], starts, max_seats)
    fixed = {*accepted, *(asked or {}).values(), *(p["hold"] for u in units for p in u if p.get("hold"))}
    planner = _Planner(context, settings, geo, sites, closed, forecast["rows"], fixed)
    # 닫힌 지점의 이름이 열린 지점의 표시 구역이나 배차 구역과 같으면 적지 않는다. 받는 쪽이 구역 전체가 막힌 것으로 읽는다
    open_zones = {s.get(k) for s in sites if not s["closed"] for k in ("zone_id", "dispatch_zone_id")}
    closed = sorted({*closed, *({s["candidate_id"] for s in sites if s["closed"]} - open_zones)})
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
    return node is None or node[0] > slot and planner.reach(unit)[node[1]][0] != node[0]


def _ask_again(planner: _Planner, unit: list[dict], node: tuple[int, str] | None, context: dict, closed: list[str]) -> list[dict]:
    """약속한 지점에 태울 수 없는 일행에게 물을 내용. 대체 지점의 자리는 답을 받을 때까지 비워 둔다."""
    alternative = node and node[1]
    return [{**{k: v for k, v in p.items() if k not in HIDDEN}, "state": "RECONSENT_REQUIRED", "alternative": alternative, "version": p["version"],
             "alternative_key": place_key(planner.sites[alternative]) if alternative else None,
             "reason": "REVIEW" if alternative else "NO_ALTERNATIVE", "control_version": context["control_version"],
             "generation": context["generation"], "closed": closed} for p in unit]


def _view(planner: _Planner, slot: int, site_id: str, placed: list[dict], settings: Mapping, max_seats: int) -> dict:
    site = planner.sites[site_id]
    parties = [{**{k: v for k, v in p.items() if k not in HIDDEN}, "walk_sec": _walk(site, p)} for p in placed]
    return {"zone": site["zone_id"], "candidate_id": site_id, "cutoff_lead_seconds": site.get("cutoff_lead_seconds", 0),
            "capacity": planner.capacity[slot][site_id], "parties": parties, **count_cars(parties, settings["pool_success"], max_seats),
            "max_pool_seats": max_seats, "crowd": planner.crowd[slot][site_id], **{k: site[k] for k in COPIED}, **{k: site[k] for k in OPTIONAL if k in site}}


def refit(doc: dict, gone: Collection[str], capacity: Mapping[tuple[int, str], int], settings: Mapping) -> dict:
    """계산한 뒤 떠난 일행(gone)을 빼고, 줄어든 capacity = {(구간, 지점): 대수}에 맞춘 문서. 넘치는 일행은 약속이 없는 쪽부터 미수용으로 적는다.

    자리를 다시 나누지는 않는다. 남은 차이는 다음 계획이 푼다.
    """
    rows, left = [], []
    for slot, row in enumerate(doc["rows"]):
        selected = []
        for site in row["selected"]:
            units = group_units([p for p in site["parties"] if p["id"] not in gone], settings["max_pool_seats"])
            limit = min(site["capacity"], capacity.get((slot, site["candidate_id"]), site["capacity"]))
            while units and (cars := count_cars([p for u in units for p in u], settings["pool_success"], settings["max_pool_seats"]))["target_cars"] > limit:
                left += [p["id"] for p in units.pop()]
            if units:
                selected.append({**site, "capacity": limit, "parties": [p for u in units for p in u], **cars})
        rows.append({**row, "selected": selected, "unplaced": [i for i in row["unplaced"] if i not in gone] + left})
    return {**doc, "rows": rows, "review": [p for p in doc["review"] if p["id"] not in gone], "later": [i for i in doc.get("later", []) if i not in gone]}


def _check_balance(units: list, rows: list[dict], review: list, later: list) -> None:
    """들어온 일행이 배치·미수용·재동의·범위 밖 가운데 정확히 한 곳에 있어야 한다."""
    ended = [p["id"] for row in rows for s in row["selected"] for p in s["parties"]] + rows[-1]["unplaced"] + [p["id"] for p in review] + later
    if sorted(ended) != sorted(p["id"] for unit in units for p in unit):
        raise PlanningError("UNBALANCED")
