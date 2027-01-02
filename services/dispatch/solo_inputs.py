"""즉시 단독·일행 전용 호출 한 건의 후보 입력을 모은다. 읽기와 검증만 하며 후보와 칸을 고르거나 저장하지 않는다.

공급자(부르는 쪽이 주입한다. None이면 그 원천이 없는 것이다)
  walks(출발지, [{pickup_point_id, lat, lng}]) -> [{pickup_point_id, status: OK|NO_ROUTE, walk_seconds, source: ROUTE|ESTIMATE}]
  legs([{from, to, origin, destination}], 출발 시각) -> planning.build_costs의 answers
  cost_version() -> 지금 믿을 수 있는 비용 버전

outcome은 READY, EMPTY(확인해 보니 가능한 곳이 없음), HELD(근거가 모자람), EXCLUDED(대상 아님), CHANGED(그사이 바뀜)다.
EMPTY만 후보 없음으로 볼 수 있다.
"""
import math
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from boarding.guide import WALK_METERS_PER_SECOND
from core.http import utc_z
from dispatch import party_flow, planning, quoting, rules
from dispatch import repository as repo
from dispatch.match_state import free_spans

SEARCH_WALK_SECONDS = 300  # 시연에서 승객이 구역을 고르지 않았을 때만 쓰는 탐색 범위. 호출의 도보 한도가 아니다
SECOND = timedelta(seconds=1)
VIA = "VIA"


class _Stop(Exception):
    def __init__(self, outcome: str, reason: str):
        self.outcome, self.reason = outcome, reason


def _held(reason: str) -> _Stop:
    return _Stop("HELD", reason)


async def collect(conn: AsyncConnection, call_id: str, *, area: dict | None, walks, legs, cost_version, demo: bool = False) -> dict:
    """area = {zone_ids: 행사장 범위로 확인한 구역 ID 목록(희망 구역 포함), until: 조회 끝}. conn은 트랜잭션 밖이어야 한다. 지도는 잠금 없이 기다린다.

    demo가 True일 때만 도보 응답이 없는 지점을 직선거리로 추정하고 SEARCH_WALK_SECONDS로 좁힌다.
    """
    try:
        return await _collect(conn, call_id, area, walks, legs, cost_version, demo is True)
    except _Stop as stop:
        return {"outcome": stop.outcome, "reason": stop.reason, "call_id": call_id}


async def _collect(conn, call_id, area, walks, legs, cost_version, demo) -> dict:
    before = await _read(conn, call_id, area)
    _check(before, area)
    spaces = _spaces(before, area["until"])
    walked = await _walks(walks, before, [s["zone"] for s in spaces if _windows(before, s, 0)], demo)
    reachable = _reachable(before, spaces, walked, demo)
    queries, answers, current = [], [], None
    if reachable:
        _, queries = _queries(before, reachable)
        answers, current = await _legs(legs, cost_version, queries, before["now"])

    after = await _read(conn, call_id, area)
    _check(after, area)
    if {**before, "now": None} != {**after, "now": None}:
        raise _Stop("CHANGED", "BASIS_CHANGED")
    spaces = _spaces(after, area["until"])
    reachable = _reachable(after, spaces, walked, demo)
    reason = None
    # 걸어서도 차로도 갈 수 없다고 확인한 지점은 정리가 끝나도 달라지지 않는다
    settled = {point for point, walk in walked.items() if _is_unwalkable(after, walk, demo)}
    costs, via = {"dropoff_ids": {}, "route_costs": [], "route_cost_version": None, "valid_until": None, "route_legs": []}, {}
    if reachable:
        ids, pairs = _queries(after, reachable)
        via = via_of(pairs)
        costs = _costs([(q["from"], q["to"]) for q in pairs], answers, ids, after["now"], current)
        routed = _routed(costs, ids, **via)
        settled |= {p["pickup_point_id"] for p in reachable} - routed
        reachable = [p for p in reachable if p["pickup_point_id"] in routed]
        reason = None if reachable else "NO_ROUTE"
    else:
        reason = "UNREACHABLE" if any(_windows(after, s, 0) for s in spaces) else "NO_OPEN_SPACE"
    if not reachable and any(b["pending"] for s in spaces if s["zone"]["pickup_point_id"] not in settled for b in s["bays"]):
        raise _held("CLEANUP_PENDING")

    call = after["call"]
    rep = next(p for p in after["people"] if p["role"] == "REPRESENTATIVE")
    party = {"party": {"stops": _stops(after)}} if after["route"] else {}
    return {"outcome": "READY" if reachable else "EMPTY", "reason": reason, "call_id": call_id,
            "expected": [call["version"], call["route_version"], call["dispatch_generation"]], "now": utc_z(after["now"]),
            "requested_at": utc_z(call["requested_at"]), "ready_at": utc_z(call["ready_at"]), "wait_limit_at": utc_z(call["wait_limit_at"]),
            "party_id": call["party_id"], "rep_id": rep["participant_id"], "headcount": call["headcount"], "taxi_type": call["taxi_type"],
            "preferred_zone_id": call["preferred_zone_id"], "pickups": reachable, **costs, **party, **via}


