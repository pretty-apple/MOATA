"""중형 동승 제안: 만들기, 대표 응답, 만료, 조회, 매칭 조건 변경.

기사 찾기와 승차 칸 점유는 B(배차)의 일이다. B는 Dispatch를 구현해 connect_dispatch로 한 번 알려 준다.
쓰는 트랜잭션은 모두 배차 공통 잠금(lock_dispatch)부터 얻는다. 그래야 B의 확보, 해제, 정리와 엇갈리지 않는다.
"""
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import Any, Protocol
from uuid import UUID

from psycopg import AsyncConnection

from boarding.current import call_not_found, invalid
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.outbox import add_event
from dispatch.repository import lock as lock_dispatch
from matching import repository
from matching.engine import Candidate, Request, common_points, ineligible_reason, mismatch

Check = Callable[[], Awaitable[bool]]  # 요청한 사람이 지금 이 일을 해도 되는지

REP_SECONDS, TOTAL_SECONDS = 45, 90 # P08: 칸을 잡은 때부터 대표 응답, 대표와 기사 응답을 합친 시간
MINUTES = {"walk_limit": "walk_limit_minutes", "wait_limit": "wait_limit_minutes", "detour_limit": "detour_limit_minutes"}
# proposals.close_reason에 그대로 저장하는 이유. 앞의 둘만 그 짝을 다시 제안하지 않는다(repository.excluded_pairs)
REP_REJECTED, REP_TIMEOUT, CALL_CANCELED = "REP_REJECTED", "REP_TIMEOUT", "CALL_CANCELED"
# 나머지 상세 사유는 close_reason에 RECHECK_FAILED로 저장하고, 상세 사유는 dispatch_events.reason에만 남긴다
RECHECK_FAILED = "RECHECK_FAILED"
DEADLINE_PASSED, OFFER_INVALID, HOLD_LOST = "DEADLINE_PASSED", "OFFER_INVALID", "HOLD_LOST"
NO_DRIVER = "NO_DRIVER"  # B가 기사를 찾지 못해 HandoffClosed로 알릴 때만 쓴다


class StaleCandidate(Exception):
    """계산한 뒤 사정이 바뀌어 이 후보로는 제안할 수 없다. 다시 계산한다."""


class HandoffDeferred(Exception):
    """지금은 기사를 찾을지 정할 수 없다. 이번에 쓴 것만 되돌리고 점유와 할 일은 남겨 다음에 다시 넘긴다."""


