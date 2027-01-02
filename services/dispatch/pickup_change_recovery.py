"""통제된 승차 지점을 바꾸지 못한 운행을 어떻게 정리할지 정한다 (#364). DB를 읽거나 쓰지 않고 승객의 신청을 지우지 않는다.

진입은 둘이다. 저장한 변경안(#361)이 있으면 그 close_reason으로 가르고, 탑승자가 있어 변경안을 만들지 않은 운행은 proposal=None으로 부른다.
확정은 #363이 맡는다. 잠금 안에서 다시 읽어 부르고, plan은 key(운행·원확정·통제)와 호출마다 한 번만 반영한다.
탄 일행, 원운행과 기사, 기존 권한은 plan에 넣지 않으며 그대로 둔다. 일행은 나누지 않는다.

proposal = None | {change_id, version, trip_id, prior_proposal_id, driver_id, control_id,
                   close_reason: None | NO_DRIVER | REP_REJECTED | REP_TIMEOUT | RECHECK_FAILED | CALL_CANCELED}
current = {latest_version, committed_version, recovered_version,  # 변경안이 없으면 읽지 않는다
           control: {control_id, is_active: 원 승차 지점을 막고 있는가}, trip: {trip_id, status, driver_id, final_proposal_id},
           affected_calls, passengers: {호출: {참여자: 탑승 상태}} (운행 전체), has_boarding: 누구든 탄 이력(boarded_at),
           boarded_calls: [그 이력이 있는 호출],  # 탑승이 있는데 비었으면 누군지 몰라 아무도 다시 요청하지 않는다
           change_holds: [이 변경안이 잡은 임시 점유], recovered_calls: [이 key로 이미 정리한 호출]}
"""
from collections.abc import Mapping
from typing import NamedTuple

ON_BOARD = ("BOARDED", "ALIGHTED")
BEFORE_BOARDING = ("WAITING", "CHECKED_IN", "PIN_VERIFIED", "RECHECK")
KNOWN = (*BEFORE_BOARDING, *ON_BOARD, "NO_SHOW")
CLOSED = {"NO_DRIVER": "FIND_OTHER_CAR", "REP_REJECTED": "OFFER_REASSIGN_OR_CANCEL", "REP_TIMEOUT": "OFFER_REASSIGN_OR_CANCEL",
          "RECHECK_FAILED": "OFFER_REASSIGN_OR_CANCEL", "CALL_CANCELED": "RELEASE_ONLY"}


class Decision(NamedTuple):
    action: str  # NONE, REPLAY, WAIT, RELEASE_ONLY, STOP_GUIDANCE, FIND_OTHER_CAR, OFFER_REASSIGN_OR_CANCEL, BLOCKED
    reason: str | None = None
    plan: dict | None = None


def judge(proposal: Mapping | None, current: Mapping) -> Decision:
    try:
        return _judge(proposal, current)
    except (AttributeError, KeyError, TypeError, ValueError):
        return Decision("BLOCKED", "BASIS_INSUFFICIENT")


def _judge(proposal: Mapping | None, current: Mapping) -> Decision:
    if proposal is not None:
        if current["committed_version"] == proposal["version"]:
            return Decision("NONE")
        if current["recovered_version"] == proposal["version"]:
            return Decision("REPLAY")
    control, trip, passengers = current["control"], current["trip"], current["passengers"]
    affected, done = current["affected_calls"], current["recovered_calls"]
    states = [status for p in passengers.values() for status in p.values()]
    key = {"trip_id": trip["trip_id"], "final_proposal_id": trip["final_proposal_id"], "control_id": control["control_id"]}
    if (not all(key.values()) or type(control["is_active"]) is not bool or type(current["has_boarding"]) is not bool
            or not affected or any(not passengers.get(i) for i in affected) or any(s not in KNOWN for s in states)
            or not isinstance(done, list) or not isinstance(current["boarded_calls"], list)
            or any(i not in passengers for i in current["boarded_calls"])):
        return Decision("BLOCKED", "BASIS_INSUFFICIENT")
    boarded = set(current["boarded_calls"])
    on_board = {i for i, p in passengers.items() if any(s in ON_BOARD for s in p.values())}
    has_boarding = current["has_boarding"] or bool(boarded or on_board)
    is_unattributed = has_boarding and not boarded
    is_riding = trip["status"] in ("ASSIGNED", "IN_PROGRESS")
    # 탄 사람이 있는 호출과 미탑승으로 끝난 호출은 다시 요청하지 않는다
    waiting = [] if is_unattributed else [
        i for i in affected if i not in boarded and all(s in BEFORE_BOARDING for s in passengers[i].values())]
    calls = sorted(set(waiting) - set(done))
    why_boarded = "BOARDING_UNATTRIBUTED" if is_unattributed else "BOARDED"

    if proposal is None:
        # 제안이 없다는 것만으로는 복구하지 않는다
        if not (control["is_active"] and is_riding and has_boarding):
            return Decision("NONE")
        if waiting and not calls:
            return Decision("REPLAY")
        plan = {"key": key, "release_holds": [], "calls": calls, "excluded_driver": trip["driver_id"] if calls else None,
                "stop_old_guidance": True}
        return Decision("OFFER_REASSIGN_OR_CANCEL" if calls else "STOP_GUIDANCE", why_boarded, plan)

    holds, reason = current["change_holds"], proposal["close_reason"]
    if (not proposal["change_id"] or not isinstance(holds, list) or control["control_id"] != proposal["control_id"]
            or (reason is not None and reason not in CLOSED)):
        return Decision("BLOCKED", "BASIS_INSUFFICIENT")

    def settle(action, why, targets=(), driver=None):
        return Decision(action, why, {"key": key, "change_id": proposal["change_id"], "version": proposal["version"],
                                      "release_holds": list(holds), "calls": list(targets), "excluded_driver": driver,
                                      "stop_old_guidance": control["is_active"]})
    for moved, why in (
            (current["latest_version"] != proposal["version"], "SUPERSEDED"),
            (trip["trip_id"] != proposal["trip_id"] or not is_riding, "TRIP_ENDED"),
            (trip["final_proposal_id"] != proposal["prior_proposal_id"], "CONFIRMATION_CHANGED"),
            (trip["driver_id"] != proposal["driver_id"], "DRIVER_CHANGED"),
            (not control["is_active"], "CONTROL_LIFTED"),
            (reason == "CALL_CANCELED", "CALL_CANCELED")):
        if moved:
            return settle("RELEASE_ONLY", why)
    if has_boarding:
        if calls:
            return settle("OFFER_REASSIGN_OR_CANCEL", why_boarded, calls, trip["driver_id"])
        return settle("RELEASE_ONLY", why_boarded)
    if reason is None:
        return Decision("WAIT")
    if reason == "NO_DRIVER":  # 기사 취소처럼 일행을 통째로 되돌린다. 일부가 미탑승이어도 기다리는 사람이 있으면 다시 찾는다
        calls = sorted(i for i in set(affected) - set(done) if any(s in BEFORE_BOARDING for s in passengers[i].values()))
    if not calls:
        return settle("RELEASE_ONLY", "ALREADY_RECOVERED" if waiting else "PASSENGER_STATE")
    action = CLOSED[reason]
    return settle(action, reason, calls, proposal["driver_id"] if action == "FIND_OTHER_CAR" else None)