async def _read(conn: AsyncConnection, call_id: str, area: dict | None) -> dict:
    """한 시점의 스냅샷. 잠그지 않는다."""
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read read only")
        now = await repo.clock(conn)
        call = await repo.row(
            conn, "select c.status, c.mode, c.version, c.dispatch_generation, c.dispatch_job_id, c.scheduled_at, c.requested_at, c.wait_limit_at,"
            " c.via::text as via, st_y(c.via::geometry) as via_lat, st_x(c.via::geometry) as via_lng, c.payment_type,"
            " st_y(c.origin::geometry) as lat, st_x(c.origin::geometry) as lng, c.party_id, p.party_status,"
            " p.mode as party_mode, p.route_version, k.ready_at, k.headcount, k.taxi_type, k.zone_id as preferred_zone_id"
            " from calls c join parties p using (party_id) left join call_conditions k using (call_id) where c.call_id = %s", call_id)
        if not call:
            raise _Stop("EXCLUDED", "NOT_FOUND")
        people = await repo.rows(
            conn, "select participant_id, role, st_y(dropoff::geometry) as lat, st_x(dropoff::geometry) as lng, dropoff::text as dropoff"
            " from party_members where party_id = %s and invite_status = 'ACCEPTED' order by participant_id", call["party_id"])
        route = await party_flow.load_route(conn, call_id) if call["mode"] == "PARTY_ONLY" else None
        proposal = await repo.row(conn, "select 1 as found from offer_parties join proposals using (proposal_id)"
                                        " where call_id = %s and status = any(%s) limit 1", call_id, [*repo.ACTIVE, "HELD"])
        preferred, approved = call["preferred_zone_id"], _zone_ids(area)
        targets = sorted(set(approved))
        if preferred:
            targets = [preferred] if preferred in approved else []
        until = _until(area) or now
        zones = await repo.rows(
            conn, "select z.zone_id, z.status, st_y(z.location::geometry) as lat, st_x(z.location::geometry) as lng,"
            " st_distance(z.location, c.origin) as meters, d.pickup_point_id, d.revision, d.stop_seconds, d.cutoff_lead_seconds"
            " from zones z join calls c on c.call_id = %s left join dispatch_pickup_policy d on d.zone_id = z.zone_id"
            " where z.zone_id = any(%s) order by z.zone_id", call_id, targets)
        spaces = await load_spaces(conn, targets, now, until)
    return {"now": now, "call": call, "people": people, "route": route, "has_proposal": bool(proposal), "targets": targets, "zones": zones, **spaces}


async def load_spaces(conn: AsyncConnection, zone_ids: list[str], now: datetime, until: datetime) -> dict:
    """구역들의 칸과, 그 칸을 [now, until)에 막는 통제·예약. 동승 공급(pool_sources)도 쓴다."""
    bays = await repo.rows(conn, "select bay_id, zone_id, status from bays where zone_id = any(%s) order by bay_id", zone_ids)
    controls = await repo.rows(
        conn, "select zone_id, starts_at, ends_at from zone_controls where zone_id = any(%s) and status <> all(%s)"
        " and (ends_at is null or ends_at > %s) and starts_at < %s order by starts_at, control_id",
        zone_ids, list(repo.CONTROL_ENDED), now, until)
    reservations = await repo.rows(
        conn, "select bay_id, status, start_at, end_at, expires_at from reservations where bay_id = any(%s) and status <> 'RELEASED'"
        " and (status = 'OCCUPIED' or end_at > %s and start_at < %s) order by start_at, reservation_id",
        [b["bay_id"] for b in bays], now, until)
    return {"bays": bays, "controls": controls, "reservations": reservations}


def _zone_ids(area) -> list[str]:
    """승인 구역 목록. 모양이 하나라도 틀리면 빈 목록이며 DB에 넘기지 않는다."""
    ids = area.get("zone_ids") if isinstance(area, dict) else None
    return ids if isinstance(ids, list) and all(_is_id(i) for i in ids) else []


