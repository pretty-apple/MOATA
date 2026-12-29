"""중형 동승 제안: 만들기, 대표 응답, 만료, 조회, 매칭 조건 변경.

기사 찾기와 승차 칸 점유는 B(배차)의 일이다. B는 Dispatch를 구현해 connect_dispatch로 한 번 알려 준다.
"""
import logging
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
from dispatch import pickup_change
from dispatch.repository import Canceled, find_job_calls, leave_job, lock
from dispatch.rules import is_receipt
from matching import repository
from matching.engine import Candidate, Request, common_points, ineligible_reason, mismatch

logger = logging.getLogger(__name__)

Check = Callable[[], Awaitable[bool]]  # 요청한 사람이 지금 이 일을 해도 되는지

REP_SECONDS, TOTAL_SECONDS = 45, 90 # P08: 칸을 잡은 때부터 대표 응답, 대표와 기사 응답을 합친 시간
MINUTES = {"walk_limit": "walk_limit_minutes", "wait_limit": "wait_limit_minutes", "detour_limit": "detour_limit_minutes"}
# proposals.close_reason에 그대로 저장하는 이유. 앞의 둘만 그 짝을 다시 제안하지 않는다(repository.excluded_pairs)
REP_REJECTED, REP_TIMEOUT, CALL_CANCELED, NO_DRIVER = "REP_REJECTED", "REP_TIMEOUT", "CALL_CANCELED", "NO_DRIVER"
# 나머지 상세 사유는 close_reason에 RECHECK_FAILED로 저장하고, 상세 사유는 dispatch_events.reason에만 남긴다
RECHECK_FAILED = "RECHECK_FAILED"
DEADLINE_PASSED, OFFER_INVALID, HOLD_LOST = "DEADLINE_PASSED", "OFFER_INVALID", "HOLD_LOST"


class StaleCandidate(Exception):
    """계산한 뒤 사정이 바뀌어 이 후보로는 제안할 수 없다. 다시 계산한다."""


class HandoffDeferred(Exception):
    """기사를 고를 자료가 아직 없다. 제안과 할 일을 그대로 두고 다음에 다시 넘긴다."""


class HandoffClosed(Exception):
    """기사를 요청할 수 없다고 확인됐다. 매칭이 이 이유로 제안을 닫는다."""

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
    held_at: datetime  # 칸을 잡은 시각. 90초와 45초를 여기서부터 센다
    deadline_at: datetime  # 점유와 정차 마감 가운데 이른 시각


class Dispatch(Protocol):
    """B가 구현한다. 모두 넘겨받은 연결의 트랜잭션 안에서만 저장하고 커밋하지 않는다. 오류를 내면 매칭이 한 일도 함께 되돌아간다."""

    async def hold(self, conn: AsyncConnection, proposal_id: str, candidate: Candidate, pickup_at: datetime, *, selected: Any) -> Hold:
        """칸을 임시로 잡는다. 제안과 두 일행의 줄은 이미 있다. 잡지 못하면 StaleCandidate를 낸다. selected는 create에 준 값 그대로다."""

    async def is_held(self, conn: AsyncConnection, proposal_id: str) -> bool:
        """점유 줄을 잠그고 아직 살아 있는지 답한다. 앞당겨진 한도가 있으면 점유의 마감도 줄인다."""

    async def release(self, conn: AsyncConnection, proposal_id: str, reason: str, canceled: Canceled | None = None) -> None:
        """점유를 푼다. 이미 풀렸으면 아무것도 하지 않는다. canceled는 승객이 취소한 호출이고 취소로 끝낸다."""

    async def request_driver(self, conn: AsyncConnection, proposal_id: str, version: int, *, supply: Any) -> None:
        """첫 기사 요청 회차를 저장한다. 지금 정할 수 없으면 HandoffDeferred, 요청할 수 없으면 HandoffClosed를 낸다."""


_dispatch: Dispatch | None = None


def connect_dispatch(dispatch: Dispatch | None) -> None:
    global _dispatch
    _dispatch = dispatch


def _port() -> Dispatch:
    if _dispatch is None:  # 점유를 확인하지 못한 채 제안을 진행하지 않는다
        raise ApiError(503, "DISPATCH_UNAVAILABLE", "지금은 배차를 처리할 수 없습니다. 잠시 후 다시 시도해 주세요.")
    return _dispatch


