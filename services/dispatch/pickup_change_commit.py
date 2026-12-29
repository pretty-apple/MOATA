"""승차장 변경안을 확정해도 되는지와, 확정할 때 옮기고 거둘 것을 정한다 (#363). DB를 읽거나 쓰지 않는다.

변경안(#361)과 응답(#362)의 저장 계약은 아직 없다. 저장하는 쪽이 생기면 잠금 안에서 아래 모양으로 다시 읽어 부르고,
COMMIT의 plan을 한 트랜잭션에 반영하며 알림은 (change_id, version)에 한 번만 낸다.

proposal = {change_id, version, trip_id, trip_version, driver_id, expires_at, affected_calls, consent_calls,
            new: {zone_id, pickup_point_id, bay_id, pickup_at, end_at}, driver_decision, rep_decisions: {호출: 결정}}
  탑승 상태는 trip_passengers.status다. 승객 행은 대표만 있을 수 있어 좌석은 headcounts로 센다.
  결정은 ACCEPTED, DECLINED 계열, 아직 없으면 None. consent_calls는 #360이 고른 재동의 대상이다.
current = {latest_version, committed_version, trip: {trip_id, version, status, driver_id}, passengers: {호출: {참여자: 탑승 상태}},
           seats, headcounts: {호출: 예약 실인원}, has_boarding: 운행의 누구든 탄 이력(boarded_at), is_blocked, is_bay_free, is_driver_available, is_fare_kept: {호출: bool}}
"""
from collections.abc import Mapping
from datetime import datetime
from typing import NamedTuple

NEW = ("zone_id", "pickup_point_id", "bay_id", "pickup_at", "end_at")
ON_BOARD = ("BOARDED", "ALIGHTED")
BEFORE_BOARDING = ("WAITING", "CHECKED_IN", "PIN_VERIFIED", "RECHECK")
KNOWN = (*BEFORE_BOARDING, *ON_BOARD, "NO_SHOW")


class Decision(NamedTuple):
    action: str  # COMMIT, REPLAY, WAIT, REFUSE
    reason: str | None = None
    plan: dict | None = None


def judge(proposal: Mapping, current: Mapping, now: datetime) -> Decision:
    try:
        return _judge(proposal, current, now)
    except (AttributeError, KeyError, TypeError, ValueError):
        return Decision("REFUSE", "BASIS_INSUFFICIENT")


def _judge(proposal: Mapping, current: Mapping, now: datetime) -> Decision:
    version, affected, consent = proposal["version"], proposal["affected_calls"], proposal["consent_calls"]
    if current["committed_version"] == version and _is_name(proposal["change_id"]):
        return Decision("REPLAY")
    new, trip, passengers = {name: proposal["new"][name] for name in NEW}, current["trip"], current["passengers"]
    moments = (now, proposal["expires_at"], new["pickup_at"], new["end_at"])
    headcounts = current["headcounts"]
    if (not all(map(_is_name, (proposal["change_id"], new["zone_id"], new["pickup_point_id"], new["bay_id"])))
            or set(headcounts) != set(passengers)
            or any(type(headcounts.get(i)) is not int or headcounts[i] < max(len(people), 1) for i, people in passengers.items())
            or type(current["has_boarding"]) is not bool or any(status not in KNOWN for p in passengers.values() for status in p.values())
            or not affected or not set(consent) <= set(affected) or any(not passengers.get(i) for i in affected)
            or any(m.utcoffset() is None for m in moments) or type(current["seats"]) is not int
            or any(type(current[name]) is not bool for name in ("is_blocked", "is_bay_free", "is_driver_available"))):
        return Decision("REFUSE", "BASIS_INSUFFICIENT")
    answers = [proposal["driver_decision"], *(proposal["rep_decisions"].get(i) for i in consent)]
    if reason := _closed(proposal, current, trip, answers, now):
        return Decision("REFUSE", reason)
    # 동의를 기다리기 전에도, 확정 직전에도 옮기지 않는 일행까지 본다. 임시 칸 반환은 #364가 한다
    if current["has_boarding"] or any(status in ON_BOARD for p in passengers.values() for status in p.values()):
        return Decision("REFUSE", "BOARDED")
    states = [status for i in affected for status in passengers[i].values()]
    if any(status not in BEFORE_BOARDING for status in states):
        return Decision("REFUSE", "PASSENGER_STATE")
    if answers[0] is None:
        return Decision("WAIT", "AWAITING_DRIVER")
    if None in answers:
        return Decision("WAIT", "AWAITING_REP")

    fares = [current["is_fare_kept"][i] for i in affected]
    if any(type(kept) is not bool for kept in fares):
        return Decision("REFUSE", "BASIS_INSUFFICIENT")
    riders = sum(headcounts[i] for i in passengers)
    for failed, reason in (
            (current["seats"] < riders, "NO_SEAT"), (current["is_blocked"], "CONTROLLED"), (not current["is_bay_free"], "BAY_TAKEN"),
            (not current["is_driver_available"], "DRIVER_UNAVAILABLE"), (not all(fares), "FARE_CHANGED"),
            (new["pickup_at"] <= now or new["end_at"] <= new["pickup_at"], "PICKUP_PASSED")):
        if failed:
            return Decision("REFUSE", reason)
    return Decision("COMMIT", plan={
        "change_id": proposal["change_id"], "version": version, "trip_id": trip["trip_id"], "new": new,
        # 옮기는 일행의 체크인·PIN·연락 권한만 거둔다
        "revoke_participants": sorted(p for i in affected for p in passengers[i]),
        "kept_calls": sorted(set(passengers) - set(affected))})


def _closed(proposal: Mapping, current: Mapping, trip: Mapping, answers: list, now: datetime) -> str | None:
    """답을 더 기다려도 확정할 수 없는 사유."""
    if current["latest_version"] != proposal["version"]:
        return "SUPERSEDED"
    if trip["trip_id"] != proposal["trip_id"] or trip["status"] not in ("ASSIGNED", "IN_PROGRESS"):
        return "TRIP_ENDED"
    if trip["version"] != proposal["trip_version"]:
        return "TRIP_CHANGED"
    if trip["driver_id"] != proposal["driver_id"]:
        return "DRIVER_CHANGED"
    if now >= proposal["expires_at"]:
        return "EXPIRED"
    if answers[0] not in (None, "ACCEPTED"):
        return "DRIVER_REJECTED"
    if any(a not in (None, "ACCEPTED") for a in answers[1:]):
        return "REP_REJECTED"
    return None


def _is_name(value) -> bool:
    return isinstance(value, str) and bool(value.strip())