def _is_id(value) -> bool:
    if not (isinstance(value, str) and value.strip() and "\x00" not in value):
        return False
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def _until(area) -> datetime | None:
    until = area.get("until") if isinstance(area, dict) else None
    return until if isinstance(until, datetime) and until.tzinfo else None


def _check(snap: dict, area: dict | None) -> None:
    call, people, now = snap["call"], snap["people"], snap["now"]
    if call["mode"] not in ("SOLO", "PARTY_ONLY"):
        raise _Stop("EXCLUDED", "NOT_SOLO")
    if call["scheduled_at"]:
        raise _Stop("EXCLUDED", "RESERVATION")
    if call["status"] != "REQUESTED":
        raise _Stop("EXCLUDED", "NOT_REQUESTED")
    if call["dispatch_job_id"] or snap["has_proposal"]:
        raise _Stop("EXCLUDED", "ALREADY_OWNED")
    if (None in (call["wait_limit_at"], call["ready_at"]) or (call["party_status"], call["party_mode"]) != ("ACTIVE", call["mode"])
            or [p["role"] for p in people].count("REPRESENTATIVE") != 1 or any(not p["dropoff"] for p in people)
            or call["mode"] == "SOLO" and len(people) != 1):
        raise _held("DATA_MISSING")
    if now >= call["wait_limit_at"]:
        raise _Stop("EXCLUDED", "WAIT_EXPIRED")
    if now < call["ready_at"]:
        raise _Stop("EXCLUDED", "NOT_READY")
    if call["taxi_type"] not in (rules.TAXI_TYPE, *(("DELUXE",) if call["mode"] == "SOLO" else ())) or call["headcount"] > quoting.SEATS:
        raise _Stop("EXCLUDED", "UNSUPPORTED_VEHICLE")
    if call["mode"] == "PARTY_ONLY":
        if call["headcount"] != len(people):
            raise _held("HEADCOUNT_MISMATCH")
        if reason := party_flow.confirmed_stops(snap["route"], call["taxi_type"])[1]:
            raise _held(reason)
    if call["taxi_type"] == "DELUXE" and call["payment_type"] != "CARD":
        raise _Stop("EXCLUDED", "UNSUPPORTED_CALL")
    if call["via"] and (call["mode"], call["taxi_type"]) != ("SOLO", rules.TAXI_TYPE):
        raise _held("VIA_UNSUPPORTED")
    until = _until(area)
    if not until or until <= now or not snap["targets"] or len(snap["zones"]) != len(snap["targets"]):
        raise _held("AREA_UNKNOWN")
    if any(z["status"] == "OPEN" and z["pickup_point_id"] is None for z in snap["zones"]):
        raise _held("POLICY_MISSING")


def _spaces(snap: dict, until: datetime) -> list[dict]:
    """지금 쓸 수 있는 구역마다 {zone, blocked, bays: [{bay_id, free: [(첫 초, 끝)], pending}]}."""
    now, spaces = snap["now"], []
    for zone in snap["zones"]:
        controls = [(c["starts_at"], c["ends_at"]) for c in snap["controls"] if c["zone_id"] == zone["zone_id"]]
        if zone["status"] != "OPEN" or any(start <= now and (end is None or end > now) for start, end in controls):
            continue
        bays = []
        for bay in snap["bays"]:
            taken = [r for r in snap["reservations"] if r["bay_id"] == bay["bay_id"]]
            if bay["zone_id"] != zone["zone_id"] or bay["status"] != "OPEN" or any(r["status"] == "OCCUPIED" for r in taken):
                continue
            busy = [(r["start_at"], r["end_at"]) for r in taken] + controls
            # 만료된 확보도 정리 전에는 DB 겹침 제약에 남아 있어 빈 구간으로 보지 않는다
            pending = [(max(now, r["start_at"]), min(until, r["end_at"])) for r in taken
                       if r["status"] == "HELD" and r["expires_at"] <= now and r["end_at"] > now]
            free = [(planning._ceil(a), b.replace(microsecond=0)) for a, b in free_spans(now, until, busy, zone["stop_seconds"])]
            free = [(a, b) for a, b in free if b - a >= timedelta(seconds=zone["stop_seconds"])]
            if free or pending:
                bays.append({"bay_id": bay["bay_id"], "free": free, "pending": pending})
        if bays:
            spaces.append({"zone": zone, "blocked": controls, "bays": bays})
    return spaces


