"""기사 취소 뒤 같은 두 호출을 조로 다시 태우기 위한 읽기 전용 판정과 후보 구성.

judge로 자격을 보고, compose로 새 지점·칸의 후보를 만들고, 그 후보의 견적을 within_cap으로 대조한다. 읽기·잠금·확보·저장은 #293의 몫이다.
마감은 각 호출의 최초 마감 가운데 이른 T이며 늘리지 않는다. T부터는 후보가 없고 미확정 만료는 기존 경로가 맡는다.

source = {"trip_id", "driver_cancel_reason", "dropoff_order": [[참여자]],
          "calls": {호출: {"released_generation": 해제 직후 세대, "wait_limit_at": 최초 마감, "agreed_cap", "rep_id", "participant_ids",
                          "left_at": trip_parties.left_at, "passengers": {참여자: trip_passengers.status}}}}  # 원 운행의 저장 근거
calls = {호출: {"status", "mode", "version", "dispatch_generation", "wait_limit_at", "agreed_cap", "rep_id", "participant_ids",
               "active_proposal_id", "dispatch_job_id", "has_hold"}}  # 지금 저장된 값
kept = search.waiting_groups의 kept, latest = {호출: (최근 운행 ID, 취소 사유)}, excluded = dispatch_exclusions의 [(호출, 호출)]
riding = {호출: {"policy_id", "walks": {승차 지점: 보행 초}, "party": A 요청의 party_snapshots 한 줄}}  # 원 승차 조건
supply = {"zone_id", "pickup_point_id", "stop_seconds", "cutoff_lead_seconds", "blocked", "bays"(#272 모양),
          "route_plan", "route_costs", "route_cost_version", "valid_until"}
"""
import copy
import hashlib
import json
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import NamedTuple

from core.http import utc_z
from dispatch import rules, selection
from dispatch.cancel_rules import REMATCH_REASONS, is_same_kept_pair
from dispatch.solo_candidate import InvalidInput, _first_window

SAME = {"dispatch_generation": "released_generation", "wait_limit_at": "wait_limit_at", "agreed_cap": "agreed_cap", "rep_id": "rep_id"}
PASSENGERS = ("WAITING", "CHECKED_IN", "PIN_VERIFIED", "RECHECK", "BOARDED", "ALIGHTED", "NO_SHOW")


class Kept(NamedTuple):
    # NOT_KEPT_PAIR, NOT_REMATCH_REASON, NOT_RELEASED, BOARDED, NOT_WAITING, PARTY_CHANGED, BASIS_CHANGED, OWNED, EXCLUDED_PAIR,
    # WAIT_EXPIRED, BASIS_INSUFFICIENT
    reason: str | None
    basis: dict | None


def judge(source: Mapping, calls: Mapping[str, Mapping], kept: list[list[str]], latest: Mapping, excluded: Collection, now: datetime) -> Kept:
    try:
        return _judge(source, calls, kept, latest, excluded, now)
    except (AttributeError, KeyError, TypeError, ValueError):
        return Kept("BASIS_INSUFFICIENT", None)


