"""예약 작업 한 건을 견적·정차 칸 확보에 넘겨도 되는지 판정한다 (#347). 읽기·저장·확보·기사 요청은 하지 않는다.

좌석 수(#345)와 비용·구역·칸 상태는 부르는 쪽이 확인해 준다. 확보의 유효기간은 확보할 때 정하며 승차 시각과 다르다.
should_release는 이 예약 버전이 더는 확보될 수 없어 작업 소유권을 풀어야 한다는 뜻이다.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from dispatch import rules

TAXI_TYPES = ("MEDIUM", "DELUXE")
LIVE = {"DRIVER_PENDING": ("PROVISIONAL",), "CONFIRMED": ("CONFIRMED", "BOARDED", "NO_SHOW", "COMPLETED")}
LEAD = timedelta(minutes=10)  # 시연 설정. #343 등록과 같다
FINAL = ("PICKUP_PASSED", "UNSUPPORTED_VEHICLE", "OVER_CAPACITY")


@dataclass(frozen=True)
class Fixed:
    """작업을 등록할 때 굳힌 것."""
    call_id: str
    call_version: int
    job_id: str
    scheduled_at: datetime
    search_from: datetime
    search_until: datetime
    headcount: int
    taxi_type: str
    generation: int  # 등록 전 dispatch_generation. 등록하면 하나 오른다


@dataclass(frozen=True)
class Proposal:
    job_id: str
    status: str
    expires_at: datetime
    has_acceptance: bool  # ACCEPTED 기사 응답이나 운행 기록


@dataclass(frozen=True)
class Call:
    """지금 저장된 값."""
    job_id: str | None
    status: str
    version: int
    route_version: int
    policy_id: str
    participant_id: str
    proposal: Proposal | None
    generation: int
    scheduled_at: datetime | None


@dataclass(frozen=True)
class Facts:
    seats: int
    has_route: bool
    cost_valid_until: datetime
    is_zone_open: bool
    is_bay_free: bool


@dataclass(frozen=True)
class Decision:
    action: str  # ASK_QUOTE, SECURE, REPLAY, REJECT
    reason: str | None = None
    should_release: bool = False


def decide(fixed: Fixed, call: Call, facts: Facts, candidate: dict, quote: dict | None, *, now: datetime) -> Decision:
    if call.proposal:
        return _resume(fixed, call, now)
    if error := _find_obstacle(fixed, call, facts, now):
        return Decision("REJECT", error, error in FINAL)
    if not _is_built_for(candidate, fixed, call):
        return Decision("REJECT", "CANDIDATE_MISMATCH")
    if quote is None:
        return Decision("ASK_QUOTE")
    party = {"policy_id": call.policy_id, "agreed_cap": None, "participants": [call.participant_id]}
    error = rules.check_quote(candidate, {fixed.call_id: party}, quote, now)
    return Decision("REJECT", error) if error else Decision("SECURE")


def _resume(fixed: Fixed, call: Call, now: datetime) -> Decision:
    """이미 만든 제안. 승차 시각 전의 살아 있는 기사 대기와 확정만 재생한다. 확정은 시각이 지나도 지킨다."""
    held = call.proposal
    if held.job_id != fixed.job_id:
        return Decision("REJECT", "CALL_OWNED")
    if (call.version, call.scheduled_at) != (fixed.call_version, fixed.scheduled_at):
        return Decision("REJECT", "STATE_MISMATCH")
    # 확정은 수락 근거가 있어야 하고, 확정이 아닌데 근거가 있으면 어느 쪽도 추정하지 않는다
    if held.has_acceptance is not (held.status == "CONFIRMED"):
        return Decision("REJECT", "STATE_MISMATCH")
    if held.status == "CLOSED":
        return Decision("REJECT", "PROPOSAL_CLOSED")
    if call.status not in LIVE.get(held.status, ()):
        return Decision("REJECT", "STATE_MISMATCH")
    if held.status == "DRIVER_PENDING" and now >= fixed.scheduled_at:
        # 잠금 근거로 미수락이 확실할 때만 여기 온다. 어긋난 구간의 작업은 풀지 않는다
        return Decision("REJECT", "PICKUP_PASSED", True) if _is_window(fixed) else Decision("REJECT", "STALE_WINDOW")
    if held.status == "DRIVER_PENDING" and now >= held.expires_at:
        return Decision("REJECT", "PROPOSAL_EXPIRED")
    return Decision("REPLAY")


def _find_obstacle(fixed: Fixed, call: Call, facts: Facts, now: datetime) -> str | None:
    if (call.status, call.version, call.scheduled_at) != ("REQUESTED", fixed.call_version, fixed.scheduled_at):
        return "CALL_CHANGED"
    if call.job_id != fixed.job_id:
        return "STALE_JOB"
    if call.generation != fixed.generation + 1:
        return "CALL_CHANGED"
    if not _is_window(fixed):
        return "STALE_WINDOW"
    if now < fixed.search_from:
        return "SEARCH_NOT_OPEN"
    if now >= fixed.scheduled_at:
        return "PICKUP_PASSED"
    if fixed.taxi_type not in TAXI_TYPES:
        return "UNSUPPORTED_VEHICLE"
    if fixed.headcount > facts.seats:
        return "OVER_CAPACITY"
    if not facts.has_route:
        return "NO_ROUTE"
    if now >= facts.cost_valid_until:
        return "COST_STALE"
    if not facts.is_zone_open:
        return "ZONE_BLOCKED"
    return None if facts.is_bay_free else "BAY_TAKEN"


def stamp(at: datetime) -> str:
    """예약 후보의 시각 표기. 초 아래를 자르면 승차 준비 전 시각이 된다. 초 단위면 utc_z와 같다."""
    return at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _is_window(fixed: Fixed) -> bool:
    """탐색 구간은 최신 승차 시각 T의 [T-LEAD, T)뿐이다."""
    return (fixed.search_from, fixed.search_until) == (fixed.scheduled_at - LEAD, fixed.scheduled_at)


def _is_built_for(candidate: dict, fixed: Fixed, call: Call) -> bool:
    try:
        return (candidate["calls"] == [{"call_id": fixed.call_id, "version": fixed.call_version, "party_route_version": call.route_version}]
                and candidate["seat_count"] == fixed.headcount and candidate["route_plan"]["pickup_at"] == stamp(fixed.scheduled_at))
    except (KeyError, TypeError):
        return False
