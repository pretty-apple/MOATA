"""단독 예약 한 건의 기사를 지금 찾을 수 있는지 보는 읽기 전용 판정 (#341).

탐색 시작과 마감은 정책이 정해 넘긴 값만 쓴다. 선행 시간은 아직 정해지지 않았고, 신청 최소 10분이나 승차 준비 시각을 대신 쓰지 않는다.
저장·작업 등록(#343)은 하지 않으며 지난 예약의 무료 종료(#337)와 별개다.

reservation = {"call_id", "version", "dispatch_generation", "status", "mode", "taxi_type", "scheduled_at",
               "dispatch_job_id", "active_proposal_id", "has_hold", "has_assignment"}  # 지금 저장된 값
window = 정책이 이 예약 버전·세대로 계산한 {"call_id", "version", "dispatch_generation", "opens_at", "closes_at"}. 정책이 없으면 None
"""
from collections.abc import Mapping
from datetime import datetime
from typing import NamedTuple

TAXI_TYPES = ("MEDIUM", "DELUXE")  # 일반·모범
SAME = ("call_id", "version", "dispatch_generation")


class Window(NamedTuple):
    call_id: str
    version: int
    opens_at: datetime
    closes_at: datetime


class Eligibility(NamedTuple):
    state: str  # WAITING, OPEN(opens_at 이상 closes_at 미만), CLOSED, EXCLUDED
    reason: str | None  # EXCLUDED일 때만
    window: Window | None  # EXCLUDED가 아닐 때만. #343은 OPEN일 때 등록하고 저장 직전에 다시 판정한다
    basis: dict | None  # {"dispatch_generation", "scheduled_at"}


def judge(reservation: Mapping, window: Mapping | None, now: datetime) -> Eligibility:
    try:
        return _judge(reservation, window, now)
    except (AttributeError, KeyError, TypeError):
        return _exclude("BASIS_INSUFFICIENT")


def _judge(reservation: Mapping, window: Mapping | None, now: datetime) -> Eligibility:
    call_id, version, generation = (reservation[name] for name in SAME)
    scheduled_at, held, assigned = reservation["scheduled_at"], reservation["has_hold"], reservation["has_assignment"]
    if (not (isinstance(call_id, str) and call_id) or type(version) is not int or version < 1
            or type(generation) is not int or generation < 0 or not isinstance(held, bool) or not isinstance(assigned, bool)
            or now.utcoffset() is None or scheduled_at is not None and scheduled_at.utcoffset() is None):
        return _exclude("BASIS_INSUFFICIENT")
    if reservation["mode"] != "SOLO":
        return _exclude("NOT_SOLO")
    if scheduled_at is None:
        return _exclude("NOT_RESERVATION")
    if reservation["status"] != "REQUESTED":
        return _exclude("NOT_REQUESTED")
    if reservation["taxi_type"] not in TAXI_TYPES:
        return _exclude("UNSUPPORTED_VEHICLE")
    if reservation["dispatch_job_id"] is not None or reservation["active_proposal_id"] is not None or held or assigned:
        return _exclude("ALREADY_OWNED")
    if window is None:
        return _exclude("POLICY_UNDECIDED")
    given = [window[name] for name in SAME]
    if given != [call_id, version, generation] or any(type(x) is not int for x in given[1:]):
        return _exclude("STALE_BASIS")
    opens_at, closes_at = window["opens_at"], window["closes_at"]
    if not (_is_aware(opens_at) and _is_aware(closes_at) and opens_at < closes_at):
        return _exclude("INVALID_WINDOW")
    state = "WAITING" if now < opens_at else "OPEN" if now < closes_at else "CLOSED"
    return Eligibility(state, None, Window(call_id, version, opens_at, closes_at),
                       {"dispatch_generation": generation, "scheduled_at": scheduled_at})


def _is_aware(value) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def _exclude(reason: str) -> Eligibility:
    return Eligibility("EXCLUDED", reason, None, None)