def _judge(source: Mapping, calls: Mapping, kept: list, latest: Mapping, excluded: Collection, now: datetime) -> Kept:
    ids = sorted(source["calls"])
    if not is_same_kept_pair(ids, ids, kept, latest, source["trip_id"]):
        return Kept("NOT_KEPT_PAIR", None)
    if source["driver_cancel_reason"] not in REMATCH_REASONS:
        return Kept("NOT_REMATCH_REASON", None)
    origins, pair = [source["calls"][i] for i in ids], [calls[i] for i in ids]
    dropped = sorted(x for stop in source["dropoff_order"] for x in stop)
    people = [x for o in origins for x in o["participant_ids"]]
    if (now.utcoffset() is None or not all(source["dropoff_order"]) or dropped != sorted(people) or len(set(people)) != len(people)
            or not all(map(_is_origin, origins)) or any(o["left_at"] is not None and o["left_at"] > now for o in origins)
            or any(not isinstance(c["has_hold"], bool) or not _is_aware(c["wait_limit_at"])
                   or not all(_is_count(c[name]) for name in ("version", "dispatch_generation", "agreed_cap")) for c in pair)):
        return Kept("BASIS_INSUFFICIENT", None)
    if any(o["left_at"] is None for o in origins):
        return Kept("NOT_RELEASED", None)
    if any(status in ("BOARDED", "ALIGHTED") for o in origins for status in o["passengers"].values()):
        return Kept("BOARDED", None)
    if any(c["status"] != "REQUESTED" or c["mode"] != "EXTERNAL_POOL" for c in pair):
        return Kept("NOT_WAITING", None)
    if any(sorted(c["participant_ids"]) != sorted(o["participant_ids"]) for c, o in zip(pair, origins)):
        return Kept("PARTY_CHANGED", None)
    if any(c[now_name] != o[then] for c, o in zip(pair, origins) for now_name, then in SAME.items()):
        return Kept("BASIS_CHANGED", None)  # 현재값으로 원본을 대신하지 않는다
    if any(c["active_proposal_id"] is not None or c["dispatch_job_id"] is not None or c["has_hold"] for c in pair):
        return Kept("OWNED", None)
    if tuple(ids) in {tuple(sorted(x)) for x in excluded}:
        return Kept("EXCLUDED_PAIR", None)
    deadline = min(o["wait_limit_at"] for o in origins)
    if now >= deadline:
        return Kept("WAIT_EXPIRED", None)
    return Kept(None, {
        "source_trip_id": source["trip_id"], "call_ids": ids, "dropoff_order": [list(stop) for stop in source["dropoff_order"]],
        "wait_limit_at": deadline,
        "calls": {i: {"version": c["version"], "dispatch_generation": c["dispatch_generation"], "wait_limit_at": o["wait_limit_at"],
                      "agreed_cap": o["agreed_cap"], "rep_id": o["rep_id"], "participant_ids": sorted(o["participant_ids"])}
                  for i, c, o in zip(ids, pair, origins)}})


def compose(kept: Kept, riding: Mapping, supply: Mapping, now: datetime) -> Kept:
    """judge가 통과시킨 조의 후보 하나. basis 자리에 확보에 넘길 후보를 담는다. 칸은 ID 순으로 처음 맞는 곳이다."""
    if kept.reason:
        return kept
    try:
        return _compose(kept.basis, riding, supply, now)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError, InvalidInput):
        return Kept("BASIS_INSUFFICIENT", None)


def within_cap(candidate: Mapping, kept: Kept, riding: Mapping, quote: Mapping | None, now: datetime) -> str | None:
    """kept는 지금 다시 읽어 판정한 결과다. 후보를 만든 때와 근거가 달라졌으면 그때의 견적도 쓰지 않는다."""
    if kept.reason:
        return kept.reason
    if now >= kept.basis["wait_limit_at"]:
        return "WAIT_EXPIRED"
    try:
        parties = {i: {"policy_id": riding[i]["policy_id"], "agreed_cap": c["agreed_cap"], "participants": c["participant_ids"]}
                   for i, c in kept.basis["calls"].items()}
        if candidate.get("basis_key") != _basis_key(kept.basis, riding):
            return "BASIS_CHANGED"
    except (AttributeError, KeyError, TypeError, ValueError):
        return "BASIS_INSUFFICIENT"
    return rules.check_quote(candidate, parties, quote, now)


