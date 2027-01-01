"""저장된 예약 작업(#343)과 지금 DB 원본에서 승차·경로·인원·세대 근거를 모아 확보 판정에 넣는다 (#347). 저장·확보·기사 요청은 하지 않는다.

보행(walks)·도로(legs)·비용 버전(cost_version)은 solo_inputs와 같은 형태의 명시적 공급만 쓰고 추정하지 않는다.
area = {"zone_ids": [...], "until": datetime}. 승차는 예약 시각 T 한 번뿐이라 T부터 정차 시간만큼 빈 칸이 있어야 한다.
도로 비용은 T에 출발하는 것으로 묻고, 발급·만료는 지금 DB 시각으로 검증한다.
구역·칸·보행·비용을 읽는 방식은 즉시 단독과 같아 solo_inputs의 조각을 그대로 쓴다. 즉시 호출로 바꿔 읽지 않는다.
빈 칸만은 여기서 판정한다. 즉시 단독은 초 단위로 올리고 내려서, 초 아래가 있는 예약 시각을 원래 값으로 대조할 수 없다.
"""
import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import planning, quoting, rules, solo_inputs
from dispatch import repository as repo
from dispatch.basis import canonical
from dispatch.reservation_hold import Facts, decide, stamp


async def collect(conn: AsyncConnection, job_id: str, area: dict, walks, legs, cost_version) -> dict:
    """outcome은 READY, EMPTY, HOLD, CHANGED, EXCLUDED다. conn은 트랜잭션 밖이어야 한다."""
    try:
        return await _collect(conn, job_id, area, walks, legs, cost_version)
    except solo_inputs._Stop as stop:
        outcome = "HOLD" if stop.outcome == "HELD" else stop.outcome  # 빌려 쓰는 조각의 보류 표기를 이 계약에 맞춘다
        is_stale = isinstance(stop.__cause__, planning.CostsUnavailable) and str(stop.__cause__) == "STALE"  # 만료와 계산 실패를 나눈다
        return {"outcome": outcome, "reason": "COST_STALE" if is_stale else stop.reason, "job_id": job_id}


async def enter(conn: AsyncConnection, job_id: str, area: dict, walks, legs, cost_version, quote: dict | None = None) -> dict:
    """확보 진입. {action, reason, should_release, candidate, bay_id}. action은 ASK_QUOTE, SECURE, REPLAY, REJECT, WAIT다."""
    loaded = await _load(conn, job_id)
    if not loaded:
        return _answer("REJECT", "NOT_RESERVATION_JOB")
    fixed, call, now = loaded
    if call.proposal:  # 이미 만든 제안은 공급을 묻지 않고 판정한다
        done = decide(fixed, call, None, {}, None, now=now)
        return _answer(done.action, done.reason, done.should_release)
    found = await collect(conn, job_id, area, walks, legs, cost_version)
    loaded = await _load(conn, job_id)  # 공급을 기다린 뒤의 최신 값으로 판정한다
    fixed, call, now = loaded
    built = found["outcome"] == "READY" and found["expected"] == [call.version, call.route_version, call.generation] and choose(found, now)
    facts = Facts(quoting.SEATS, bool(built), datetime.fromisoformat(found["valid_until"]) if built else now + timedelta(seconds=1), True, True)
    candidate, bay_id = built or ({}, None)
    done = decide(fixed, call, facts, candidate, quote, now=now)
    if done.reason == "NO_ROUTE":  # 판정이 고를 수 없는 까닭(공급 없음, 칸 없음)은 수집한 사유로 남긴다
        return _answer("WAIT", found["reason"] or "NO_PICKUP_AT_SCHEDULED_TIME")
    return _answer(done.action, done.reason, done.should_release, candidate if built else None, bay_id)


def _open(snap: dict, until: datetime) -> list[tuple[dict, list[str]]]:
    """[T, T+정차) 동안 비어 있는 (구역, 칸들)."""
    return [(zone, bays) for zone, bays in _uncontrolled(snap, until) if bays]


