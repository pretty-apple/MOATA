"""중단된 방식 전환(#303)에서 저장된 사실을 대조해 다음 조치를 정한다.

읽기·저장·결제·등록은 하지 않는다. 사실을 읽어 넘기고 조치를 실행하는 것은 전환 실행(#302)과 결합할 때 붙인다.
호출 종료와 후속 접수, 재전송 기록은 한 트랜잭션에 남으므로 일부만 있으면 어긋난 것으로 보고 보류한다.
"""
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

SWITCHED = "MODE_CHANGED"
PAID = ("MATCHED", "NOT_REQUIRED")  # MATCHED = 결제 담당의 원거래 조회와 저장 근거가 일치
NOT_CHECKED = "NOT_CHECKED"  # 재전송 기록을 찾아보지 않았다. 찾았는데 없는 None과 다르다


@dataclass(frozen=True)
class Call:
    call_id: str
    status: str
    wait_limit_at: datetime
    end_reason: str | None = None
    parent_call_id: str | None = None
    dispatch_job_id: str | None = None
    dispatch_generation: int = 0


@dataclass(frozen=True)
class Decision:
    action: str  # KEEP_ORIGINAL, RESUME_REGISTRATION, REPLAY, LEAVE_TO_EXPIRY, HOLD
    call_id: str
    reason: str | None = None


def decide(old: Call, successors: Sequence[Call], *, recorded: tuple[str, str] | str | None, payment: str | None, now: datetime) -> Decision:
    """successors = 원 호출을 부모로 둔 호출. recorded = 재전송 기록의 (원 호출, 후속 호출), 없으면 None, 안 찾았으면 NOT_CHECKED."""
    def hold(reason: str, call_id: str = old.call_id) -> Decision:
        return Decision("HOLD", call_id, reason)

    switched = (old.status, old.end_reason) == ("CANCELED", SWITCHED)
    if len(successors) > 1:
        return hold("MANY_SUCCESSORS")
    if not successors:
        if recorded not in (None, NOT_CHECKED):
            return hold("RECORD_MISMATCH")
        return hold("SUCCESSOR_MISSING") if switched else Decision("KEEP_ORIGINAL", old.call_id)

    new, = successors
    if not switched:  # 부모 참조는 재예약도 남기므로 그것만으로 전환이라 보지 않는다
        return hold("BOTH_ALIVE" if old.status == "REQUESTED" else "NOT_A_SWITCH")
    if new.call_id == old.call_id:
        return hold("SAME_CALL")
    if old.dispatch_job_id:  # 종료할 때 작업 연결을 함께 푼다
        return hold("ORIGINAL_STILL_LINKED")
    if new.parent_call_id != old.call_id:
        return hold("PARENT_MISMATCH")
    if recorded is None:
        return hold("RECORD_MISSING", new.call_id)
    if recorded not in (NOT_CHECKED, (old.call_id, new.call_id)):
        return hold("RECORD_MISMATCH")
    if new.wait_limit_at != old.wait_limit_at:
        return hold("LIMIT_CHANGED")
    if new.status != "REQUESTED" or new.dispatch_job_id or new.dispatch_generation:
        return Decision("REPLAY", new.call_id)
    if now >= new.wait_limit_at:
        return Decision("LEAVE_TO_EXPIRY", new.call_id)
    if recorded == NOT_CHECKED:
        return hold("RECORD_NOT_CHECKED", new.call_id)
    if payment not in PAID:
        return hold("PAYMENT_UNCLEAR", new.call_id)
    return Decision("RESUME_REGISTRATION", new.call_id)