def _conditions(q: Request) -> dict:
    return {"gender_rule": q.gender_rule, "max_size": q.max_size, "walk_limit_seconds": q.walk_limit_seconds,
            "wait_limit_seconds": q.wait_limit_seconds, "detour_limit_seconds": q.detour_limit_seconds,
            "requested_at": utc_z(q.requested_at), "wait_limit_at": utc_z(q.wait_limit_at)}


async def create(conn: AsyncConnection, candidate: Candidate, quotes: dict[str, Quote], entrance: str, pickup_at: datetime,
                 *, selected: Any = None) -> str:
    """후보 하나를 두 대표에게 제안하고 proposal_id를 준다. 제안과 칸 점유를 같은 트랜잭션에 저장한다.

    selected는 B가 점유할 때 쓰는 선택 근거다. 매칭은 보지 않고 hold에 넘긴다.

    부르기 전에 다른 트랜잭션에서 close_expired를 불러 둔다. 여기서 닫으면 잠금 순서가 어긋난다.
    """
    ids = [p.call_id for p in candidate.parties]
    if set(quotes) != set(ids):
        raise ValueError("일행마다 요금이 하나씩 있어야 한다")
    if not candidate.window.start_at <= pickup_at < candidate.window.end_at:
        raise ValueError("승차 시각이 후보의 시간 구간 밖이다")
    async with conn.transaction():
        await lock(conn)
        await repository.lock_calls(conn, ids)
        requests = {q.call_id: q for q in (await repository.load_requests(conn, ids, uses_policy=selected is not None))[0]}
        excluded = await repository.excluded_pairs(conn, ids)
        now = await repository.db_now(conn)
        if {call_id: q.version for call_id, q in requests.items()} != {p.call_id: p.version for p in candidate.parties}:
            raise StaleCandidate("호출 상태나 조건이 바뀌었다")
        pair = tuple(requests.values())
        if len(pair) != 2 or excluded or any(ineligible_reason(q, now) for q in pair) or mismatch(*pair):
            raise StaleCandidate("함께 제안할 수 없는 호출이다")
        walks = common_points(*pair).get(candidate.pickup_point_id)
        if walks is None:
            raise StaleCandidate("승차 지점이 닫혔거나 걸어갈 수 없다")
        if any((q.route_plan_id, q.route_plan_version) != (candidate.route_plan_id, candidate.route_plan_version) for q in quotes.values()):
            raise StaleCandidate("다른 경로로 낸 견적이다")
        if any(q.pooled_est >= q.solo_est for q in quotes.values()):
            raise StaleCandidate("혼자 탈 때보다 싸지 않다")

        proposal_id, version = await repository.insert_proposal(conn, pickup_at, now + timedelta(seconds=REP_SECONDS), {}, entrance)
        later = int((pickup_at - candidate.window.start_at).total_seconds())
        for party in candidate.parties:
            quote = quotes[party.call_id]
            await repository.insert_offer(conn, proposal_id, party.call_id, requests[party.call_id].representative_id, quote.solo_est,
                                          quote.pooled_est, quote.cap, party.detour_seconds, party.wait_seconds + later)
        hold = await _port().hold(conn, proposal_id, candidate, pickup_at, selected=selected)
        # 대기 한도, 점유, 정차가 먼저 끝나면 그 시각이 마감이다. 남은 시간이 짧다고 따로 막지는 않는다
        total = min(hold.held_at + timedelta(seconds=TOTAL_SECONDS), hold.deadline_at, *(q.wait_limit_at for q in pair))
        rep_deadline = hold.held_at + timedelta(seconds=REP_SECONDS)
        expires_at = min(rep_deadline, total)
        now = await repository.db_now(conn)  # 잠금과 칸을 기다린 시간도 들어간다
        if min(expires_at, pickup_at, *(q.expires_at for q in quotes.values())) <= now:  # 대표 마감이 지난 제안을 내면 답할 틈도 없이 대표 탓으로 닫힌다
            raise StaleCandidate("마감이나 견적의 유효 시간이 지났다")
        if now + timedelta(seconds=max(walks)) > pickup_at:
            raise StaleCandidate("지금 걷기 시작해도 승차 시각에 닿지 못한다")
        await repository.set_plan(conn, proposal_id, expires_at, {
            **candidate.model_dump(mode="json"), "pickup_at": utc_z(pickup_at), "total_expires_at": total.isoformat(),
            "deadline_reason": REP_TIMEOUT if rep_deadline < total else DEADLINE_PASSED,  # 같은 시각이면 대표의 탓으로 보지 않는다
            "conditions": {call_id: _conditions(q) for call_id, q in requests.items()}})
        for party in candidate.parties:
            await repository.record(conn, proposal_id, party.call_id, "PROPOSED", "SYSTEM", version)
        await _announce(conn, "proposal.created", proposal_id, "REP_PENDING", expires_at, ids)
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
    """두 호출 → 구성원 → 제안 → 점유 순으로 잠근 뒤에 읽는다. 그래야 잠금을 기다린 시간도 마감에 들어간다.

    구성원을 잠근 뒤 점유를 묻기 전에 권한을 다시 본다. 기다리는 사이 대표나 일행이 바뀌었으면 None이다.
    """
    if not await repository.lock_proposal(conn, proposal_id, skip_locked):
        return None
    if is_allowed and not await is_allowed():
        return None
    is_held = await _port().is_held(conn, proposal_id)
    await repository.follow_hold(conn, proposal_id)
    return Locked(await repository.read_proposal(conn, proposal_id), await repository.read_offers(conn, proposal_id, member_id), is_held)


