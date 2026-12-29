"""일행 전용 한 호출을 견적·확보에 넘겨도 되는지 판정한다 (#299). 읽기·저장·기사 요청은 하지 않는다.

대표 동의(P08) 없이 바로 기사를 찾는 흐름이라 대표 응답 대기 상태는 있을 수 없다.
확인한 참여자와 하차 순서가 그대로일 때만 넘긴다. 칸·차 경합은 기존 확보 경로가 잠금 안에서 본다.
"""
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from dispatch import quoting, rules


@dataclass(frozen=True)
class Fixed:
    """작업을 등록할 때 굳힌 것. stops는 하차 순서대로의 참여자 묶음이다."""
    call_id: str
    call_version: int
    route_version: int
    stops: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class Proposal:
    job_id: str
    status: str
    expires_at: datetime


@dataclass(frozen=True)
class Call:
    """지금 저장된 값. confirmed는 지금 경로 버전을 확인한 참여자다."""
    job_id: str | None
    status: str
    mode: str
    call_version: int
    route_version: int
    headcount: int
    participants: frozenset[str]
    confirmed: frozenset[str]
    wait_limit_at: datetime
    policy_id: str
    agreed_cap: int | None
    is_reserved: bool
    proposal: Proposal | None


@dataclass(frozen=True)
class Decision:
    action: str  # ASK_QUOTE, SECURE, REPLAY, REJECT
    reason: str | None = None


def decide(fixed: Fixed, call: Call, candidate: dict, quote: dict | None, *, job_id: str, cost_valid_until: datetime, now: datetime) -> Decision:
    if call.proposal:
        return _resume(call, job_id, now)
    if error := _find_change(fixed, call, job_id, cost_valid_until, now):
        return Decision("REJECT", error)
    if not _is_built_for(candidate, fixed, call):
        return Decision("REJECT", "ORDER_MISMATCH")
    if quote is None:
        return Decision("ASK_QUOTE")
    party = {"policy_id": call.policy_id, "agreed_cap": call.agreed_cap, "participants": sorted(call.participants)}
    error = rules.check_quote(candidate, {fixed.call_id: party}, quote, now)
    return Decision("REJECT", error) if error else Decision("SECURE")


def _resume(call: Call, job_id: str, now: datetime) -> Decision:
    """이미 확보한 제안. 살아 있는 기사 대기와 확정만 재생하고, 나머지는 다시 확보하지 않는다."""
    held = call.proposal
    if held.job_id != job_id:
        return Decision("REJECT", "CALL_OWNED")
    if held.status == "REP_PENDING":
        return Decision("REJECT", "REP_STAGE_NOT_ALLOWED")
    if held.status == "CLOSED":
        return Decision("REJECT", "PROPOSAL_CLOSED")
    live = {"DRIVER_PENDING": ("PROVISIONAL",), "CONFIRMED": ("CONFIRMED", "BOARDED", "NO_SHOW", "COMPLETED")}
    if call.status not in live.get(held.status, ()):
        return Decision("REJECT", "STATE_MISMATCH")
    if held.status == "DRIVER_PENDING" and now >= held.expires_at:  # 확정은 기한이 없다
        return Decision("REJECT", "PROPOSAL_EXPIRED")
    return Decision("REPLAY")


def is_same_ride(fixed: Fixed, dropoffs: Sequence[Sequence[str]]) -> bool:
    """운행의 하차 순서별 참여자가 확인한 순서와 같은지. 같은 곳에서 내리는 사람끼리의 순서는 보지 않는다."""
    return _is_order(fixed.stops) and [sorted(x) for x in dropoffs] == [sorted(x) for x in fixed.stops]


def _is_order(stops: Sequence[Sequence[str]]) -> bool:
    """정차가 하나 이상이고 빈 정차 없이 참여자가 한 번씩 나온다."""
    riders = [who for stop in stops for who in stop]
    return bool(stops) and all(stops) and len(set(riders)) == len(riders)


def _find_change(fixed: Fixed, call: Call, job_id: str, cost_valid_until: datetime, now: datetime) -> str | None:
    if call.job_id != job_id:
        return "STALE_JOB"
    if call.mode != "PARTY_ONLY":
        return "NOT_PARTY_ONLY"
    if call.is_reserved:
        return "RESERVATION_CALL"
    if (call.status, call.call_version, call.route_version) != ("REQUESTED", fixed.call_version, fixed.route_version):
        return "CALL_CHANGED"
    if not _is_order(fixed.stops):
        return "ORDER_MISMATCH"
    riders = [who for stop in fixed.stops for who in stop]
    if set(riders) != call.participants or call.headcount != len(riders):
        return "PARTY_CHANGED"
    if len(riders) > quoting.SEATS:
        return "UNSUPPORTED_VEHICLE"
    if call.confirmed != call.participants:
        return "CONFIRMATION_WITHDRAWN"
    if now >= call.wait_limit_at:
        return "WAIT_EXPIRED"
    return "COST_STALE" if now >= cost_valid_until else None


def _is_built_for(candidate: dict, fixed: Fixed, call: Call) -> bool:
    try:
        stops = candidate["route_plan"]["stops"]
        return (candidate["calls"] == [{"call_id": fixed.call_id, "version": fixed.call_version, "party_route_version": fixed.route_version}]
                and candidate["seat_count"] == call.headcount
                and [s["sequence"] for s in stops] == list(range(1, len(stops) + 1))
                and is_same_ride(fixed, [s["alight"] for s in stops]))
    except (KeyError, TypeError):
        return False
