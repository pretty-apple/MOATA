"""배차 전 호출 방식 전환의 읽기 전용 판정과 최초 대기 마감 검증.

기존 기능 97의 두 조합(외부 동승 → 혼자 타기·일행 전용)만 연다. DB를 읽거나 쓰지 않는다.
실행하는 쪽(#302)은 잠금 안에서 자료를 다시 읽어 판정한다. 회원 제재·미수금·세션은 접수 검사의 몫이라 여기서 보지 않는다.

facts = {"call": repository.load_calls의 한 줄,
         "history": [부모 호출, 그 부모, …]  # 같은 모양에 "ended"(부모를 끝낸 call_events 한 줄, call_id 포함)를 더한다. 최초 호출까지 모두 준다
         "has_follow_up" | "has_driver_request" | "has_hold" | "has_trip": bool,
         "route": None | {"route_plan_id", "status", "route_version", "taxi_type", "confirmed_ids": [경로를 확인한 participant_id]}}
"""
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import NamedTuple

HEADCOUNTS = {("EXTERNAL_POOL", "SOLO"): (1,), ("EXTERNAL_POOL", "PARTY_ONLY"): (2,)}  # 외부 동승은 2명까지다
FLAGS = ("has_follow_up", "has_driver_request", "has_hold", "has_trip")


class Verdict(NamedTuple):
    allowed: bool
    reason: str | None  # NOT_REPRESENTATIVE, STATE_CHANGED, OCCUPIED, WAIT_EXPIRED, TARGET_INELIGIBLE, BASIS_INSUFFICIENT
    basis: dict | None


def judge(facts: Mapping, member_id: str | None, target_mode: str, now: datetime) -> Verdict:
    try:
        return _judge(facts, member_id, target_mode, now)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return _refuse("BASIS_INSUFFICIENT")  # 빠지거나 모양이 다른 근거로는 허용하지 않는다


def original_deadline(call: Mapping, history: Sequence[Mapping]) -> datetime | None:
    """이 호출이 지켜야 하는 최초 절대 마감. 근거를 끝까지 확인하지 못하면 None.

    MODE_CHANGED로 끝난 부모만 마감을 물려준다. 그 밖의 재예약과 최초 호출은 접수 시각 + 정수 분이어야 한다.
    """
    try:
        return _trace(call, history)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def _trace(call: Mapping, history: Sequence[Mapping]) -> datetime | None:
    deadline, seen, child = call["wait_limit_at"], {call["call_id"]}, call
    if not _is_aware(deadline) or not _is_minutes(call["limits"]["wait_limit"]):
        return None
    for parent in history:
        ended = parent["ended"]
        if child["parent_call_id"] != parent["call_id"] or parent["call_id"] in seen or not ended:
            return None
        at = ended["occurred_at"]
        if (ended["call_id"] != parent["call_id"] or ended["after_status"] != parent["status"]
                or not parent["requested_at"] <= at <= child["requested_at"]):
            return None  # 종료 기록이 이 부모의 것이 아니거나 부모·자식과 어긋난다
        if ended["reason"] != "MODE_CHANGED":  # 일반 재예약. 여기부터는 이 child의 마감이다
            return deadline if parent["status"] in ("CANCELED", "UNMATCHED") and _is_first(child) else None
        if ((parent["status"], ended["before_status"]) != ("CANCELED", "REQUESTED")
                or parent["wait_limit_at"] != deadline or at >= deadline or child["requested_at"] != at
                or _riders(parent) != _riders(child)):
            return None
        seen.add(parent["call_id"])
        child = parent
    return deadline if child["parent_call_id"] is None and _is_first(child) else None


def _judge(facts: Mapping, member_id: str | None, target_mode: str, now: datetime) -> Verdict:
    call = facts["call"]
    reps = [p["member_id"] for p in call["people"] if p["participant_id"] == call["rep_id"]]
    if not member_id or reps != [member_id]:
        return _refuse("NOT_REPRESENTATIVE")  # 다른 사람에게는 호출의 상태를 알려 주지 않는다
    flags = [facts[name] for name in FLAGS]
    if any(not isinstance(flag, bool) for flag in flags) or not _is_aware(now):
        return _refuse("BASIS_INSUFFICIENT")
    has_follow_up, has_driver_request, has_hold, has_trip = flags
    limits, people = call["limits"], call["people"]
    headcount = limits["headcount"]
    if call["status"] != "REQUESTED" or call["scheduled_at"] is not None or has_follow_up or headcount != len(people):
        return _refuse("STATE_CHANGED")
    if call["active_proposal_id"] is not None or has_driver_request or has_hold or has_trip:
        return _refuse("OCCUPIED")
    deadline = original_deadline(call, facts["history"])
    if deadline is None:
        return _refuse("BASIS_INSUFFICIENT")
    if now >= deadline:
        return _refuse("WAIT_EXPIRED")

    # 새 호출이 접수 조건을 통과하는 조합만 받는다. 혼자 타기와 일행 전용 모두 중형 카드·경유 없음인 외부 동승에서 온다
    route = facts.get("route")
    if (headcount not in HEADCOUNTS.get((call["mode"], target_mode), ()) or limits["taxi_type"] != "MEDIUM"
            or call["payment_type"] != "CARD" or call["via"] is not None):
        return _refuse("TARGET_INELIGIBLE")
    ids = sorted(p["participant_id"] for p in people)
    if target_mode == "PARTY_ONLY" and not (
            route and isinstance(route["route_plan_id"], str) and route["route_plan_id"] and route["status"] == "CONFIRMED" and route["route_version"] == call["route_version"] and route["taxi_type"] == limits["taxi_type"]
            and sorted(route["confirmed_ids"]) == ids and all(p["status"] == "ACTIVE" and p["phone_verified"] is True for p in people)):
        return _refuse("TARGET_INELIGIBLE")

    conditions = {name: limits[name] for name in ("taxi_type", "zone_id", "ready_at", "walk_limit", "detour_limit", "gender_rule", "max_size", "wait_limit")}
    conditions |= {"payment_type": call["payment_type"], "route_plan_id": route["route_plan_id"] if target_mode == "PARTY_ONLY" else None}
    return Verdict(True, None, {
        **{name: call[name] for name in ("call_id", "status", "version", "state_version", "route_version", "dispatch_generation", "rep_id")},
        "participant_ids": ids, "headcount": headcount, "from_mode": call["mode"], "target_mode": target_mode,
        "conditions": conditions, "wait_limit_at": deadline})


def _refuse(reason: str) -> Verdict:
    return Verdict(False, reason, None)


def _is_aware(moment) -> bool:
    return isinstance(moment, datetime) and moment.utcoffset() is not None


def _is_minutes(value) -> bool:
    return type(value) is int and value > 0


def _is_first(call: Mapping) -> bool:
    """접수 검사와 같은 기준: 마감 = 접수 시각 + 동의한 정수 분."""
    minutes = call["limits"]["wait_limit"]
    return _is_minutes(minutes) and call["wait_limit_at"] == call["requested_at"] + timedelta(minutes=minutes)


def _riders(call: Mapping) -> tuple[list[str], int]:
    """참여자 ID는 전환할 때 새로 생기므로 회원과 실제 인원으로 비교한다."""
    return sorted(p["member_id"] for p in call["people"]), call["limits"]["headcount"]