def _is_linked(proposal: Any, offer: Any) -> bool:
    """배차가 확보한 제안인지. 영수증은 그런 제안에만 남기므로 확보 기록이 사라져도 알 수 있다."""
    return proposal.rep_by is not None or offer.reply_receipt is not None


def _has_receipt(proposal: Any, offer: Any) -> bool:
    return is_receipt(offer.reply_receipt, proposal.proposal_id, offer.call_id, proposal.version, offer.rep_id, offer.decision)


def _is_too_late_to_walk(proposal: Any, at: datetime) -> bool:
    """at에 걷기 시작하면 승차 시각에 닿지 못하는 일행이 있는지. 배차가 확보한 제안만 걷는 시간을 안다."""
    return proposal.leave_by is not None and at > proposal.leave_by


def _end_reason(locked: Locked) -> str | None:
    """이 제안을 더 진행할 수 없는 상세 사유."""
    proposal, offers = locked.proposal, locked.offers
    if proposal.is_expired:
        if proposal.status != "REP_PENDING":
            return DEADLINE_PASSED
        if proposal.hold_until:  # 저장할 때의 사유가 아니라 지금 마감으로 가린다. 그사이 전체 마감이 앞당겨질 수 있다
            if _is_too_late_to_walk(proposal, min(proposal.rep_by, proposal.hold_until)):  # 답할 시간이 남았을 때 이미 닿을 수 없게 됐다. 대표의 탓이 아니다
                return HOLD_LOST
            return REP_TIMEOUT if proposal.rep_by < proposal.hold_until else DEADLINE_PASSED
        return proposal.route_plan.get("deadline_reason", REP_TIMEOUT)
    if any(o.call_status == "CANCELED" for o in offers):
        return CALL_CANCELED
    is_pair = len(offers) == 2 and all(len({getattr(o, name) for o in offers}) == 2 for name in ("call_id", "party_id", "rep_member_id"))
    if not is_pair or any(not o.is_open or not o.rep_member_id for o in offers):
        return OFFER_INVALID
    if any(o.decision and _is_linked(proposal, o) and not _has_receipt(proposal, o) for o in offers):  # 처음 준 응답을 믿을 수 없다
        return OFFER_INVALID
    if proposal.status == "DRIVER_PENDING" and any(o.decision != "ACCEPTED" for o in offers):
        return OFFER_INVALID
    return None if locked.is_held else HOLD_LOST