class HandoffClosed(Exception):
    """기사를 더 찾을 수 없다. reason(NO_DRIVER나 RECHECK_FAILED)을 그대로 적고 제안을 닫는다."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Quote:
    """요금 담당이 계산한 값. 매칭은 요금을 어림하지 않는다. 경로 ID와 version은 견적을 낼 때 본 후보의 것이다."""
    solo_est: int
    pooled_est: int
    route_plan_id: str
    route_plan_version: int
    expires_at: datetime
    cap: int | None = None


@dataclass(frozen=True)
class Hold:
    """B가 새로 확보했을 때(APPLIED)만 준다. 시각은 초로 자르지 않은 DB 값 그대로다."""
    held_at: datetime  # 칸을 잡은 시각. 90초와 45초를 여기서부터 센다
    respond_by: datetime  # 대표 응답 마감
    hold_expires_at: datetime  # 점유가 끝나는 시각. 대기 한도, 견적, 정차, 승차 시각이 먼저면 그 시각이다


class Selected(Protocol):
    """B가 고른 결과. 매칭은 job_id만 보고 나머지는 열어 보지 않은 채 hold에 그대로 돌려준다."""
    job_id: str


class Dispatch(Protocol):
    """B가 구현한다. 모두 넘겨받은 연결의 트랜잭션 안에서만 저장하고 커밋하지 않는다. 오류를 내면 매칭이 한 일도 함께 되돌아간다.

    매칭이 배차 공통 잠금을 먼저 얻고 부른다.
    """

    async def hold(self, conn: AsyncConnection, proposal_id: str, candidate: Candidate, pickup_at: datetime, *, selected: Selected) -> Hold:
        """칸을 임시로 잡고 두 호출을 이 제안의 것(PROVISIONAL)으로 바꾼다. 제안과 두 일행의 줄은 이미 있다.

        새로 잡지 못했으면(REPLAY, REJECTED, DEFERRED) 예외를 낸다. 다시 계산하면 되는 것은 StaleCandidate다.
        """

    async def is_held(self, conn: AsyncConnection, proposal_id: str) -> bool:
        """점유 줄을 잠그고 아직 살아 있는지 답한다."""

    async def release(self, conn: AsyncConnection, proposal_id: str, reason: str) -> None:
        """이 제안이 쥔 칸과 호출만 푼다. 이미 풀렸으면 아무것도 하지 않는다."""

    async def request_driver(self, conn: AsyncConnection, proposal_id: str, version: int, *, supply: Any) -> None:
        """첫 기사 요청 회차를 저장한다. 저장하지 못하면 HandoffDeferred나 HandoffClosed를 낸다."""


_dispatch: Dispatch | None = None


def connect_dispatch(dispatch: Dispatch | None) -> None:
    global _dispatch
    _dispatch = dispatch


def _port() -> Dispatch:
    if _dispatch is None:  # 점유를 확인하지 못한 채 제안을 진행하지 않는다
        raise repository.dispatch_unavailable()
    return _dispatch


def _conditions(q: Request) -> dict:
    return {"gender_rule": q.gender_rule, "max_size": q.max_size, "walk_limit_seconds": q.walk_limit_seconds,
            "wait_limit_seconds": q.wait_limit_seconds, "detour_limit_seconds": q.detour_limit_seconds,
            "requested_at": utc_z(q.requested_at), "wait_limit_at": utc_z(q.wait_limit_at)}


def _check_party(candidate: Candidate, requests: dict[str, Request], pickup_at: datetime) -> None:
    """후보를 계산할 때의 일행과 경로가 지금도 그대로이고 두 일행의 한도를 지키는지. 도보는 지금 거리로 따로 본다."""
    for party in candidate.parties:
        q = requests[party.call_id]
        if (party.party_id, party.headcount, party.matching_group) != (q.party_id, q.headcount, q.matching_group):
            raise StaleCandidate("일행이 바뀌었다")
        if {stop.point_id for stop in candidate.stops if q.call_id in stop.call_ids} != set(q.dropoffs):
            raise StaleCandidate("하차 위치가 바뀌었다")
        if party.detour_seconds > q.detour_limit_seconds or pickup_at >= q.wait_limit_at:
            raise StaleCandidate("우회나 대기 한도를 넘는다")
    if candidate.headcount != sum(q.headcount for q in requests.values()):
        raise StaleCandidate("인원이 바뀌었다")


def _check_hold(hold: Any, limits: list[datetime], started_at: datetime, now: datetime) -> None:
    """B가 준 시각이 45초와 90초, 그보다 이른 한도를 지키는지. 고쳐 쓰지 않고, 틀리면 만들던 제안을 모두 되돌린다."""
    times = (hold.held_at, hold.respond_by, hold.hold_expires_at) if isinstance(hold, Hold) else ()
    if not times or any(not isinstance(at, datetime) or at.utcoffset() is None for at in times):
        raise ValueError("B의 확보 결과가 Hold가 아니다")
    rep_until = min(hold.held_at + timedelta(seconds=REP_SECONDS), hold.hold_expires_at)
    hold_until = min(hold.held_at + timedelta(seconds=TOTAL_SECONDS), *limits)
    if not (started_at <= hold.held_at <= now and hold.held_at < hold.respond_by == rep_until and hold.hold_expires_at <= hold_until):
        raise ValueError("B의 확보 시각이 한도를 벗어난다")


async def create(conn: AsyncConnection, candidate: Candidate, quotes: dict[str, Quote], entrance: str, pickup_at: datetime, *,
                 selected: Selected) -> str:
    """후보 하나를 두 대표에게 제안하고 proposal_id를 준다. 제안과 칸 점유를 같은 트랜잭션에 저장한다.

    selected는 B가 이 후보를 고른 결과다. 원래 작업의 회원과 견적은 B가 hold에서 다시 대조한다.
    부르기 전에 다른 트랜잭션에서 close_expired를 불러 둔다. 여기서 닫으면 잠금 순서가 어긋난다.
    """
    ids = [p.call_id for p in candidate.parties]
    if set(quotes) != set(ids):
        raise ValueError("일행마다 요금이 하나씩 있어야 한다")
    if not candidate.window.start_at <= pickup_at < candidate.window.end_at:
        raise ValueError("승차 시각이 후보의 시간 구간 밖이다")
    async with conn.transaction():
        await lock_dispatch(conn)
        await repository.lock_calls(conn, ids)
        owners = await repository.read_owners(conn, ids)
        if not selected.job_id or [o.dispatch_job_id for o in owners] != [selected.job_id] * 2:
            raise StaleCandidate("이 매칭 작업이 쥔 호출이 아니다")
        requests = {q.call_id: q for q in (await repository.load_requests(conn, ids, selected.job_id))[0]}
        excluded = await repository.excluded_pairs(conn, ids)
        now = await repository.db_now(conn)
        if {call_id: q.version for call_id, q in requests.items()} != {p.call_id: p.version for p in candidate.parties}:
            raise StaleCandidate("호출 상태나 조건이 바뀌었다")
        pair = tuple(requests.values())
        if len(pair) != 2 or excluded or any(ineligible_reason(q, now) for q in pair) or mismatch(*pair):
            raise StaleCandidate("함께 제안할 수 없는 호출이다")
        _check_party(candidate, requests, pickup_at)
        walks = common_points(*pair).get(candidate.pickup_point_id)
        if walks is None:
            raise StaleCandidate("승차 지점이 닫혔거나 걸어갈 수 없다")
        if any((q.route_plan_id, q.route_plan_version) != (candidate.route_plan_id, candidate.route_plan_version) for q in quotes.values()):
            raise StaleCandidate("다른 경로로 낸 견적이다")
        if any(q.pooled_est >= q.solo_est for q in quotes.values()):
            raise StaleCandidate("혼자 탈 때보다 싸지 않다")
        limits = [pickup_at, *(q.expires_at for q in quotes.values()), *(q.wait_limit_at for q in pair)]
        if min(limits) <= now:
            raise StaleCandidate("마감이나 견적의 유효 시간이 지났다")

        # B가 제안과 두 일행의 줄을 후보, 견적과 대조하므로 확보하기 전에 넣는다
        proposal_id, version = await repository.insert_proposal(conn, pickup_at, now + timedelta(seconds=REP_SECONDS), {}, entrance)
        for party in candidate.parties:
            quote, q = quotes[party.call_id], requests[party.call_id]
            await repository.insert_offer(conn, proposal_id, party.call_id, q.representative_id, quote.solo_est, quote.pooled_est, quote.cap,
                                          party.detour_seconds, int((pickup_at - q.requested_at).total_seconds()))
        hold = await _port().hold(conn, proposal_id, candidate, pickup_at, selected=selected)
        held_by = [(o.status, o.active_proposal_id) for o in await repository.read_owners(conn, ids)]
        started_at, now = now, await repository.db_now(conn)  # 칸을 기다린 시간도 들어간다
        _check_hold(hold, limits, started_at, now)
        if held_by != [("PROVISIONAL", proposal_id)] * 2:
            raise ValueError("B가 두 호출을 이 제안의 것으로 바꾸지 않았다")
        if hold.respond_by <= now:  # 남은 시간이 짧다고 따로 막지는 않는다
            raise StaleCandidate("대표가 응답할 시간이 남지 않았다")
        if now + timedelta(seconds=max(walks)) > pickup_at:
            raise StaleCandidate("지금 걷기 시작해도 승차 시각에 닿지 못한다")
        # 45초보다 먼저 끝나는 까닭은 자원이나 한도이므로 대표가 답하지 않은 것으로 보지 않는다
        is_full = hold.respond_by == hold.held_at + timedelta(seconds=REP_SECONDS)
        await repository.set_plan(conn, proposal_id, hold.respond_by, {
            **candidate.model_dump(mode="json"), "pickup_at": utc_z(pickup_at), "held_at": hold.held_at.isoformat(),
            "respond_by": hold.respond_by.isoformat(), "total_expires_at": hold.hold_expires_at.isoformat(),
            "deadline_reason": REP_TIMEOUT if is_full else DEADLINE_PASSED,
            "conditions": {call_id: _conditions(q) for call_id, q in requests.items()}})
        for call_id in ids:
            await repository.record(conn, proposal_id, call_id, "PROPOSED", "SYSTEM", version)
        await _announce(conn, "group.proposed", proposal_id, "REP_PENDING", hold.respond_by, ids)
    return proposal_id


async def _announce(conn: AsyncConnection, event: str, proposal_id: str, status: str, expires_at: datetime, call_ids: list[str],
                    close_reason: str | None = None) -> None:
    for call_id in sorted(call_ids):
        state_version = await repository.bump_state(conn, call_id)
        await add_event(conn, event, "CALL", call_id, {"call_id": call_id, "proposal_id": proposal_id, "status": status,
                                                       "expires_at": utc_z(expires_at), "close_reason": close_reason}, state_version)


@dataclass(frozen=True)
class Locked:
    proposal: Any
    offers: list[Any]
    is_held: bool


async def _lock(conn: AsyncConnection, proposal_id: str, member_id: str | None = None, skip_locked: bool = False,
                is_allowed: Check | None = None) -> Locked | None:
    """배차 공통 잠금 → 제안 → 두 호출 → 구성원 → 점유 순으로 잠근 뒤에 읽는다. 마감은 할 일까지 잠근 뒤의 DB 시각으로 따로 본다.

    구성원을 잠근 뒤 점유를 묻기 전에 권한을 다시 본다. 기다리는 사이 대표나 일행이 바뀌었으면 None이다.
    """
    await lock_dispatch(conn)
    if not await repository.lock_proposal(conn, proposal_id, skip_locked):
        return None
    if is_allowed and not await is_allowed():
        return None
    is_held = await _port().is_held(conn, proposal_id)
    return Locked(await repository.read_proposal(conn, proposal_id), await repository.read_offers(conn, proposal_id, member_id), is_held)


def _is_hold_lost(proposal: Any, now: datetime) -> bool:
    """칸 예약이 없거나 풀렸거나 대표 응답 마감보다 먼저 끝났는지.

    B의 is_held는 지금 살아 있는지만 답하므로, 마감까지 버틴 점유를 늦게 정리할 때와 마감 전에 잃은 때를 가리지 못한다. 그래서 예약을 직접 본다.
    """
    return proposal.held_until is None or proposal.held_until < min(proposal.expires_at, now)


def _is_pair(offers: list[Any]) -> bool:
    """서로 다른 두 일행의 제안이고 제안을 받은 대표가 둘 다 지금도 대표인지."""
    return (len(offers) == 2 and all(o.rep_member_id for o in offers)
            and all(len({getattr(o, name) for o in offers}) == 2 for name in ("call_id", "party_id", "rep_member_id")))


def _was_held(plan: Any) -> bool:
    """create가 칸을 잡은 뒤에만 남기는 두 시각이 있는지."""
    return isinstance(plan, dict) and plan.get("held_at") is not None and plan.get("respond_by") is not None


def _is_offer_lost(locked: Locked) -> bool:
    """두 일행의 제안으로 칸을 잡았는데 한 일행의 줄만 남았는지. B의 단독 제안에는 이 기록이 없다."""
    plan = locked.proposal.route_plan
    if len(locked.offers) != 1 or not _was_held(plan):
        return False
    parties = plan.get("parties")
    return isinstance(parties, list) and len(parties) == 2


def _end_reason(locked: Locked, now: datetime) -> str | None:
    """이 제안을 더 진행할 수 없는 상세 사유. 취소가 마감보다 먼저다. now는 모두 잠근 뒤의 DB 시각이다."""
    proposal, offers = locked.proposal, locked.offers
    if any(o.is_canceled for o in offers):
        return CALL_CANCELED
    if _is_offer_lost(locked) or not all(o.is_owned for o in offers):  # 줄이나 호출을 이미 놓쳤으면 마감이 지났어도 대표 탓이 아니다
        return OFFER_INVALID
    if proposal.status == "REP_PENDING" and _is_hold_lost(proposal, now):  # 칸을 먼저 잃었으면 마감이 지났어도 대표 탓이 아니다
        return HOLD_LOST
    if proposal.expires_at <= now:
        return proposal.route_plan.get("deadline_reason", REP_TIMEOUT) if proposal.status == "REP_PENDING" else DEADLINE_PASSED
    if not _is_pair(offers):
        return OFFER_INVALID
    if proposal.status == "DRIVER_PENDING" and any(o.decision != "ACCEPTED" for o in offers):
        return OFFER_INVALID
    return None if locked.is_held else HOLD_LOST


def _is_ours(locked: Locked) -> bool:
    """매칭이 닫거나 넘겨도 되는 제안인지. 두 일행의 제안이고 호출을 쥔 근거가 있어야 한다. repository.ended_proposals와 같은 기준이다.

    한 일행의 줄을 잃었어도 두 일행으로 칸을 잡은 기록이 있으면 두 일행의 제안으로 본다. 그래야 남은 호출과 칸이 풀린다.
    지금 쥔 호출이 있으면 된다. 모두 취소돼 소유자가 지워졌으면, create가 칸을 잡은 뒤에만 남기는 held_at과 respond_by로 가린다.
    아니면 B의 단독 제안이거나, 호출이 모두 다른 제안으로 갔거나, 호출을 쥐기 전에 만든 옛 제안이다. 닫거나 알리지 않고 남은 일만 끝낸다.
    """
    offers = locked.offers
    if len(offers) != 2 and not _is_offer_lost(locked):
        return False
    return any(o.is_owned for o in offers) or _was_held(locked.proposal.route_plan) and all(o.is_canceled for o in offers)


async def _end(conn: AsyncConnection, locked: Locked, reason: str, close_reason: str) -> None:
    """제안을 끝내고 칸과 호출을 푼다. 짝 제외는 닫은 이유로 정해지므로 셋이 한 트랜잭션에 남는다. reason은 상세 사유다."""
    proposal = locked.proposal
    await repository.set_status(conn, proposal.proposal_id, "CLOSED", close_reason=close_reason)
    await _port().release(conn, proposal.proposal_id, reason)
    await repository.record(conn, proposal.proposal_id, min(o.call_id for o in locked.offers), repository.HOLD_RELEASE, "SYSTEM", proposal.version,
                            reason, is_done=True)


async def _close(conn: AsyncConnection, locked: Locked, reason: str) -> None:
    """매칭이 스스로 닫는다. 이미 다른 제안으로 간 호출에는 알리지 않는다."""
    proposal, ids = locked.proposal, [o.call_id for o in locked.offers if o.is_owned or o.is_canceled]
    close_reason = reason if reason in (REP_REJECTED, REP_TIMEOUT, CALL_CANCELED) else RECHECK_FAILED
    await _end(conn, locked, reason, close_reason)
    await _announce(conn, "group.closed", proposal.proposal_id, "CLOSED", proposal.expires_at, ids, close_reason)


async def _close_failed(conn: AsyncConnection, locked: Locked, close_reason: str) -> None:
    """B가 기사를 더 찾을 수 없다고 한 제안을 그 이유로 닫는다. 대기 한도가 지난 호출의 call.unmatched는 release가 따로 알린다."""
    proposal = locked.proposal
    await _end(conn, locked, close_reason, close_reason)
    for call in await repository.read_owners(conn, [o.call_id for o in locked.offers]):  # 풀려난 뒤의 상태를 알린다
        state_version = await repository.bump_state(conn, call.call_id)
        await add_event(conn, "dispatch.failed", "CALL", call.call_id,
                        {"proposal_id": proposal.proposal_id, "close_reason": close_reason, "call_status": call.status,
                         "wait_limit_at": call.wait_limit_at and utc_z(call.wait_limit_at)}, state_version,
                        f"dispatch.failed:{proposal.proposal_id}:{proposal.version}:CALL:{call.call_id}")


async def _close_ended(conn: AsyncConnection, proposal_id: str, is_allowed: Check | None = None) -> bool:
    async with conn.transaction():
        locked = await _lock(conn, proposal_id, is_allowed=is_allowed)
        if not locked or locked.proposal.status not in ("REP_PENDING", "DRIVER_PENDING"):
            return False
        proposal, handoffs = locked.proposal, []
        if proposal.status == "DRIVER_PENDING":
            # 잠금을 기다리는 사이 consume_next가 넘겼으면 비어 있다. 넘긴 뒤의 마감과 취소는 B가 처리한다
            handoffs = [h for h in await repository.lock_handoffs(conn, proposal_id) if h.version == proposal.version]
            if not handoffs:
                return False
        elif not _is_ours(locked):
            return False
        now = await repository.db_now(conn)
        reason = _end_reason(locked, now)
        if handoffs and not _is_ours(locked):
            reason = None
        elif handoffs and reason != CALL_CANCELED and proposal.expires_at > now:
            return False  # 나머지는 넘기기 직전에 consume_next가 확인한다
        if reason:
            await _close(conn, locked, reason)
        for handoff in handoffs:
            await repository.complete_handoff(conn, handoff.dispatch_event_id)
        return reason is not None


async def close_expired(conn: AsyncConnection, proposal_id: str | None = None, call_id: str | None = None, limit: int = 100,
                        is_allowed: Check | None = None, is_reading: bool = False) -> int:
    """대표 응답을 기다리다 시간이 지났거나 칸이나 한 일행의 줄을 잃었거나 호출이나 대표가 바뀐 제안, B에 넘기기 전에 마감이 지났거나 취소된 제안을 닫는다.

    바로 커밋되도록 다른 SQL을 쓰기 전의 연결을 준다. 승객의 요청이면 권한을 확인한 다음에 is_allowed와 함께 부른다.
    단건 조회(is_reading)면 예약과 마감이 멀쩡한 제안도 B에 점유를 물어, 잃었으면 닫는다. B가 아직 없으면 묻지 않고 그대로 보여 준다.
    """
    async with conn.transaction():
        found = await repository.ended_proposals(conn, proposal_id, call_id, limit, is_reading and _dispatch is not None)
    return sum([await _close_ended(conn, ended, is_allowed) for ended in found])


async def consume_next(conn: AsyncConnection, proposal_id: str, *, supply: Any) -> str | None:
    """전원이 동의한 이 제안을 B의 request_driver에 넘기고 proposal_id를 준다. 넘기지 않았으면 None.

    도중에 죽거나 오류가 나면 기사 요청과 처리 표시가 함께 되돌아가 다음에 다시 넘길 수 있다.
    그 사이 취소되거나 마감이 지난 제안은 넘기지 않고 닫는다. supply는 열어 보지 않고 그대로 넘긴다. 다른 SQL을 쓰기 전의 연결을 준다.
    """
    async with conn.transaction():
        if not await repository.has_handoff(conn, proposal_id):
            return None
    async with conn.transaction():
        return proposal_id if await _hand_over(conn, proposal_id, supply) else None


async def _hand_over(conn: AsyncConnection, proposal_id: str, supply: Any) -> bool:
    locked = await _lock(conn, proposal_id, skip_locked=True)
    if not locked:
        return False
    proposal, current = locked.proposal, []
    is_waiting = proposal.status == "DRIVER_PENDING" and _is_ours(locked)
    for handoff in await repository.lock_handoffs(conn, proposal_id):
        if is_waiting and handoff.version == proposal.version:
            current.append(handoff)
        else:  # version이 다르거나 이미 다음 단계로 갔거나 호출을 쥐지 않은 제안이면 옛일이다. 제안은 그대로 두고 일만 끝낸다
            await repository.complete_handoff(conn, handoff.dispatch_event_id)
    if not current:
        return False
    is_sent = False
    if reason := _end_reason(locked, await repository.db_now(conn)):
        await _close(conn, locked, reason)
    else:
        try:
            async with conn.transaction():  # B가 예외를 내면 B가 쓴 것만 여기서 되돌아간다
                if await _port().request_driver(conn, proposal_id, proposal.version, supply=supply) is not None:
                    raise ValueError("request_driver는 값을 주지 않는다")
            is_sent = True
        except HandoffDeferred:
            return False
        except HandoffClosed as closed:
            if closed.reason not in (NO_DRIVER, RECHECK_FAILED):
                raise
            await _close_failed(conn, locked, closed.reason)
    for handoff in current:
        await repository.complete_handoff(conn, handoff.dispatch_event_id)
    return is_sent


def _proposal_not_found() -> ApiError:
    return ApiError(404, "PROPOSAL_NOT_FOUND", "제안을 찾을 수 없습니다.")


def _expired() -> ApiError:
    return ApiError(409, "PROPOSAL_EXPIRED", "응답 시간이 지났습니다.")


def _closed() -> ApiError:
    return ApiError(409, "PROPOSAL_CLOSED", "이미 끝난 제안입니다.")


def _version_conflict() -> ApiError:
    return ApiError(409, "VERSION_CONFLICT", "내용이 바뀌었습니다. 최신 내용을 확인해 주세요.")


def _not_representative() -> ApiError:
    return ApiError(403, "NOT_REPRESENTATIVE", "일행의 대표만 할 수 있습니다.")


def _own_offer(offers: list[Any], is_writing: bool = False) -> Any | None:
    """요청한 사람의 줄. 권한 확인, 저장, 반환이 모두 이 줄을 쓴다.

    두 일행에 모두 속하면 지금 대표인 줄이다. 응답(is_writing)은 대표인 줄이 꼭 하나일 때만 할 수 있다.
    """
    represented = [o for o in offers if o.is_representative]
    if len(represented) == 1:
        return represented[0]
    return None if is_writing else next((o for o in offers if o.is_member), None)


async def _can_use_proposal(conn: AsyncConnection, member_id: str, proposal_id: str, is_writing: bool = False) -> bool:
    """두 일행이면 읽고, 제안을 받은 대표면 응답할 수 있다.

    끝난 제안을 정리해도 되는지 볼 때 쓴다. 안 되면 정리만 건너뛰고 오류는 본 처리가 낸다. 그래야 대표가 바뀐 뒤에도 같은 멱등 키에는 처음 결과를 준다.
    """
    async with conn.transaction():
        offers = await repository.read_offers(conn, proposal_id, member_id)
    return _own_offer(offers, is_writing) is not None


async def _can_use_call(conn: AsyncConnection, member_id: str, call_id: str, is_writing: bool = False) -> bool:
    """일행이면 읽고, 대표면 조건을 바꿀 수 있다. 쓰임은 _can_use_proposal과 같다."""
    async with conn.transaction():
        call = await repository.read_call(conn, call_id, member_id)
    return call is not None and (call.is_representative is True if is_writing else call.is_representative is not None)


async def respond(member_id: str, proposal_id: str, decision: str, version: int, key: UUID, request_hash: str) -> dict:
    async with db.connection() as conn:
        is_allowed = partial(_can_use_proposal, conn, member_id, proposal_id, is_writing=True)
        if await is_allowed():
            # 닫은 일은 남아야 하므로, 오류가 나면 되돌아가는 아래 트랜잭션과 나눈다
            await _close_ended(conn, proposal_id, is_allowed)
        return await once(conn, member_id, key, request_hash, lambda: _respond(conn, member_id, proposal_id, decision, version))


async def _respond(conn: AsyncConnection, member_id: str, proposal_id: str, decision: str, version: int) -> dict:
    is_allowed = partial(_can_use_proposal, conn, member_id, proposal_id, is_writing=True)
    locked = await _lock(conn, proposal_id, member_id, is_allowed=is_allowed) if await is_allowed() else None
    mine = locked and _own_offer(locked.offers, is_writing=True)
    if not mine:
        raise _not_representative() if await _can_use_proposal(conn, member_id, proposal_id) else _proposal_not_found()
    proposal = locked.proposal
    if mine.decision and proposal.version == version:
        if mine.decision != decision:
            raise ApiError(409, "PROPOSAL_ALREADY_RESPONDED", "이미 다르게 응답한 제안입니다.")
        if mine.reply_receipt is None:  # 응답을 남기기 전에 답한 제안이다. 처음 무엇을 주었는지 모르므로 지어내지 않는다
            raise ApiError(409, "PROPOSAL_ALREADY_RESPONDED", "이미 응답한 제안입니다.")
        return mine.reply_receipt
    if proposal.status == "CLOSED":
        raise _expired() if proposal.close_detail in (REP_TIMEOUT, DEADLINE_PASSED) else _closed()
    if proposal.version != version:
        raise _version_conflict()
    if proposal.status != "REP_PENDING":
        raise _closed()
    if reason := _end_reason(locked, await repository.db_now(conn)):
        raise _expired() if reason in (REP_TIMEOUT, DEADLINE_PASSED) else _closed()

    await repository.save_decision(conn, mine.offer_party_id, decision)
    await repository.record(conn, proposal_id, mine.call_id, f"REP_{decision}", "CUSTOMER", proposal.version)
    # 두 대표가 지금 version에 직접 수락한 기록을 다시 읽어 확인한다
    offers = await repository.read_offers(conn, proposal_id)
    if proposal.expires_at <= await repository.db_now(conn):  # 잠근 뒤에 마감이 지났으면 위에서 저장한 응답도 되돌린다
        raise _expired()
    ids = [o.call_id for o in locked.offers]
    if decision == "DECLINED":
        await _close(conn, locked, REP_REJECTED)
    elif all(o.decision == "ACCEPTED" for o in offers):
        # 제안을 잠근 채 상태를 바꾸므로 이 줄은 제안의 version마다 한 번만 지난다. 기사 요청은 여기서 하지 않고 할 일만 남긴다
        expires_at = proposal.expires_at
        if total := proposal.route_plan.get("total_expires_at"):
            expires_at = datetime.fromisoformat(total)
        await repository.set_status(conn, proposal_id, "DRIVER_PENDING", expires_at)
        await repository.record(conn, proposal_id, min(ids), "ALL_ACCEPTED", "SYSTEM", proposal.version)
        await repository.record(conn, proposal_id, min(ids), repository.DRIVER_SEARCH, "SYSTEM", proposal.version)
        await _announce(conn, "group.confirmed", proposal_id, "DRIVER_PENDING", expires_at, ids)
    else:
        await _announce(conn, "proposal.updated", proposal_id, "REP_PENDING", proposal.expires_at, ids)
    result = await _response(conn, member_id, proposal_id, mine.offer_party_id)
    await repository.save_receipt(conn, mine.offer_party_id, result)
    return result


async def _response(conn: AsyncConnection, member_id: str, proposal_id: str, offer_party_id: str) -> dict:
    """offer_party_id는 응답을 저장한 줄이다. 다시 고르지 않고 그 줄을 돌려준다."""
    proposal = await repository.read_proposal(conn, proposal_id)
    offers = await repository.read_offers(conn, proposal_id, member_id)
    mine = next(o for o in offers if o.offer_party_id == offer_party_id)
    return {"proposal_id": proposal_id, "call_id": mine.call_id, "version": proposal.version, "decision": mine.decision,
            "replied_at": utc_z(mine.replied_at), "status": proposal.status,
            "is_all_accepted": len(offers) == 2 and all(o.decision == "ACCEPTED" for o in offers),
            "expires_at": utc_z(proposal.expires_at), "close_reason": proposal.close_reason}


@asynccontextmanager
async def _snapshot(conn: AsyncConnection) -> AsyncIterator[None]:
    """여러 번 나눠 읽어도 한 시점의 내용만 보이게 한다. 트랜잭션을 시작하지 않은 연결을 준다."""
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        yield


async def read_proposal(member_id: str, proposal_id: str) -> dict:
    async with db.connection() as conn:
        is_allowed = partial(_can_use_proposal, conn, member_id, proposal_id)
        if await is_allowed():
            await close_expired(conn, proposal_id=proposal_id, is_allowed=is_allowed, is_reading=True)
        async with _snapshot(conn):
            proposal = await repository.read_proposal(conn, proposal_id)
            offers = await repository.read_offers(conn, proposal_id, member_id)
    mine = _own_offer(offers)
    if not proposal or not mine:
        raise _proposal_not_found()
    plan = proposal.route_plan
    # 상대 일행의 하차 위치와 요금은 보내지 않는다
    return {"proposal_id": proposal_id, "call_id": mine.call_id, "version": proposal.version, "status": proposal.status,
            "expires_at": utc_z(proposal.expires_at), "pickup_at": utc_z(proposal.pickup_at), "entrance": proposal.entrance,
            "is_representative": mine.is_representative,
            "is_response_required": (_own_offer(offers, is_writing=True) is not None and proposal.status == "REP_PENDING"
                                     and mine.decision is None and not proposal.is_expired and proposal.is_hold_live
                                     and _is_pair(offers) and all(o.is_owned for o in offers)),
            "decision": mine.decision, "replied_at": utc_z(mine.replied_at) if mine.decision else None,
            "companion_count": sum(p["headcount"] for p in plan.get("parties", []) if p["call_id"] != mine.call_id),
            "solo_fare_est": mine.solo_est, "pooled_fare_est": mine.pooled_est, "fare_cap": mine.cap,
            # offer_parties.wait는 접수부터 승차까지다. 화면(P08)이 보여 줄 대기 시간과 뜻이 달라 보내지 않는다
            "detour_seconds": mine.detour, "wait_seconds": None, "duration_seconds": plan.get("duration_seconds"),
            "stops": [{"sequence": s["sequence"], "arrival_seconds": s["arrival_seconds"], "is_mine": mine.call_id in s["call_ids"]}
                      for s in plan.get("stops", [])],
            "close_reason": proposal.close_reason, "state_version": mine.state_version}


async def _own_call(conn: AsyncConnection, call_id: str, member_id: str) -> Any:
    call = await repository.read_call(conn, call_id, member_id)
    if not call:
        raise call_not_found()
    if call.is_representative is None:
        raise ApiError(403, "NOT_CALL_MEMBER", "이 호출의 일행만 볼 수 있습니다.")
    return call


def _preferences(call: Any) -> dict:
    return {"taxi_type": call.taxi_type, "gender_rule": call.gender_rule, "max_size": call.max_size,
            **{name: getattr(call, column) for column, name in MINUTES.items()}}


def _summary(proposal: Any | None) -> dict | None:
    return proposal and {"proposal_id": proposal.proposal_id, "status": proposal.status, "expires_at": utc_z(proposal.expires_at),
                         "decision": proposal.decision, "close_reason": proposal.close_reason}


def _is_wait_over(call: Any) -> bool:
    """대기 한도가 지나 상대를 더 찾지 않는 동승 호출. 제안이 쥔 호출(PROVISIONAL)은 그 상태를 먼저 알린다."""
    return (call.mode == "EXTERNAL_POOL" and call.status == "REQUESTED"
            and call.wait_limit_at is not None and call.wait_limit_at <= call.now)


async def read_matching(member_id: str, call_id: str) -> dict:
    async with db.connection() as conn:
        is_allowed = partial(_can_use_call, conn, member_id, call_id)
        if await is_allowed():
            await close_expired(conn, call_id=call_id, is_allowed=is_allowed, is_reading=True)
        async with _snapshot(conn):
            call = await _own_call(conn, call_id, member_id)
            proposal = await repository.latest_proposal(conn, call_id)
    if call.mode != "EXTERNAL_POOL":
        raise ApiError(409, "NOT_POOL_CALL", "동승을 신청한 호출이 아닙니다.")
    if call.status == "PROVISIONAL":  # 기사가 정해지기 전이라 아직 매칭된 것이 아니다
        status = "PROPOSED" if proposal and proposal.status == "REP_PENDING" else "DISPATCHING"
    elif call.status != "REQUESTED":
        status = "MATCHED" if call.status in ("CONFIRMED", "BOARDED", "COMPLETED") else "ENDED"
    else:
        status = "WAIT_EXPIRED" if _is_wait_over(call) else "SEARCHING"
    left = call.wait_limit_at and max(0, int((call.wait_limit_at - call.now).total_seconds()))
    return {"call_id": call_id, "call_status": call.status, "matching_status": status, "requested_at": utc_z(call.requested_at),
            "elapsed_seconds": max(0, int((call.now - call.requested_at).total_seconds())),
            "wait_limit_at": call.wait_limit_at and utc_z(call.wait_limit_at), "remaining_seconds": left,
            "is_representative": call.is_representative, "preferences": _preferences(call), "proposal": _summary(proposal),
            "state_version": call.state_version}


async def edit_preferences(member_id: str, call_id: str, version: int, changes: dict, key: UUID, request_hash: str) -> dict:
    async with db.connection() as conn:
        is_allowed = partial(_can_use_call, conn, member_id, call_id, is_writing=True)
        if await is_allowed():
            await close_expired(conn, call_id=call_id, is_allowed=is_allowed)
        return await once(conn, member_id, key, request_hash, lambda: _edit_preferences(conn, member_id, call_id, version, changes))


async def _edit_preferences(conn: AsyncConnection, member_id: str, call_id: str, version: int, changes: dict) -> dict:
    await lock_dispatch(conn)
    await repository.lock_calls(conn, [call_id])
    call = await _own_call(conn, call_id, member_id)
    if not call.is_representative:
        raise _not_representative()
    if call.status not in ("REQUESTED", "PROVISIONAL") or (call.mode, call.taxi_type) != ("EXTERNAL_POOL", "MEDIUM"):
        raise ApiError(409, "CALL_NOT_SEARCHING", "상대를 찾는 중인 중형 동승 호출만 바꿀 수 있습니다.")
    if call.state_version != version:
        raise _version_conflict()
    if call.wait_limit_at and call.wait_limit_at <= call.now:  # 대기가 끝난 호출은 한도를 늘려도 되살아나지 않는다
        raise ApiError(409, "WAIT_LIMIT_ELAPSED", "대기 시간이 끝난 호출은 조건을 바꿀 수 없습니다.")
    if call.status == "PROVISIONAL":
        raise ApiError(409, "PROPOSAL_IN_PROGRESS", "진행 중인 제안이 끝난 뒤에 바꿀 수 있습니다.")

    names = {name: column for column, name in MINUTES.items()}
    chosen = {column: getattr(call, column) for column in ("gender_rule", "max_size", *MINUTES)}
    chosen |= {names.get(name, name): value for name, value in changes.items()}
    if chosen["max_size"] is not None and chosen["max_size"] <= call.headcount:
        raise invalid()
    if changes.get("gender_rule") == "ANY" and not call.is_mixed_agreed:
        raise ApiError(409, "MIXED_CONSENT_REQUIRED", "일행 모두 혼성 동승에 동의해야 합니다.")
    if changes.get("gender_rule") == "ANY":  # 후보 계산이 같은 성별만 짝짓는다. 저장하면 상대를 영영 찾지 못한다
        raise ApiError(409, "GENDER_RULE_NOT_SUPPORTED", "중형 동승은 같은 성별끼리만 할 수 있습니다.")
    # 접수 시각은 그대로 둔다. 조건을 바꿔도 이미 기다린 시간은 사라지지 않는다
    wait_limit_at = call.wait_limit_at
    if "wait_limit_minutes" in changes:
        wait_limit_at = call.requested_at + timedelta(minutes=changes["wait_limit_minutes"])
    if wait_limit_at and wait_limit_at <= call.now:
        raise ApiError(409, "WAIT_LIMIT_ELAPSED", "이미 기다린 시간보다 길게 정해 주세요.")

    state_version = await repository.save_preferences(conn, call, chosen, wait_limit_at)
    result = {"call_id": call_id, "requested_at": utc_z(call.requested_at), "wait_limit_at": wait_limit_at and utc_z(wait_limit_at),
              "preferences": {"taxi_type": call.taxi_type, "gender_rule": chosen["gender_rule"], "max_size": chosen["max_size"],
                              **{name: chosen[column] for column, name in MINUTES.items()}}}
    await add_event(conn, "matching.updated", "CALL", call_id, result, state_version)
    return {**result, "state_version": state_version}


async def read_dispatch(member_id: str, call_id: str) -> dict:
    async with db.connection() as conn:
        is_allowed = partial(_can_use_call, conn, member_id, call_id)
        if await is_allowed():
            await close_expired(conn, call_id=call_id, is_allowed=is_allowed, is_reading=True)
        async with _snapshot(conn):
            call = await _own_call(conn, call_id, member_id)
            proposal = await repository.latest_proposal(conn, call_id)
            trip = await repository.read_trip(conn, call_id)
    if call.status in ("CANCELED", "UNMATCHED", "NO_SHOW", "COMPLETED"):
        status = "ENDED"
    elif call.status == "PROVISIONAL":  # 운행이 확정되기 전에는 배정된 것으로 보이지 않게 한다
        status, trip = "WAITING_REPRESENTATIVES" if proposal and proposal.status == "REP_PENDING" else "WAITING_DRIVER", None
    elif trip and trip.status in ("ASSIGNED", "IN_PROGRESS"):
        status = "ASSIGNED"
    elif proposal and proposal.status != "CLOSED":
        status = "CONFIRMING"
    else:
        status = "ENDED" if _is_wait_over(call) else "SEARCHING"
    return {"call_id": call_id, "call_status": call.status, "dispatch_status": status, "proposal": _summary(proposal),
            "trip": trip and {"trip_id": trip.trip_id, "status": trip.status, "assigned_at": utc_z(trip.assigned_at),
                              "pickup_at": utc_z(trip.pickup_at), "entrance": trip.entrance, "driver": {"name": trip.driver_name},
                              "vehicle": {"plate_number": trip.plate_shown, "model": trip.model, "color": trip.color, "taxi_type": trip.taxi_type}},
            "state_version": call.state_version}