def _compose(basis: Mapping, riding: Mapping, supply: Mapping, now: datetime) -> Kept:
    deadline = basis["wait_limit_at"]
    if now >= deadline:
        return Kept("WAIT_EXPIRED", None)
    ids = basis["call_ids"]
    members = [SimpleNamespace(party=riding[i]["party"]) for i in ids]
    for call_id, member in zip(ids, members):
        saved, party = basis["calls"][call_id], member.party
        if party["rep_id"] != saved["rep_id"] or sorted(p["participant_id"] for p in party["participants"]) != saved["participant_ids"]:
            return Kept("PARTY_CHANGED", None)
    seats = sum(len(m.party["participants"]) for m in members)
    # 아래 자격 검사는 참·거짓만 보므로 "false" 같은 값과 빈 묶음이 통과하지 않게 먼저 거른다
    if any(p["eligible"] is not True or p["pool_consent"] is not True or not (isinstance(p["matching_group"], str) and p["matching_group"].strip())
           for m in members for p in m.party["participants"]):
        return Kept("PARTY_INELIGIBLE", None)
    if error := selection._find_party_problem({"seat_count": seats}, members):
        return Kept(error, None)

    point, plan = supply["pickup_point_id"], supply["route_plan"]
    walks = {i: riding[i]["walks"].get(point) for i in ids}
    if any(walk is not None and not _is_count(walk) for walk in walks.values()):
        return Kept("BASIS_INSUFFICIENT", None)
    if any(walks[i] is None or walks[i] > m.party["walk_limit_seconds"] for i, m in zip(ids, members)):
        return Kept("WALK_LIMIT", None)
    if not now < supply["valid_until"]:
        return Kept("STALE_COST", None)
    if [sorted(s["alight"]) for s in plan["stops"]] != [sorted(stop) for stop in basis["dropoff_order"]]:
        return Kept("ORDER_CHANGED", None)
    costs: dict[tuple[str, str], Mapping] = {}
    for row in supply["route_costs"]:  # 600 == 600.0이라 줄마다 자료형을 보고, 같은 방향의 다른 값은 순서와 상관없이 받지 않는다
        if not (_is_count(row["duration_seconds"]) and _is_count(row["distance_m"])) or costs.setdefault((row["from"], row["to"]), row) != row:
            return Kept("ROUTE_INVALID", None)
    timed = {**plan, "pickup_at": datetime.fromisoformat(plan["pickup_at"]),  # 경로 검사는 시각을 datetime으로 받는다
             "stops": [{**s, "eta": datetime.fromisoformat(s["eta"])} for s in plan["stops"]]}
    if error := selection._find_route_problem({"route_plan": timed, "pickup_point_id": point}, members, costs):
        return Kept(error, None)

    pickup_at, stop = timed["pickup_at"], timedelta(seconds=supply["stop_seconds"])
    lead = timedelta(seconds=supply["cutoff_lead_seconds"])
    if stop <= timedelta() or lead < timedelta():
        return Kept("BASIS_INSUFFICIENT", None)
    if now + timedelta(seconds=max(walks.values())) > pickup_at or pickup_at - lead <= now:
        return Kept("PICKUP_UNREACHABLE", None)
    for bay in sorted(supply["bays"], key=lambda b: b["bay_id"]):
        window = _first_window(bay, supply["blocked"], pickup_at, deadline, stop)
        if window and window[0] == pickup_at:
            break
    else:
        return Kept("NO_BAY", None)

    basis_key = _basis_key(basis, riding)  # 식별자에도 넣어야 근거가 달라진 새 후보가 옛 견적을 받지 않는다
    seed = [basis_key, supply["route_cost_version"], supply["zone_id"], point, bay["bay_id"], utc_z(pickup_at)]
    key = hashlib.sha256(json.dumps(seed).encode()).hexdigest()[:24]
    return Kept(None, {
        "candidate_id": f"K-{key}", "route_plan_id": f"KR-{key}", "route_plan_version": 1, "basis_key": basis_key,
        "calls": [{"call_id": i, "version": basis["calls"][i]["version"], "party_route_version": riding[i]["party"]["route_version"]} for i in ids],
        "zone_id": supply["zone_id"], "pickup_point_id": point, "bay_id": bay["bay_id"],
        "boarding_window": {"from": utc_z(pickup_at), "until": utc_z(window[1])}, "seat_count": seats, "route_plan": copy.deepcopy(plan)})


def _basis_key(basis: Mapping, riding: Mapping) -> str:
    """후보가 기대는 근거 전체의 지문. 세대·버전·상한·마감·원 승차 조건 가운데 하나만 달라도 바뀐다."""
    body = json.dumps([basis, {i: riding[i] for i in basis["call_ids"]}], sort_keys=True, default=str)
    return hashlib.sha256(body.encode()).hexdigest()


def _is_origin(origin: Mapping) -> bool:
    """원 운행 근거 한쪽이 빠짐없는가. 탑승 기록은 참여자마다 하나씩 있어야 한다."""
    people, left_at = origin["participant_ids"], origin["left_at"]
    return (_is_count(origin["released_generation"]) and _is_count(origin["agreed_cap"]) and _is_aware(origin["wait_limit_at"])
            and origin["rep_id"] in people and len(set(people)) == len(people) and (left_at is None or _is_aware(left_at))
            and set(origin["passengers"]) == set(people) and all(status in PASSENGERS for status in origin["passengers"].values()))


def _is_aware(moment) -> bool:
    return isinstance(moment, datetime) and moment.utcoffset() is not None


def _is_count(value) -> bool:
    return type(value) is int and value >= 0