async def _close(conn: AsyncConnection, locked: Locked, reason: str, canceled: Canceled | None = None) -> None:
    """제안을 끝내고 칸을 푼다. 짝 제외는 닫은 이유로 정해지므로 셋이 한 트랜잭션에 남는다. reason은 상세 사유다."""
    proposal, ids = locked.proposal, [o.call_id for o in locked.offers]
    close_reason = reason if reason in (REP_REJECTED, REP_TIMEOUT, CALL_CANCELED, NO_DRIVER) else RECHECK_FAILED
    await repository.set_status(conn, proposal.proposal_id, "CLOSED", close_reason=close_reason)
    await _port().release(conn, proposal.proposal_id, reason, **({"canceled": canceled} if canceled else {}))
    await repository.record(conn, proposal.proposal_id, min(ids), repository.HOLD_RELEASE, "SYSTEM", proposal.version, reason, is_done=True)
    await _announce(conn, "proposal.updated", proposal.proposal_id, "CLOSED", proposal.expires_at, ids, close_reason)


async def cancel_pending(conn: AsyncConnection, proposal_id: str, canceled: Canceled) -> bool:
    """아직 기사에게 넘기지 않은 제안을 승객의 취소로 닫는다. 권한을 확인한 쪽의 트랜잭션 안에서 돈다. 넘긴 제안이면 False다."""
    locked = await _lock(conn, proposal_id)
    if not locked or locked.proposal.status not in ("REP_PENDING", "DRIVER_PENDING"):
        return False
    handoff = await repository.lock_unsent_handoff(conn, proposal_id, locked.proposal.version)
    if locked.proposal.status == "DRIVER_PENDING" and not handoff:
        return False
    await _close(conn, locked, CALL_CANCELED, canceled)
    if handoff:
        await repository.complete_handoff(conn, handoff)
    return True


async def _close_ended(conn: AsyncConnection, proposal_id: str, is_allowed: Check | None = None) -> bool:
    async with conn.transaction():
        locked = await _lock(conn, proposal_id, is_allowed=is_allowed)
        if not locked:
            return False
        proposal, handoff = locked.proposal, None
        if proposal.status == "DRIVER_PENDING" and (proposal.is_expired or proposal.rep_by and not locked.is_held):
            # 잠금을 기다리는 사이 consume_next가 넘겼으면 None이다. 넘긴 뒤의 마감은 B가 처리한다
            handoff = await repository.lock_unsent_handoff(conn, proposal_id, proposal.version)
        reason = _end_reason(locked) if proposal.status == "REP_PENDING" or handoff else None
        if reason:
            await _close(conn, locked, reason)
        if handoff:
            await repository.complete_handoff(conn, handoff)
        return reason is not None


async def close_expired(conn: AsyncConnection, proposal_id: str | None = None, call_id: str | None = None, limit: int = 100,
                        is_allowed: Check | None = None) -> int:
    """대표 응답을 기다리다 시간이 지났거나 호출이나 대표가 바뀐 제안, B에 넘기지 못한 채 마감이 지난 제안을 닫는다.

    바로 커밋되도록 다른 SQL을 쓰기 전의 연결을 준다. 승객의 요청이면 권한을 확인한 다음에 is_allowed와 함께 부른다.
    """
    async with conn.transaction():
        found = await repository.ended_proposals(conn, proposal_id, call_id, limit)
    return sum([await _close_ended(conn, ended, is_allowed) for ended in found])


async def consume_next(conn: AsyncConnection, proposal_id: str | None = None, *, supply: Any = None) -> str | None:
    """전원이 동의한 제안 하나를 B의 request_driver에 넘기고 proposal_id를 준다. 넘길 것이 없으면 None.

    일마다 트랜잭션이 하나다. 도중에 죽으면 기사 요청과 처리 표시가 함께 되돌아가 다음 소비자가 다시 받는다.
    그 사이 취소되거나 마감이 지난 제안은 넘기지 않고 닫는다. 다른 SQL을 쓰기 전의 연결을 준다.
    한 건에서 오류가 나면 그 건만 되돌려 다음 호출 때 다시 시도하게 두고 뒤의 일로 넘어간다. 한 번 부르는 동안 같은 일을 두 번 하지 않는다.
    끝까지 하나도 넘기지 못했으면 처음 난 오류를 낸다. proposal_id를 주면 오류를 바로 낸다.
    supply는 부르기 전에 조회한 차량 도착 시각이고 B에 그대로 넘긴다. 자료가 모자라 미룬 일은 오류가 아니다. 새 supply로 다시 부르면 이어 간다.
    """
    seen: list[str] = []
    failure: Exception | None = None
    while True:
        async with conn.transaction():
            job = await repository.peek_handoff(conn, seen, proposal_id)
        if not job:
            if failure:
                raise failure
            return None
        _port()  # 연결되지 않은 것은 한 건의 잘못이 아니다. 모든 일을 돌며 실패하지 않고 바로 알린다
        seen.append(str(job.dispatch_event_id))
        try:
            async with conn.transaction():
                if await _hand_over(conn, job, supply):
                    return job.proposal_id
        except HandoffDeferred as reason:
            logger.info("기사 찾기를 미룬다: %s %s", job.dispatch_event_id, reason)
        except Exception as error:
            if proposal_id:
                raise
            logger.exception("기사 찾기를 넘기지 못해 다시 시도하도록 남긴다: %s", job.dispatch_event_id)
            failure = failure or error


