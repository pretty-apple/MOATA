"""A가 끝낸 외부 동승 제안에서 다시 찾을 호출을 고르는 읽기 전용 판정.

대표 거절·무응답은 두 호출 모두, 신청 취소는 취소하지 않은 상대만 본다. 종료·해제·통지는 A가 이미 한 일이라 되풀이하지 않고,
등록은 #291이 잠금 안에서 같은 세대일 때 한 번만 한다. DB를 읽거나 쓰지 않는다.

closed = {"proposal_id", "version", "status", "close_reason", "call_ids": [두 호출], "canceled_call_id": 취소한 호출 | None,
          "released": {호출: 해제 직후 dispatch_generation}}
calls = {호출: {"status", "dispatch_generation", "wait_limit_at", "active_proposal_id", "dispatch_job_id",
               "has_member_hold", "has_bay_hold", "has_assignment"}}  # 지금 저장된 값
excluded = dispatch_exclusions의 [(호출, 호출)], groups = search.waiting_groups의 결과
"""
from collections.abc import Collection, Mapping
from datetime import datetime
from typing import NamedTuple

REFUSED = ("REP_REJECTED", "REP_TIMEOUT")
HOLDS = ("has_member_hold", "has_bay_hold", "has_assignment")


class Target(NamedTuple):
    call_id: str
    dispatch_generation: int
    wait_limit_at: datetime
    excluded_with: tuple[str, ...]


class Research(NamedTuple):
    blocked: str | None  # 제안 전체를 다루지 않는 사유. NOT_RESEARCH_REASON 말고는 저장본을 다시 읽어 판정한다
    targets: list[Target]
    skipped: dict[str, str]  # WAIT_EXPIRED는 만료 경로(#271), KEPT는 조 유지(#292)가 맡는다


def judge(closed: Mapping, calls: Mapping[str, Mapping], excluded: Collection, groups: Mapping, now: datetime) -> Research:
    try:
        return _judge(closed, calls, excluded, groups, now)
    except (AttributeError, KeyError, TypeError, ValueError):
        return _block("BASIS_INSUFFICIENT")


def _judge(closed: Mapping, calls: Mapping, excluded: Collection, groups: Mapping, now: datetime) -> Research:
    reason = closed["close_reason"]
    if closed["status"] != "CLOSED":
        return _block("CLOSE_NOT_SAVED")
    if reason not in (*REFUSED, "CALL_CANCELED"):
        return _block("NOT_RESEARCH_REASON")
    pair = tuple(sorted(closed["call_ids"]))
    released = closed["released"]
    if (not closed["proposal_id"] or not _is_count(closed["version"]) or not all(map(_is_pair, [pair, *excluded, *groups["kept"]]))
            or now.utcoffset() is None
            or not all(_is_count(released[i]) and _is_count(calls[i]["dispatch_generation"]) for i in pair)
            or any(not isinstance(calls[i][name], bool) for i in pair for name in HOLDS)
            or any(calls[i]["wait_limit_at"].utcoffset() is None for i in pair)):
        return _block("BASIS_INSUFFICIENT")
    if any(calls[i]["active_proposal_id"] == closed["proposal_id"] for i in pair):
        return _block("CLOSE_NOT_SAVED")

    canceler = closed["canceled_call_id"]
    if reason == "CALL_CANCELED":
        if canceler not in pair or [i for i in pair if calls[i]["status"] == "CANCELED"] != [canceler]:
            return _block("CANCELLER_UNKNOWN")
    elif canceler is not None:
        return _block("CANCELLER_UNKNOWN")
    pairs = {tuple(sorted(x)) for x in excluded}
    if reason in REFUSED and pair not in pairs:
        return _block("EXCLUSION_MISSING")  # 없이 다시 찾으면 거절한 조합이 또 나온다

    open_calls, kept = set(groups["open"]), {i for ids in groups["kept"] for i in ids}
    targets, skipped = [], {}
    for call_id in pair:
        if call_id == canceler:
            continue
        call = calls[call_id]
        if call["dispatch_generation"] != released[call_id]:
            skipped[call_id] = "STALE_GENERATION"
        elif call["status"] != "REQUESTED":
            skipped[call_id] = "NOT_WAITING"
        elif call["active_proposal_id"] is not None or call["dispatch_job_id"] is not None:
            skipped[call_id] = "OWNED"
        elif any(call[name] for name in HOLDS):
            skipped[call_id] = "HELD"
        elif now >= call["wait_limit_at"]:
            skipped[call_id] = "WAIT_EXPIRED"
        elif call_id in kept:
            skipped[call_id] = "KEPT"
        elif call_id not in open_calls:
            skipped[call_id] = "NOT_OPEN"
        else:
            others = sorted({i for x in pairs if call_id in x for i in x} - {call_id})
            targets.append(Target(call_id, call["dispatch_generation"], call["wait_limit_at"], tuple(others)))
    return Research(None, targets, skipped)


def _block(reason: str) -> Research:
    return Research(reason, [], {})


def _is_pair(ids) -> bool:
    return len(ids) == 2 and len(set(ids)) == 2


def _is_count(value) -> bool:
    return type(value) is int and value >= 0