def _uncontrolled(snap: dict, until: datetime) -> list[tuple[dict, list[str]]]:
    """[T, T+정차) 동안 통제되지 않는 (구역, 비어 있는 칸들). 시작·끝이 맞닿는 통제와 점유는 겹치지 않는다."""
    at, now, found = snap["call"]["scheduled_at"], snap["now"], []
    for zone in snap["zones"]:
        if zone["status"] != "OPEN":
            continue
        end = at + timedelta(seconds=zone["stop_seconds"])
        controls = [c for c in snap["controls"] if c["zone_id"] == zone["zone_id"]]
        if end > until or any((c["starts_at"] <= now or c["starts_at"] < end and (c["ends_at"] is None or c["ends_at"] > at))
                              and (c["ends_at"] is None or c["ends_at"] > now) for c in controls):
            continue
        bays = [bay["bay_id"] for bay in snap["bays"] if bay["zone_id"] == zone["zone_id"] and bay["status"] == "OPEN"
                and not any(r["bay_id"] == bay["bay_id"] and (r["status"] == "OCCUPIED" or r["start_at"] < end and r["end_at"] > at)
                            for r in snap["reservations"])]
        found.append((zone, bays))
    return found


def _why_none(snap: dict, until: datetime) -> str:
    """탈 곳이 없는 까닭. 조회 범위를 정한 뒤 정차 시간이 늘었는지, 모두 통제됐는지, 빈 칸이 없는지, 걸어서 갈 수 없는지."""
    if any(z["status"] == "OPEN" and snap["call"]["scheduled_at"] + timedelta(seconds=z["stop_seconds"]) > until for z in snap["zones"]):
        return "BASIS_CHANGED"
    open_zones = _uncontrolled(snap, until)
    return "ZONE_BLOCKED" if not open_zones else "NO_PICKUP_AT_SCHEDULED_TIME" if any(bays for _, bays in open_zones) else "BAY_TAKEN"


def _queries(snap: dict, pickups: list[dict]) -> tuple[list[dict], dict, list[dict]]:
    """(물을 승차 지점, 하차지 ID, 방향들). 경유지 뒤의 구간은 어디서 왔는지에 따라 달라 승차 지점 한 곳만 묻는다.

    shortcut: 경유 예약은 가장 가까운 한 곳만 본다. 접수가 구역을 정해 대개 한 곳이며, 여러 곳을 견주려면 지점마다 경유지 ID를 나눈다.
    """
    if snap["call"]["via"]:
        pickups = [min(pickups, key=lambda p: (p["walk_seconds"], p["zone_id"]))]
    ids, queries = solo_inputs._queries(snap, pickups)
    if snap["call"]["via"]:
        queries[-1]["after"] = {"point_id": queries[0]["from"], **queries[0]["origin"]}
    return pickups, ids, queries


def _reachable(snap: dict, until: datetime, walked: dict) -> list[dict]:
    return [{**{k: zone[k] for k in ("zone_id", "pickup_point_id", "revision", "stop_seconds", "cutoff_lead_seconds", "lat", "lng")},
             "walk_seconds": walked[zone["pickup_point_id"]][0], "walk_source": walked[zone["pickup_point_id"]][1],
             "bays": [{"bay_id": b} for b in bays]}
            for zone, bays in _open(snap, until) if walked.get(zone["pickup_point_id"])]