async def _hand_over(conn: AsyncConnection, job: Any, supply: Any) -> bool:
    locked = await _lock(conn, job.proposal_id, skip_locked=True)
    if not locked or not await repository.lock_handoff(conn, job.dispatch_event_id):
        return False
    # version이 다르거나 이미 다음 단계로 간 제안이면 옛일이다. 제안은 그대로 두고 일만 끝낸다
    is_current = job.version == locked.proposal.version and locked.proposal.status == "DRIVER_PENDING"
    reason = _end_reason(locked) if is_current else None
    # 마감을 읽은 뒤 일행과 일을 읽고 잠그는 사이에도 시간이 간다. 요청 직전의 DB 시각으로 다시 본다
    if is_current and not reason:
        now = await repository.db_now(conn)
        if locked.proposal.expires_at <= now:
            reason = DEADLINE_PASSED
        elif _is_too_late_to_walk(locked.proposal, now):
            reason = HOLD_LOST
    if is_current and not reason:
        try:
            async with conn.transaction():  # 요청할 수 없으면 B가 쓰던 것만 되돌리고 닫는다
                await _port().request_driver(conn, job.proposal_id, job.version, supply=supply)
        except HandoffClosed as closed:
            reason = closed.reason
    if reason:
        await _close(conn, locked, reason)
    await repository.complete_handoff(conn, job.dispatch_event_id)
    return is_current and not reason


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
    return call is not None and (call.is_sole_representative is True if is_writing else call.is_representative is not None)


async def respond(member_id: str, proposal_id: str, decision: str, version: int, key: UUID, request_hash: str) -> dict:
    async with db.connection() as conn:
        if await pickup_change.is_change(conn, proposal_id):
            return await pickup_change.respond_as_representative(conn, member_id, proposal_id, decision, version, key, request_hash)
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
    if mine.held_member_id and mine.rep_member_id != mine.held_member_id:  # 대표 자리는 같아도 제안을 받은 회원이 아니다. 저장된 결정과 비교하기 전에 막는다
        raise _not_representative()
    if mine.decision and proposal.version == version:
        if mine.decision != decision:
            raise ApiError(409, "PROPOSAL_ALREADY_RESPONDED", "이미 다르게 응답한 제안입니다.")
        return await _response(conn, member_id, proposal_id, mine.offer_party_id)
    if proposal.status == "CLOSED":
        raise _expired() if proposal.close_detail in (REP_TIMEOUT, DEADLINE_PASSED) else _closed()
    if proposal.version != version:
        raise _version_conflict()
    if proposal.status != "REP_PENDING":
        raise _closed()
    if proposal.is_expired:
        raise _expired()
    if _end_reason(locked):
        raise _closed()

    await repository.save_decision(conn, mine.offer_party_id, decision)
    await repository.record(conn, proposal_id, mine.call_id, f"REP_{decision}", "CUSTOMER", proposal.version)
    # 두 대표가 지금 version에 직접 수락한 기록을 다시 읽어 확인한다
    offers = await repository.read_offers(conn, proposal_id)
    now = await repository.db_now(conn)
    if proposal.expires_at <= now:  # 잠근 뒤에 마감이 지났으면 위에서 저장한 응답도 되돌린다
        raise _expired()
    if _is_too_late_to_walk(proposal, now):
        raise _closed()
    if decision == "DECLINED":
        await _close(conn, locked, REP_REJECTED)
        return await _first_response(conn, member_id, proposal, mine, decision)

    ids, status, expires_at = [o.call_id for o in locked.offers], "REP_PENDING", proposal.expires_at
    if all(o.decision == "ACCEPTED" for o in offers):
        # 제안을 잠근 채 상태를 바꾸므로 이 줄은 제안의 version마다 한 번만 지난다
        status = "DRIVER_PENDING"
        if proposal.hold_until:  # 화면용 사본이 아니라 잠근 뒤 읽은 확보 마감을 쓴다
            expires_at = proposal.hold_until
        elif total := proposal.route_plan.get("total_expires_at"):
            expires_at = datetime.fromisoformat(total)
        await repository.set_status(conn, proposal_id, status, expires_at)
        await repository.record(conn, proposal_id, min(ids), "ALL_ACCEPTED", "SYSTEM", proposal.version)
        await repository.record(conn, proposal_id, min(ids), repository.DRIVER_SEARCH, "SYSTEM", proposal.version)
    await _announce(conn, "proposal.updated", proposal_id, status, expires_at, ids)
    return await _first_response(conn, member_id, proposal, mine, decision)