def _windows(snap: dict, space: dict, walk_seconds: int) -> dict[str, list[tuple]]:
    """{칸: 승차를 시작할 수 있는 [시작, 끝)}. 정차가 빈 구간 안에서 끝나야 한다."""
    now, zone = snap["now"], space["zone"]
    earliest = planning._ceil(max(snap["call"]["ready_at"], now + timedelta(seconds=walk_seconds) + rules.HOLD))
    after_lead = (now + timedelta(seconds=zone["cutoff_lead_seconds"])).replace(microsecond=0) + SECOND
    found = {}
    for bay in space["bays"]:
        spans = [(max(a, earliest, after_lead), b - timedelta(seconds=zone["stop_seconds"])) for a, b in bay["free"]]
        if windows := [(low, last + SECOND) for low, last in spans if low <= last and low < snap["call"]["wait_limit_at"]]:
            found[bay["bay_id"]] = windows
    return found


def _spans(spans: list[tuple]) -> list[dict]:
    return [{"from": utc_z(a), "until": b and utc_z(b)} for a, b in spans]


def _reachable(snap: dict, spaces: list[dict], walked: dict[str, tuple], demo: bool) -> list[dict]:
    found = []
    for space in spaces:
        zone = space["zone"]
        walk = walked.get(zone["pickup_point_id"])
        if _is_unwalkable(snap, walk, demo):
            continue
        seconds, source = walk
        if not (windows := _windows(snap, space, seconds)):
            continue
        found.append({**{k: zone[k] for k in ("zone_id", "pickup_point_id", "revision", "stop_seconds", "cutoff_lead_seconds")},
                      "walk_seconds": seconds, "walk_source": source, "blocked": _spans(space["blocked"]),
                      "bays": [{"bay_id": b["bay_id"], "free": _spans(b["free"]), "boarding_windows": _spans(windows.get(b["bay_id"], [])),
                                "cleanup_pending": _spans(b["pending"])} for b in space["bays"]]})
    return found


def _is_unwalkable(snap: dict, walk: tuple[int, str] | None, demo: bool) -> bool:
    return walk is None or demo and not snap["call"]["preferred_zone_id"] and walk[0] > SEARCH_WALK_SECONDS


async def _walks(walks, snap: dict, zones: list[dict], demo: bool) -> dict[str, tuple[int, str] | None]:
    """{지점: (초, 출처)}. 걸어갈 수 없다고 답한 지점은 None."""
    if not zones:
        return {}
    places = [{k: z[k] for k in ("pickup_point_id", "lat", "lng")} for z in zones]
    try:
        rows = await walks({"lat": snap["call"]["lat"], "lng": snap["call"]["lng"]}, places) if walks else []
    except Exception as e:
        raise _held("WALK_FAILED") from e
    if not (isinstance(rows, list) and all(isinstance(r, dict) for r in rows)):
        raise _held("WALK_INVALID")
    found = {}
    for zone in zones:
        point = zone["pickup_point_id"]
        same = [r for r in rows if r.get("pickup_point_id") == point]
        if not same:
            if not demo:
                raise _held("WALK_MISSING")
            found[point] = math.ceil(zone["meters"] / WALK_METERS_PER_SECOND), "ESTIMATE"
            continue
        answers = [_walk(r, snap["now"]) for r in same]  # 0 == False, 1 == 1.0이라 같은 답도 하나씩 본다
        if any(answer != answers[0] for answer in answers):
            raise _held("WALK_INVALID")
        if answers[0] and answers[0][1] == "ESTIMATE" and not demo:
            raise _held("WALK_ESTIMATE_NOT_ALLOWED")
        found[point] = answers[0]
    return found


def _walk(row: dict, now: datetime) -> tuple[int, str] | None:
    status, seconds, source = (row.get(k) for k in ("status", "walk_seconds", "source"))
    if status == "NO_ROUTE":
        return None
    if status != "OK" or type(seconds) is not int or seconds < 0 or source not in ("ROUTE", "ESTIMATE"):
        raise _held("WALK_INVALID")
    try:
        now + timedelta(days=1, seconds=seconds)
    except OverflowError as e:
        raise _held("WALK_INVALID") from e
    return seconds, source