def choose(found: Mapping, now: datetime) -> tuple[dict, str] | None:
    """T에 탈 수 있는 가장 가까운 지점과 칸. 걸어서 닿고 확보 마감이 남았으며 T부터 정차할 수 있어야 한다."""
    at, rep = datetime.fromisoformat(found["scheduled_at"]), found["rep_id"]
    stop_id, via = found["dropoff_ids"].get(rep), found.get("via_id")
    costs = {(x["from"], x["to"]): x for x in found["route_costs"]}
    options = []

    def ways(point: str) -> list[tuple]:
        return [(point, via), (via, stop_id)] if via else [(point, stop_id)]
    for pickup in found["pickups"]:
        point, walk = pickup["pickup_point_id"], pickup["walk_seconds"]
        path = [costs.get(way) for way in ways(point)]
        stop = timedelta(seconds=pickup["stop_seconds"])
        if not all(path) or now + timedelta(seconds=walk) > at or now + timedelta(seconds=pickup["cutoff_lead_seconds"]) >= at:
            continue
        options += [(walk, *(sum(leg[k] for leg in path) for k in ("duration_seconds", "distance_m")), pickup["zone_id"], point, bay["bay_id"], stop)
                    for bay in pickup["bays"]]
    if not options:
        return None
    walk, duration, distance, zone, point, bay_id, stop = min(options)
    legs = [{k: costs[way][k] for k in ("from", "to", "duration_seconds", "distance_m")} | {"on_board": [rep]} for way in ways(point)]
    version, route_version, _ = found["expected"]
    name = hashlib.sha256(json.dumps([found["job_id"], found["expected"], found["route_cost_version"], zone, point, bay_id, stamp(at),
                                      stop_id, duration, distance, walk, *(legs if via else ())], ensure_ascii=False).encode()).hexdigest()[:24]
    plan = {"pickup_at": stamp(at),
            "stops": [{"sequence": 1, "stop_id": stop_id, "alight": [rep], "eta": stamp(at + timedelta(seconds=duration))}],
            "passenger_times": [{"participant_id": rep, "solo_seconds": duration, "pooled_seconds": duration, "detour_seconds": 0}],
            "legs": legs}
    return {"candidate_id": f"S-{name}", "route_plan_id": f"SR-{name}", "route_plan_version": 1,
            "calls": [{"call_id": found["call_id"], "version": version, "party_route_version": route_version}], "zone_id": zone,
            "pickup_point_id": point, "boarding_window": {"from": stamp(at), "until": stamp(at + stop)},
            "seat_count": found["headcount"], "route_plan": plan}, bay_id


def _answer(action: str, reason: str | None = None, should_release: bool = False, candidate: dict | None = None, bay_id=None) -> dict:
    return {"action": action, "reason": reason, "should_release": should_release, "candidate": candidate, "bay_id": bay_id}


async def _load(conn: AsyncConnection, job_id: str):
    async with conn.transaction():
        await repo.lock(conn)
        loaded = await repo.load_reservation(conn, job_id)
        return loaded and (*loaded, await repo.clock(conn))


async def _collect(conn, job_id, area, walks, legs, cost_version) -> dict:
    job, before = await _read(conn, job_id, area)
    _check(job, before, area)
    walked = await solo_inputs._walks(walks, before, [zone for zone, _ in _open(before, area["until"])], False)
    reachable = _reachable(before, area["until"], walked)
    queries, answers, current = [], [], None
    if reachable:
        _, _, queries = _queries(before, reachable)
        answers, current = await solo_inputs._legs(legs, cost_version, queries, before["call"]["scheduled_at"])

    job_after, after = await _read(conn, job_id, area)
    _check(job_after, after, area)
    if (job, {**before, "now": None}) != (job_after, {**after, "now": None}):
        raise solo_inputs._Stop("CHANGED", "BASIS_CHANGED")
    reachable = _reachable(after, area["until"], walked)
    if not reachable:
        raise solo_inputs._Stop("EMPTY", _why_none(after, area["until"]))
    reachable, ids, pairs = _queries(after, reachable)
    costs = solo_inputs._costs([(q["from"], q["to"]) for q in pairs], answers, ids, after["now"], current)
    via = {"via_id": pairs[-1]["from"]} if after["call"]["via"] else {}
    routed = solo_inputs._routed(costs, ids, **via)
    reachable = [p for p in reachable if p["pickup_point_id"] in routed]
    if not reachable:
        raise solo_inputs._Stop("EMPTY", "NO_ROUTE")
    call, person, fixed = after["call"], after["people"][0], job["reservation"]
    return {"outcome": "READY", "reason": None, "job_id": job_id, "call_id": job["calls"][0]["call_id"],
            "expected": [call["version"], call["route_version"], call["dispatch_generation"]], "now": utc_z(after["now"]),
            "scheduled_at": fixed["scheduled_at"], "party_id": call["party_id"], "rep_id": person["participant_id"],
            "headcount": call["headcount"], "taxi_type": call["taxi_type"], "preferred_zone_id": call["preferred_zone_id"],
            "pickups": reachable, **costs, **via}