async def _first_response(conn: AsyncConnection, member_id: str, proposal: Any, mine: Any, decision: str) -> dict:
    """처음 저장한 응답의 결과. 배차가 확보한 제안이면 그 대표가 이 version에 동의했다는 영수증으로 남긴다."""
    response = await _response(conn, member_id, proposal.proposal_id, mine.offer_party_id)
    if proposal.rep_by is not None:
        receipt = {"version": proposal.version, "rep_id": mine.rep_id, "decision": decision, "response": response}
        await repository.save_receipt(conn, mine.offer_party_id, receipt)
    return response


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
            await close_expired(conn, proposal_id=proposal_id, is_allowed=is_allowed)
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
                                     and mine.decision is None and not proposal.is_expired),
            "decision": mine.decision, "replied_at": utc_z(mine.replied_at) if mine.decision else None,
            "companion_count": sum(p["headcount"] for p in plan.get("parties", []) if p["call_id"] != mine.call_id),
            "solo_fare_est": mine.solo_est, "pooled_fare_est": mine.pooled_est, "fare_cap": mine.cap,
            "detour_seconds": mine.detour, "wait_seconds": mine.wait, "duration_seconds": plan.get("duration_seconds"),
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


async def _represented_call(conn: AsyncConnection, call_id: str, member_id: str) -> Any:
    call = await _own_call(conn, call_id, member_id)
    if not call.is_sole_representative:
        raise _not_representative()
    return call


def _preferences(call: Any) -> dict:
    return {"taxi_type": call.taxi_type, "gender_rule": call.gender_rule, "max_size": call.max_size,
            **{name: getattr(call, column) for column, name in MINUTES.items()}}


def _summary(proposal: Any | None) -> dict | None:
    return proposal and {"proposal_id": proposal.proposal_id, "status": proposal.status, "expires_at": utc_z(proposal.expires_at),
                         "decision": proposal.decision, "close_reason": proposal.close_reason}


def _is_wait_over(call: Any) -> bool:
    """대기 한도가 지나 상대를 더 찾지 않는 동승 호출. 진행 중인 제안이 있으면 그 상태를 먼저 알린다."""
    return (call.mode == "EXTERNAL_POOL" and call.status == "REQUESTED"
            and call.wait_limit_at is not None and call.wait_limit_at <= call.now)


