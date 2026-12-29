"""확정하지 못한 승차장 변경안을 어떻게 정리할지 정한다 (#364). DB를 읽거나 쓰지 않고 승객의 신청을 지우지 않는다.

확정은 #363이 맡는다. 마감에 닿은 뒤의 수락은 확정하지 못하므로 여기서 만료로 정리한다. 저장 계약(#361·#362)이 생기면
잠금 안에서 다시 읽어 부르고, plan의 해제와 후속을 (change_id, version)에 한 번만 반영한다.
차량 고장과 승객 자진 취소는 기존 경로가 처리하며 여기서는 이 변경안의 임시 점유만 푼다.

proposal = {change_id, version, trip_id, driver_id, expires_at, affected_calls, consent_calls, driver_decision, rep_decisions}
current = {latest_version, committed_version, recovered_version, trip: {trip_id, status, driver_id},
           passengers: {호출: {참여자: 탑승 상태}}, change_holds: [이 변경안이 잡은 임시 점유], is_old_point_blocked}
"""
from collections.abc import Mapping
from datetime import datetime
from typing import NamedTuple

ON_BOARD = ("BOARDED", "ALIGHTED")
BEFORE_BOARDING = ("WAITING", "CHECKED_IN", "PIN_VERIFIED", "RECHECK")
REFUSED = ("DECLINED", "REJECTED")  # 저장값과 요청 본문값
ANSWERS = (None, "ACCEPTED", *REFUSED)


class Decision(NamedTuple):
    action: str  # NONE, REPLAY, WAIT, RELEASE_ONLY, FIND_OTHER_CAR, OFFER_REASSIGN_OR_CANCEL, BLOCKED
    reason: str | None = None
    plan: dict | None = None


def judge(proposal: Mapping, current: Mapping, now: datetime) -> Decision:
    try:
        return _judge(proposal, current, now)
    except (AttributeError, KeyError, TypeError, ValueError):
        return Decision("BLOCKED", "BASIS_INSUFFICIENT")


def _judge(proposal: Mapping, current: Mapping, now: datetime) -> Decision:
    version, affected, consent = proposal["version"], proposal["affected_calls"], proposal["consent_calls"]
    change_id = proposal["change_id"]
    if current["committed_version"] == version:
        return Decision("NONE")
    if current["recovered_version"] == version:
        return Decision("REPLAY")
    trip, passengers, holds = current["trip"], current["passengers"], current["change_holds"]
    blocked, until = current["is_old_point_blocked"], proposal["expires_at"]
    if (not change_id or not affected or not set(consent) <= set(affected) or any(not passengers.get(i) for i in affected)
            or not isinstance(holds, list) or type(blocked) is not bool or now.utcoffset() is None or until.utcoffset() is None):
        return Decision("BLOCKED", "BASIS_INSUFFICIENT")

    answers = [proposal["rep_decisions"].get(i) for i in consent]
    states = [status for i in affected for status in passengers[i].values()]

    def settle(action, reason, calls=(), driver=None):
        return Decision(action, reason, {"change_id": change_id, "version": version, "release_holds": list(holds),
                                         "excluded_driver": driver, "calls": sorted(calls), "stop_old_guidance": blocked})
    for moved, reason in (
            (current["latest_version"] != version, "SUPERSEDED"),
            (trip["trip_id"] != proposal["trip_id"] or trip["status"] not in ("ASSIGNED", "IN_PROGRESS"), "TRIP_ENDED"),
            (trip["driver_id"] != proposal["driver_id"], "DRIVER_CHANGED"),
            (any(status in ON_BOARD for status in states), "BOARDED")):
        if moved:
            return settle("RELEASE_ONLY", reason)
    if (any(status not in (*BEFORE_BOARDING, "NO_SHOW") for status in states)
            or any(answer not in ANSWERS for answer in (proposal["driver_decision"], *answers))):
        return Decision("BLOCKED", "BASIS_INSUFFICIENT")
    # 응답 시각이 없어 순서를 알 수 없으므로 대표 거절과 만료를 기사 거절보다 먼저 본다
    if any(answer in REFUSED for answer in answers):
        ended = "OFFER_REASSIGN_OR_CANCEL", "REP_REJECTED", None
    elif now >= until:
        ended = "OFFER_REASSIGN_OR_CANCEL", "EXPIRED", None
    elif proposal["driver_decision"] in REFUSED:
        ended = "FIND_OTHER_CAR", "DRIVER_REJECTED", proposal["driver_id"]
    else:
        return Decision("WAIT")
    if "NO_SHOW" in states:  # 미탑승으로 끝난 일행은 다시 요청하지 않는다
        return settle("RELEASE_ONLY", "PASSENGER_STATE")
    action, reason, driver = ended
    return settle(action, reason, affected, driver)
