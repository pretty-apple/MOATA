"""승차장 통제에 영향받는 미탑승 일행과, 옮길 때 다시 동의를 받아야 하는 대표를 가리는 읽기 전용 판정 (#360).

운행·칸을 바꾸지 않고 제안·응답을 저장하지 않는다. 대체 칸은 #243 결과(지금 쓸 수 있는 칸과 그 견적)를 넘겨받으며 여기서 고르지 않는다.
최초 제안보다 요금이 높거나 도착이 늦은 일행의 대표만 재동의 대상이다.

trip = {"trip_id", "version", "status", "zone_id", "bay_id", "pickup_at", "end_at"}  # 지금 배정
parties = {호출: {"rep_id", "cap_krw", "riders": {참여자: 탑승 상태}, "original": {"fare_krw", "arrival_at"}}}  # original은 최초 제안
controls = [{"control_id", "version", "zone_id", "starts_at", "ends_at"}]  # 끝나거나 취소되지 않은 통제
alternatives = [{"zone_id", "bay_id", "pickup_at", "end_at", "valid_until", "quotes": {호출: {"fare_krw", "arrival_at"}}}]
"""
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import NamedTuple

from dispatch.bay_change import is_blocked

WAITING = ("WAITING", "CHECKED_IN", "PIN_VERIFIED", "RECHECK")
ON_BOARD = ("BOARDED", "ALIGHTED")


class Judgement(NamedTuple):
    state: str  # UNAFFECTED, PROPOSABLE, NOT_PROPOSABLE
    reason: str | None  # NOT_AFFECTED, TRIP_NOT_ACTIVE, NO_UNBOARDED_PARTY, NO_VALID_ALTERNATIVE, BASIS_INSUFFICIENT
    affected: dict  # {호출: {"rep_id", "cap_krw", "fare_krw", "arrival_at"}} 옮겨야 하는 미탑승 일행과 최초 제안
    kept: dict  # {호출: BOARDED, PARTIALLY_BOARDED, NO_SHOW}
    alternatives: list  # [{"zone_id", "bay_id", "pickup_at", "valid_until", "parties": {호출: {"rep_id", "fare_krw", "arrival_at", "reasons"}}}]
    basis: dict | None  # {"trip_id", "trip_version", "controls": [(통제, 버전)]} 저장 전에 다시 대조한다


def judge(trip: Mapping, parties: Mapping, controls: Sequence[Mapping], alternatives: Sequence[Mapping], now: datetime) -> Judgement:
    try:
        return _judge(trip, parties, controls, alternatives, now)
    except (AttributeError, KeyError, TypeError, ValueError):
        return _stop("NOT_PROPOSABLE", "BASIS_INSUFFICIENT")