async def read_matching(member_id: str, call_id: str) -> dict:
    async with db.connection() as conn:
        is_allowed = partial(_can_use_call, conn, member_id, call_id)
        if await is_allowed():
            await close_expired(conn, call_id=call_id, is_allowed=is_allowed)
        async with _snapshot(conn):
            call = await _own_call(conn, call_id, member_id)
            proposal = await repository.latest_proposal(conn, call_id)
    if call.mode != "EXTERNAL_POOL":
        raise ApiError(409, "NOT_POOL_CALL", "동승을 신청한 호출이 아닙니다.")
    if call.status in ("REQUESTED", "PROVISIONAL") and proposal and proposal.status != "CLOSED":  # 배차가 확보한 동안은 PROVISIONAL이다
        status = {"HELD": "SEARCHING", "REP_PENDING": "PROPOSED"}.get(proposal.status, "DISPATCHING")
    elif call.status != "REQUESTED":
        status = "MATCHED" if call.status in ("PROVISIONAL", "CONFIRMED", "BOARDED", "COMPLETED") else "ENDED"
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
    await _represented_call(conn, call_id, member_id)  # 바꿀 수 없는 사람이 배차 전체와 다른 일행의 호출을 잠그지 않게 먼저 거른다
    await lock(conn)
    together = await find_job_calls(conn, call_id)
    await repository.lock_calls(conn, {call_id, *together})
    call = await _represented_call(conn, call_id, member_id)  # 기다리는 사이 대표가 바뀌었을 수 있다
    if (call.status, call.mode, call.taxi_type) != ("REQUESTED", "EXTERNAL_POOL", "MEDIUM"):
        raise ApiError(409, "CALL_NOT_SEARCHING", "상대를 찾는 중인 중형 동승 호출만 바꿀 수 있습니다.")
    if call.state_version != version:
        raise _version_conflict()
    if call.wait_limit_at and call.wait_limit_at <= call.now:  # 대기가 끝난 호출은 한도를 늘려도 되살아나지 않는다
        raise ApiError(409, "WAIT_LIMIT_ELAPSED", "대기 시간이 끝난 호출은 조건을 바꿀 수 없습니다.")
    proposal = await repository.latest_proposal(conn, call_id)
    if proposal and proposal.status != "CLOSED":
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

    is_changed = wait_limit_at != call.wait_limit_at or any(value != getattr(call, column) for column, value in chosen.items())
    state_version = call.state_version
    if is_changed:
        await leave_job(conn, [i for i in together if i != call_id])
        state_version = await repository.save_preferences(conn, call, chosen, wait_limit_at)
    result = {"call_id": call_id, "requested_at": utc_z(call.requested_at), "wait_limit_at": wait_limit_at and utc_z(wait_limit_at),
              "preferences": {"taxi_type": call.taxi_type, "gender_rule": chosen["gender_rule"], "max_size": chosen["max_size"],
                              **{name: chosen[column] for column, name in MINUTES.items()}}}
    if is_changed:  # 같은 값이면 진행 중인 매칭을 버리지 않고 알리지도 않는다
        await add_event(conn, "matching.updated", "CALL", call_id, result, state_version)
    return {**result, "state_version": state_version}


async def read_dispatch(member_id: str, call_id: str) -> dict:
    async with db.connection() as conn:
        is_allowed = partial(_can_use_call, conn, member_id, call_id)
        if await is_allowed():
            await close_expired(conn, call_id=call_id, is_allowed=is_allowed)
        async with _snapshot(conn):
            call = await _own_call(conn, call_id, member_id)
            proposal = await repository.latest_proposal(conn, call_id)
            trip = await repository.read_trip(conn, call_id)
    if call.status in ("CANCELED", "UNMATCHED", "NO_SHOW", "COMPLETED"):
        status = "ENDED"
    elif trip and trip.status in ("ASSIGNED", "IN_PROGRESS"):
        status = "ASSIGNED"
    elif proposal and proposal.status != "CLOSED":
        status = {"HELD": "SEARCHING", "REP_PENDING": "WAITING_REPRESENTATIVES", "DRIVER_PENDING": "WAITING_DRIVER"}.get(proposal.status, "CONFIRMING")
    else:
        status = "ENDED" if _is_wait_over(call) else "SEARCHING"
    return {"call_id": call_id, "call_status": call.status, "dispatch_status": status, "proposal": _summary(proposal),
            "trip": trip and {"trip_id": trip.trip_id, "status": trip.status, "assigned_at": utc_z(trip.assigned_at),
                              "pickup_at": utc_z(trip.pickup_at), "entrance": trip.entrance, "driver": {"name": trip.driver_name},
                              "vehicle": {"plate_number": trip.plate_shown, "model": trip.model, "color": trip.color, "taxi_type": trip.taxi_type}},
            "state_version": call.state_version}
