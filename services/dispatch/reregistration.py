"""끝난 외부 동승 제안의 대상 호출을 다음 세대에 한 번만 등록할지 판정한다 (#291). DB를 읽거나 쓰지 않는다.
plan은 #289 judge와 같은 값을 받아 대상마다 아래 judge를 적용한다. closed의 저장 확인값은 제안을 닫은 쪽이 넘긴다.

누구를 다시 찾을지는 #289가 정하고, 해제는 제안을 닫은 쪽이 한다. 등록하는 쪽은 잠금 안에서 읽은 값으로 다시 판정해야 한다.

proposal_id = 끝난 제안, target = #289 Target(call_id, dispatch_generation은 해제 직후 값)
call = {call_id, status, dispatch_generation, wait_limit_at, active_proposal_id, dispatch_job_id,
        has_member_hold, has_bay_hold, has_assignment}  # #289 calls의 값과 같은 모양
job = 호출에 지금 연결된 {job_id, request_body}, 없으면 None
"""
from collections.abc import Mapping
from datetime import datetime
from typing import NamedTuple

from dispatch import research_eligibility

ENDED = ("CANCELED", "UNMATCHED", "COMPLETED", "NO_SHOW")
HOLDS = ("has_member_hold", "has_bay_hold", "has_assignment")


class Step(NamedTuple):
    """action: REGISTER, REPLAY, STALE, EXPIRE, DONE, BLOCKED."""
    action: str
    reason: str | None = None
    generation: int | None = None
    job_id: str | None = None


class Plan(NamedTuple):
    blocked: str | None  # #289가 제안 전체를 다루지 않는 사유
    steps: dict[str, Step]
    skipped: dict[str, str]  # #289가 뺀 호출과 사유


def plan(closed: Mapping, calls: Mapping[str, Mapping], jobs: Mapping, excluded, groups: Mapping, now: datetime) -> Plan:
    """closed, calls, excluded, groups는 #289의 입력 그대로다. jobs = {호출: 지금 연결된 작업}."""
    found = research_eligibility.judge(closed, calls, excluded, groups, now)
    if found.blocked:
        return Plan(found.blocked, {}, {})

    def step(target):
        return judge(closed["proposal_id"], target, {**calls[target.call_id], "call_id": target.call_id}, jobs.get(target.call_id), now)
    steps, skipped = {t.call_id: step(t) for t in found.targets}, {}
    for call_id, reason in found.skipped.items():
        # 이미 등록한 인계가 다시 오면 #289는 세대가 지났다고 뺀다. 그때만 붙어 있는 작업을 재생한다
        again = reason == "STALE_GENERATION" and step(research_eligibility.Target(call_id, closed["released"][call_id], None, ()))
        if again and again.action == "REPLAY":
            steps[call_id] = again
        else:
            skipped[call_id] = reason
    return Plan(None, steps, skipped)


def judge(proposal_id: str, target, call: Mapping, job: Mapping | None, now: datetime) -> Step:
    try:
        return _judge(proposal_id, target, call, job, now)
    except (AttributeError, KeyError, TypeError, ValueError):
        return Step("BLOCKED", "BASIS_INSUFFICIENT")


def _judge(proposal_id, target, call, job, now) -> Step:
    released, generation = target.dispatch_generation, call["dispatch_generation"]
    if not proposal_id or call["call_id"] != target.call_id or type(released) is not int or type(generation) is not int:
        return Step("BLOCKED", "BASIS_INSUFFICIENT")
    status, proposal, job_id, limit = call["status"], call["active_proposal_id"], call["dispatch_job_id"], call["wait_limit_at"]
    if status in ENDED:
        return Step("DONE", status)
    if proposal == proposal_id:
        return Step("BLOCKED", "NOT_DETACHED")
    if generation < released:
        return Step("BLOCKED", "BASIS_INSUFFICIENT")
    moved = generation > released  # 해제한 뒤에는 누가 가져가든 세대가 오른다
    if status in ("CONFIRMED", "BOARDED") or proposal is not None:
        return Step("REPLAY", "HELD" if proposal else "ASSIGNED", generation) if moved else Step("BLOCKED", "OWNER_MISMATCH")
    if status != "REQUESTED":
        return Step("BLOCKED", "OWNER_MISMATCH")
    if limit is None:
        return Step("BLOCKED", "MISSING_LIMIT")
    if now >= limit:
        return Step("EXPIRE", "WAIT_EXPIRED")
    if not moved:
        if job_id is not None:
            return Step("BLOCKED", "OWNER_MISMATCH")
        if any(call[name] is not False for name in HOLDS):
            return Step("BLOCKED", "HELD")
        return Step("REGISTER", generation=generation)
    if job_id is None:
        return Step("STALE", "GENERATION_PASSED")
    deadline = _deadline(job, job_id, call["call_id"])
    if deadline is None:
        return Step("BLOCKED", "JOB_MISMATCH")
    return Step("STALE", "JOB_EXPIRED") if now >= deadline else Step("REPLAY", generation=generation, job_id=job_id)


def _deadline(job, job_id: str, call_id: str) -> datetime | None:
    """호출에 연결된 작업이 맞고 그 호출을 담고 있을 때만 마감을 돌려준다."""
    try:
        body = job["request_body"]
        if not job["job_id"] == body["job_id"] == job_id or call_id not in [c["call_id"] for c in body["calls"]]:
            return None
        deadline = datetime.fromisoformat(body["deadline"])
    except (KeyError, TypeError, ValueError):
        return None
    return deadline if deadline.utcoffset() is not None else None