def _judge(trip: Mapping, parties: Mapping, controls: Sequence, alternatives: Sequence, now: datetime) -> Judgement:
    _need(_is_time(now) and _is_count(trip["version"]) and bool(trip["trip_id"]) and _is_span(trip["pickup_at"], trip["end_at"]))
    seen = {}
    for c in controls:
        _need(bool(c["control_id"]) and _is_count(c["version"]) and bool(c["zone_id"]) and _is_time(c["starts_at"])
              and (c["ends_at"] is None or _is_span(c["starts_at"], c["ends_at"])))
        _need(seen.setdefault(c["control_id"], dict(c)) == dict(c))  # 한 통제가 두 모습이면 어느 쪽도 믿지 않는다
    if trip["status"] != "ASSIGNED":
        return _stop("UNAFFECTED", "TRIP_NOT_ACTIVE")
    live = [c for c in seen.values() if c["ends_at"] is None or c["ends_at"] > now]
    basis = {"trip_id": trip["trip_id"], "trip_version": trip["version"],
             "controls": sorted((c["control_id"], c["version"]) for c in live)}
    if not _is_closed(live, trip["zone_id"], trip["pickup_at"], trip["end_at"]):
        return _stop("UNAFFECTED", "NOT_AFFECTED", basis=basis)
    affected, kept = {}, {}
    _need(bool(parties))
    for call_id, p in parties.items():
        statuses = list(p["riders"].values())
        _need(bool(statuses) and all(s in (*WAITING, *ON_BOARD, "NO_SHOW") for s in statuses))
        if any(s in ON_BOARD for s in statuses):
            kept[call_id] = "PARTIALLY_BOARDED" if any(s in WAITING for s in statuses) else "BOARDED"
        elif not any(s in WAITING for s in statuses):
            kept[call_id] = "NO_SHOW"
        else:
            cap, first = p["cap_krw"], p["original"]
            # 동승은 상한 없이 비교하지 않는다
            # 다른 일행 사람에게 재동의를 묻지 않게 대표는 그 일행의 탑승자여야 한다
            _need(bool(p["rep_id"]) and p["rep_id"] in p["riders"] and _is_offer(first) and (_is_count(cap) or cap is None and len(parties) == 1))
            affected[call_id] = {"rep_id": p["rep_id"], "cap_krw": cap, "fare_krw": first["fare_krw"], "arrival_at": first["arrival_at"]}
    if not affected:
        return _stop("UNAFFECTED", "NO_UNBOARDED_PARTY", kept=kept, basis=basis)
    usable = [found for a in alternatives if (found := _offer(a, trip, affected, live, now))]
    if not usable:
        return Judgement("NOT_PROPOSABLE", "NO_VALID_ALTERNATIVE", affected, kept, [], basis)
    return Judgement("PROPOSABLE", None, affected, kept, sorted(usable, key=lambda x: (x["zone_id"], x["bay_id"], x["pickup_at"])), basis)


def _offer(a: Mapping, trip: Mapping, affected: Mapping, controls: list, now: datetime) -> dict | None:
    """이 칸으로 옮길 수 있으면 일행별 새 값과 재동의 사유. 만료·지난 승차·통제·견적 누락·상한 초과는 내지 않는다."""
    _need(bool(a["zone_id"]) and bool(a["bay_id"]) and _is_span(a["pickup_at"], a["end_at"]) and _is_time(a["valid_until"]))
    if (a["bay_id"] == trip["bay_id"] or a["valid_until"] <= now or a["pickup_at"] <= now
            or _is_closed(controls, a["zone_id"], a["pickup_at"], a["end_at"])):
        return None
    parties = {}
    for call_id, first in affected.items():
        new = a["quotes"].get(call_id)
        if not _is_offer(new) or first["cap_krw"] is not None and new["fare_krw"] > first["cap_krw"]:
            return None
        reasons = [name for name, is_worse in (("FARE_INCREASED", new["fare_krw"] > first["fare_krw"]),
                                               ("ARRIVAL_DELAYED", new["arrival_at"] > first["arrival_at"])) if is_worse]
        parties[call_id] = {"rep_id": first["rep_id"], "fare_krw": new["fare_krw"], "arrival_at": new["arrival_at"], "reasons": reasons}
    return {"zone_id": a["zone_id"], "bay_id": a["bay_id"], "pickup_at": a["pickup_at"], "valid_until": a["valid_until"], "parties": parties}


def _is_closed(controls: list, zone_id: str, start_at: datetime, end_at: datetime) -> bool:
    return is_blocked({"blocked": [(c["starts_at"], c["ends_at"]) for c in controls if c["zone_id"] == zone_id]}, start_at, end_at)


def _is_offer(value) -> bool:
    return isinstance(value, Mapping) and _is_count(value.get("fare_krw")) and _is_time(value.get("arrival_at"))


def _is_count(value) -> bool:
    return type(value) is int and value >= 0


def _is_time(value) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def _is_span(start, end) -> bool:
    return _is_time(start) and _is_time(end) and start < end


def _need(is_true: bool) -> None:
    if not is_true:
        raise ValueError


def _stop(state: str, reason: str, kept: dict | None = None, basis: dict | None = None) -> Judgement:
    return Judgement(state, reason, {}, kept or {}, [], basis)