def _queries(snap: dict, pickups: list[dict]) -> tuple[dict, list[dict]]:
    """경유지가 있으면 승차 지점마다 경유지까지와 경유지부터 하차지까지를 묻는다. 직행은 묻지 않는다.

    경유지 뒤의 길은 어디서 왔는지에 따라 달라, 경유지 ID를 승차 지점마다 나누고 after에 그 지점을 적는다(route_cost_supply.route_supply).
    """
    people = {p["participant_id"]: p for p in snap["people"]}
    ids = party_flow.stop_ids(_stops(snap)) if snap.get("route") else planning.dropoff_stops({i: p["dropoff"] for i, p in people.items()})[0]
    places = {z["pickup_point_id"]: {"lat": z["lat"], "lng": z["lng"]} for z in snap["zones"]}
    for who, stop in ids.items():
        while stop in places:  # 지점 ID와 겹치면 출발지 좌표를 덮어쓴다
            stop = f"DROP-{stop}"
        ids[who] = stop
    places |= {stop: {"lat": people[who]["lat"], "lng": people[who]["lng"]} for who, stop in ids.items()}
    starts, call = [p["pickup_point_id"] for p in pickups], snap["call"]
    if call["via"]:
        stop, = ids.values()
        at, queries = {"lat": call["via_lat"], "lng": call["via_lng"]}, []
        for start in sorted(starts):
            via = f"{VIA}@{start}"
            while via in places:
                via = f"{VIA}-{via}"
            queries += [{"from": start, "to": via, "origin": places[start], "destination": at},
                        {"from": via, "to": stop, "origin": at, "destination": places[stop], "after": {"point_id": start, **places[start]}}]
        return ids, queries
    pairs = planning.leg_queries(starts, set(ids.values()))
    return ids, [{"from": a, "to": b, "origin": places[a], "destination": places[b]} for a, b in pairs]


def via_of(queries: list[dict]) -> dict:
    """{"via_ids": {승차 지점: 그 지점에서 온 경유지의 ID}}. 경유지가 없으면 비어 있다."""
    found = {q["after"]["point_id"]: q["from"] for q in queries if "after" in q}
    return {"via_ids": found} if found else {}


def _stops(snap: dict) -> list[dict]:
    """_check를 지난 일행 전용의 확인한 하차 순서."""
    return party_flow.confirmed_stops(snap["route"], snap["call"]["taxi_type"])[0]


def _routed(costs: dict, ids: dict, via_ids: dict | None = None) -> set[str]:
    """모든 하차지까지 바로 가는 길과, 하차 순서대로 잇는 길이 다 있는 승차 지점. 경유지가 있으면 앞뒤 구간이 다 있어야 한다."""
    found = {(leg["from"], leg["to"]) for leg in costs["route_costs"]}
    if via_ids:
        stop, = ids.values()
        return {start for start in via_ids if found.issuperset(planning.solo_ways(start, stop, via_ids))}
    order = sorted(set(ids.values()), key=lambda stop: int(stop.rsplit("-", 1)[1]))
    if any(way not in found for way in zip(order, order[1:])):
        return set()
    return {start for start, _ in found if all((start, stop) in found for stop in order)}


async def _legs(legs, cost_version, queries: list[dict], now: datetime) -> tuple:
    if not legs:
        raise _held("COST_MISSING")
    if not cost_version:
        raise _held("COST_VERSION_UNKNOWN")
    try:
        return await legs(queries, now), await cost_version()
    except Exception as e:
        raise _held("COST_FAILED") from e


def _costs(pairs: list[tuple], answers, ids: dict, now: datetime, current) -> dict:
    if not (isinstance(answers, list) and all(isinstance(a, dict) and isinstance(a.get("from"), str) and isinstance(a.get("to"), str)
                                              for a in answers)):
        raise _held("COST_INVALID")
    try:
        costs = planning.build_costs(pairs, answers, ids, now)
    except planning.CostsUnavailable as e:
        raise _held(f"COST_{e}") from e
    except TypeError as e:
        raise _held("COST_INVALID") from e
    if not (isinstance(current, str) and current.strip()):
        raise _held("COST_VERSION_UNKNOWN")
    if costs["route_cost_version"] != current:
        raise _held("COST_VERSION_MISMATCH")
    asked = [next(a for a in answers if (a["from"], a["to"]) == pair) for pair in pairs]
    keys = ("from", "to", "status", "duration_seconds", "distance_m", "route_cost_version")
    until = min(a["valid_until"] for a in asked)
    if until.replace(microsecond=0) <= now:  # utc_z가 초 아래를 버리면 받는 쪽에는 이미 끝난 기한이다
        raise _held("COST_STALE")
    return {**costs, "valid_until": utc_z(until),
            "route_legs": [{**{k: a.get(k) for k in keys}, "valid_until": utc_z(a["valid_until"])} for a in asked]}