async def _read(conn: AsyncConnection, job_id: str, area: dict) -> tuple[dict | None, dict | None]:
    async with conn.transaction():
        saved = await repo.row(conn, "select request_body from dispatch_jobs where job_id = %s", job_id)
    job = saved and saved["request_body"]
    if not job or "reservation" not in job:
        return None, None
    call_id = job["calls"][0]["call_id"]
    snap = await solo_inputs._read(conn, call_id, area)
    async with conn.transaction():
        places = await repo.row(
            conn, "select c.origin::text as origin, c.via::text as via, m.dropoff::text as dropoff from calls c"
            " join party_members m on m.party_id = c.party_id and m.invite_status = 'ACCEPTED' where c.call_id = %s", call_id)
    return job, {**snap, "places": places and hashlib.sha256(canonical(places).encode()).hexdigest()}


def _check(job: dict | None, snap: dict | None, area: dict | None) -> None:
    stop = solo_inputs._Stop
    if not job:
        raise stop("EXCLUDED", "NOT_RESERVATION_JOB")
    call, people, now, fixed = snap["call"], snap["people"], snap["now"], job["reservation"]
    sent, party = job["calls"][0], job["party_snapshots"][0]
    if call["mode"] != "SOLO":
        raise stop("EXCLUDED", "NOT_SOLO")
    if not call["scheduled_at"]:
        raise stop("EXCLUDED", "NOT_RESERVATION")
    if call["status"] != "REQUESTED":
        raise stop("EXCLUDED", "NOT_REQUESTED")
    if call["dispatch_job_id"] != job["job_id"] or snap["has_proposal"]:
        raise stop("EXCLUDED", "STALE_JOB")
    if ((call["version"], call["route_version"], call["dispatch_generation"])
            != (sent["version"], sent["party_route_version"], fixed["dispatch_generation"] + 1)
            or call["scheduled_at"] != datetime.fromisoformat(fixed["scheduled_at"])):
        raise stop("CHANGED", "CALL_CHANGED")
    if (call["party_status"], call["party_mode"]) != ("ACTIVE", "SOLO") or [p["role"] for p in people] != ["REPRESENTATIVE"] or not people[0]["dropoff"]:
        raise stop("HOLD", "DATA_MISSING")
    if (people[0]["participant_id"], call["headcount"], call["taxi_type"]) != (party["rep_id"], party["headcount"], party["taxi_type"]):
        raise stop("CHANGED", "PARTY_CHANGED")
    if call["ready_at"] != call["scheduled_at"]:  # 접수·변경은 승차 준비 시각을 예약 시각으로 저장한다
        raise stop("CHANGED", "READY_CHANGED")
    if snap["places"] != fixed["places"]:
        raise stop("CHANGED", "ROUTE_CHANGED")
    if now >= call["scheduled_at"]:
        raise stop("EXCLUDED", "PICKUP_PASSED")
    if call["via"] and call["taxi_type"] != rules.TAXI_TYPE:
        raise stop("HOLD", "VIA_UNSUPPORTED")
    until = solo_inputs._until(area)
    if not until or until <= call["scheduled_at"] or not snap["targets"] or len(snap["zones"]) != len(snap["targets"]):
        raise stop("HOLD", "AREA_UNKNOWN")
    if any(z["status"] == "OPEN" and z["pickup_point_id"] is None for z in snap["zones"]):
        raise stop("HOLD", "POLICY_MISSING")
