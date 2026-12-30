"""중형 동승 제안: 만들기, 대표 응답, 만료, 조회, 매칭 조건 변경.

기사 찾기와 승차 칸 점유는 B(배차)의 일이다. B는 Dispatch를 구현해 connect_dispatch로 한 번 알려 준다.
쓰는 트랜잭션은 모두 배차 공통 잠금(lock_dispatch)부터 얻는다. 그래야 B의 확보, 해제, 정리와 엇갈리지 않는다.
"""
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from psycopg import AsyncConnection, Rollback
from psycopg.errors import LockNotAvailable

from boarding.current import call_not_found, invalid
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.outbox import add_event
from dispatch import pickup_change, reregistration, search
from dispatch.repository import lock as lock_dispatch
from matching import repository
from matching.engine import Candidate, Request, common_points, ineligible_reason, mismatch

if TYPE_CHECKING:  # B의 취소 기능과 함께 들어온다. 아직 없는 저장소에서도 이 모듈을 불러올 수 있게 실행할 때는 가져오지 않는다
    from dispatch.repository import Canceled

log = logging.getLogger("uvicorn.error")

Check = Callable[[], Awaitable[bool]]  # 요청한 사람이 지금 이 일을 해도 되는지
ProposalCheck = Callable[[str], Awaitable[bool]]  # 요청한 사람이 지금 이 제안을 정리해도 되는지

REP_SECONDS, TOTAL_SECONDS = repository.REP_SECONDS, repository.TOTAL_SECONDS
MINUTES = {"walk_limit": "walk_limit_minutes", "wait_limit": "wait_limit_minutes", "detour_limit": "detour_limit_minutes"}
# proposals.close_reason에 그대로 저장하는 이유. 앞의 둘만 그 짝을 다시 제안하지 않는다(repository.excluded_pairs)
REP_REJECTED, REP_TIMEOUT, CALL_CANCELED = "REP_REJECTED", repository.REP_TIMEOUT, "CALL_CANCELED"
# 나머지 상세 사유는 close_reason에 RECHECK_FAILED로 저장하고, 상세 사유는 dispatch_events.reason에만 남긴다
RECHECK_FAILED = "RECHECK_FAILED"
DEADLINE_PASSED, OFFER_INVALID, HOLD_LOST = repository.DEADLINE_PASSED, "OFFER_INVALID", "HOLD_LOST"
NO_DRIVER = "NO_DRIVER"  # B가 기사를 찾지 못해 HandoffClosed로 알릴 때만 쓴다
NOT_FROM_HANDOFF = (REP_REJECTED, REP_TIMEOUT, CALL_CANCELED)  # 매칭만 정하는 사유라 HandoffClosed로는 받지 않는다


class StaleCandidate(Exception):
    """계산한 뒤 사정이 바뀌어 이 후보로는 제안할 수 없다. 다시 계산한다."""


class HandoffDeferred(Exception):
    """지금은 기사를 찾을지 정할 수 없다. 이번에 쓴 것만 되돌리고 점유와 할 일은 남겨 다음에 다시 넘긴다."""


class HandoffClosed(Exception):
    """기사를 더 찾을 수 없어 제안을 닫는다. NO_DRIVER는 그대로, 나머지(HOLD_EXPIRED, HANDOFF_LOST 등)는 RECHECK_FAILED로 닫고 상세 사유로 남긴다.

    대표 탓이나 취소를 뜻하는 사유(NOT_FROM_HANDOFF)는 받지 않는다. 짝을 잘못 제외하거나 취소로 잘못 알리게 된다.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _HandoffBusy(Exception):
    """B가 푼 뒤에 할 일을 잠그지 못했거나 그사이 사라졌다. 푼 것까지 모두 되돌리고 이번에는 처리하지 않은 것으로 한다."""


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
    hold_expires_at: datetime  # 점유가 끝나는 시각. 대기 한도, 견적, 정차, 승차 시각이 먼저면 그 시각이다
    respond_by: datetime | None = None  # 대표 응답 마감. B는 주지 않고 dispatch_context에 남기므로 거기서 읽는다


class Selected(Protocol):
    """B가 고른 결과. 매칭은 아래 ID로 B가 저장한 작업과 확보 근거를 찾아 대조하고, 받은 객체는 hold에 그대로 돌려준다.

    quote_id가 없는 것은 시험용 대역뿐이다. 그때는 저장한 작업 대신 지금 DB의 그룹과 위치를 직접 대조한다.
    """
    job_id: str
    candidate_id: str
    quote_id: str


class Dispatch(Protocol):
    """B가 구현한다. 모두 넘겨받은 연결의 트랜잭션 안에서만 저장하고 커밋하지 않는다. 오류를 내면 매칭이 한 일도 함께 되돌아간다.

    매칭이 배차 공통 잠금을 먼저 얻고 부른다.
    """

    async def hold(self, conn: AsyncConnection, proposal_id: str, candidate: Candidate, pickup_at: datetime, *, selected: Selected) -> Hold:
        """칸을 임시로 잡고 두 호출을 이 제안의 것(PROVISIONAL)으로 바꾼다. 제안과 두 일행의 줄은 이미 있다.

        새로 잡지 못했으면(REPLAY, REJECTED, DEFERRED) 예외를 낸다. 다시 계산하면 되는 것은 StaleCandidate다.
        """

    async def is_held(self, conn: AsyncConnection, proposal_id: str) -> bool:
        """점유 줄을 잠그고 아직 살아 있는지 답한다. 한도가 앞당겨졌으면 칸 예약과 대표 마감을 줄여 저장한다."""

    async def release(self, conn: AsyncConnection, proposal_id: str, reason: str, canceled: "Canceled | None" = None) -> None:
        """이 제안이 쥔 칸과 호출만 푼다. 이미 풀렸으면 아무것도 하지 않는다.

        canceled는 cancel_pending이 B에게서 받은 것이고 그때만 넘긴다. B는 그 호출을 다시 찾게 하지 않고 취소로 끝낸다.
        """

    async def request_driver(self, conn: AsyncConnection, proposal_id: str, version: int, **supply: Any) -> None:
        """첫 기사 요청 회차를 저장한다. 저장하지 못하면 HandoffDeferred나 HandoffClosed를 낸다.

        제안을 지정하지 않은 consume_next는 supply를 늘 넘기고, 모르면 None이다. 제안을 지정했으면 supply를 받았을 때만 넘긴다.
        아직 만들지 않았으면 NotImplementedError를 내고, 점유와 할 일은 그대로 남는다.
        """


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


def _check_selected(candidate: Candidate, selected: Selected, job: Any, people: list[Any], requests: dict[str, Request], pickup_at: datetime) -> list[int]:
    """B가 저장한 작업에서 고른 후보가 지금 DB의 두 일행과 맞는지 보고 일행마다 걷는 시간을 준다.

    근거가 없거나 읽을 수 없으면 지금 값으로 대신하지 않고 멈춘다. 도착 시각, 우회, 거리가 저장한 후보와 같은지와
    작업을 등록할 때의 회원과 하차 위치는 B가 hold에서 대조한다.
    """
    try:
        return _read_walks(candidate, selected, job, people, requests, pickup_at)
    except (AttributeError, LookupError, TypeError, ValueError) as e:
        raise StaleCandidate("B가 고른 근거를 읽을 수 없다") from e


def _read_walks(candidate: Candidate, selected: Selected, job: Any, people: list[Any], requests: dict[str, Request], pickup_at: datetime) -> list[int]:
    if selected.candidate_id != candidate.candidate_id:
        raise StaleCandidate("B가 고른 후보가 아니다")
    sent = {c["call_id"]: c for c in job.request_body["calls"]}
    snapshots = {p["party_id"]: p for p in job.request_body["party_snapshots"]}
    route, = [c["route_plan"] for c in job.result_body["candidates"] if c["candidate_id"] == selected.candidate_id]
    detours = {x["participant_id"]: x["detour_seconds"] for x in route["passenger_times"]}
    walks, drops, call_of = [], {}, {}
    for party in candidate.parties:
        q, call, snapshot = requests[party.call_id], sent[party.call_id], snapshots[party.party_id]
        here = {m.participant_id: m for m in people if m.call_id == q.call_id}
        route_version, = {m.route_version for m in here.values()}
        if ((party.party_id, party.headcount, call["party_id"], call["version"], snapshot["rep_id"])
                != (q.party_id, q.headcount, q.party_id, q.version, q.representative_id)
                or call["party_route_version"] != route_version or snapshot["route_version"] != route_version):
            raise StaleCandidate("일행이 바뀌었다")
        group = search.GROUPS.get(q.gender)
        if group is None or {party.matching_group, candidate.matching_group} != {f"MEDIUM:{group}"}:
            raise StaleCandidate("일행의 그룹이 바뀌었다")
        # 참여자는 순서가 아니라 ID로 맞춘다
        seats = sorted((x["participant_id"], x["eligible"], x["pool_consent"], x["matching_group"]) for x in snapshot["participants"])
        if seats != sorted((who, True, m.pool_consent, group) for who, m in here.items()):
            raise StaleCandidate("참여자가 바뀌었다")
        drops |= {x["participant_id"]: x["dropoff_id"] for x in snapshot["participants"]}
        call_of |= dict.fromkeys(here, q.call_id)
        walk = [x["walk_seconds"] for x in call["pickup_candidates"] if x["pickup_point_id"] == candidate.pickup_point_id][0]
        if walk > q.walk_limit_seconds or max(detours[who] for who in here) > q.detour_limit_seconds or pickup_at >= q.wait_limit_at:
            raise StaleCandidate("도보나 우회나 대기 한도를 넘는다")
        walks.append(walk)
    if candidate.headcount != len(drops):
        raise StaleCandidate("인원이 바뀌었다")
    # 저마다 자기 하차 지점에서 한 번만 내려야 한다. 같은 일행끼리 바뀐 것도 여기서 걸린다
    if sorted((who, stop["stop_id"]) for stop in route["stops"] for who in stop["alight"]) != sorted(drops.items()):
        raise StaleCandidate("하차 위치가 바뀌었다")
    if ([(stop.point_id, list(stop.call_ids)) for stop in candidate.stops]
            != [(stop["stop_id"], sorted({call_of[who] for who in stop["alight"]})) for stop in route["stops"]]):
        raise StaleCandidate("하차 순서가 저장한 경로와 다르다")
    return walks


def _confirm_hold(hold: Any, saved: Any | None, selected: Selected, call_ids: list[str]) -> Hold:
    """B가 준 두 시각이 B가 저장한 확보 근거와 같은지 보고 대표 응답 마감을 채운다."""
    if not isinstance(hold, Hold) or saved is None:
        raise ValueError("B가 확보한 근거가 없다")
    if ((saved.job_id, saved.candidate_id, saved.quote_id, saved.held_at, saved.expires_at)
            != (selected.job_id, selected.candidate_id, selected.quote_id, hold.held_at, hold.hold_expires_at)
            or hold.respond_by not in (None, saved.rep_by) or not isinstance(saved.calls, dict) or set(saved.calls) != set(call_ids)):
        raise ValueError("B의 확보 결과가 저장한 근거와 다르다")
    return replace(hold, respond_by=saved.rep_by)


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
    B의 후보는 하차 지점과 그룹의 이름이 우리 것과 다르므로, 같은 이름으로 적힌 B의 작업에 대조한다.
    부르기 전에 다른 트랜잭션에서 close_expired를 불러 둔다. 여기서 닫으면 잠금 순서가 어긋난다.
    """
    ids = [p.call_id for p in candidate.parties]
    if set(quotes) != set(ids):
        raise ValueError("일행마다 요금이 하나씩 있어야 한다")
    if not candidate.window.start_at <= pickup_at < candidate.window.end_at:
        raise ValueError("승차 시각이 후보의 시간 구간 밖이다")
    async with conn.transaction():
        await lock_dispatch(conn)
        if not await repository.lock_calls(conn, ids):
            raise StaleCandidate("잠그는 사이 호출이나 일행이 바뀌었다")
        owners = await repository.read_owners(conn, ids)
        if selected is None or not selected.job_id or [o.dispatch_job_id for o in owners] != [selected.job_id] * 2:
            raise StaleCandidate("이 매칭 작업이 쥔 호출이 아니다")
        requests = {q.call_id: q for q in (await repository.load_requests(conn, ids, selected.job_id))[0]}
        excluded = await repository.excluded_pairs(conn, ids)
        now = await repository.db_now(conn)
        if {call_id: q.version for call_id, q in requests.items()} != {p.call_id: p.version for p in candidate.parties}:
            raise StaleCandidate("호출 상태나 조건이 바뀌었다")
        pair = tuple(requests.values())
        if len(pair) != 2 or excluded or any(ineligible_reason(q, now) for q in pair) or mismatch(*pair):
            raise StaleCandidate("함께 제안할 수 없는 호출이다")
        local_walks = common_points(*pair).get(candidate.pickup_point_id)
        if local_walks is None:
            raise StaleCandidate("승차 지점이 닫혔거나 걸어갈 수 없다")
        is_recorded = hasattr(selected, "quote_id")  # B가 작업과 견적을 저장해 두고 고른 것인지
        if is_recorded:  # 걷는 시간은 직선거리로 어림한 local_walks가 아니라 B가 저장한 값을 쓴다
            job, people = await repository.read_job(conn, selected.job_id), await repository.read_people(conn, ids)
            walks = _check_selected(candidate, selected, job, people, requests, pickup_at)
        else:
            _check_party(candidate, requests, pickup_at)
            walks = local_walks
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
        if is_recorded:
            saved = await repository.read_held(conn, proposal_id)
            hold = _confirm_hold(hold, saved, selected, ids)
            limits += [saved.secure_by, saved.quote_until]
        _check_hold(hold, limits, started_at, now)
        if held_by != [("PROVISIONAL", proposal_id)] * 2:
            raise ValueError("B가 두 호출을 이 제안의 것으로 바꾸지 않았다")
        if hold.respond_by <= now:  # 남은 시간이 짧다고 따로 막지는 않는다
            raise StaleCandidate("대표가 응답할 시간이 남지 않았다")
        if now + timedelta(seconds=max(walks)) > pickup_at:
            raise StaleCandidate("지금 걷기 시작해도 승차 시각에 닿지 못한다")
        await repository.set_plan(conn, proposal_id, hold.respond_by, {
            **candidate.model_dump(mode="json"), "pickup_at": utc_z(pickup_at), "held_at": hold.held_at.isoformat(),
            "respond_by": hold.respond_by.isoformat(), "total_expires_at": hold.hold_expires_at.isoformat(),
            "deadline_reason": repository.deadline_reason(hold.respond_by, hold.hold_expires_at),
            "conditions": {call_id: _conditions(q) for call_id, q in requests.items()}})
        for call_id in ids:
            await repository.record(conn, proposal_id, call_id, "PROPOSED", "SYSTEM", version)
        await _announce(conn, "proposal.created", proposal_id, "REP_PENDING", hold.respond_by, ids)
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
    basis: str | None = None  # 확보 근거의 흠. repository.judge_basis를 본다
    is_origin_canceled: bool = False  # 한 일행의 줄만 남았는데 처음의 두 호출 가운데 취소된 것이 있는지
    is_old_hold: bool = False  # 두 호출이 모두 취소된 옛 제안이지만 B의 근거로 확보한 것이 확인됐는지. repository.is_old_hold를 본다
    is_agreed: bool = False  # 전원이 동의했고 지금 version의 기사 찾기가 아직 남아 있는지. 잠그지 않고 본 것이다
    # B가 점유를 잠근 뒤에 잠근 기사 찾기. 지금 version의 것을 잠그지 못했으면 비어 있다.
    # 점유를 묻지 않았거나 물어보니 끝난 제안이면 None이고, B가 푼 뒤에 _end가 잠근다
    handoffs: list[Any] | None = None


async def _lock(conn: AsyncConnection, proposal_id: str, member_id: str | None = None, skip_locked: bool = False,
                is_allowed: Check | None = None, is_asking: bool = True) -> Locked | None:
    """배차 공통 잠금 → 두 호출과 딸린 줄 → 제안 → 두 일행의 줄 → 점유 → 할 일 순으로 잠근 뒤에 읽는다. 마감은 그 뒤의 DB 시각으로 따로 본다.

    skip_locked면 공통 잠금도 기다리지 않고, 하나라도 남이 쓰는 중이면 None이다.
    구성원을 잠근 뒤 점유를 묻기 전에 권한을 다시 본다. 기다리는 사이 대표나 일행이 바뀌었으면 None이다.
    점유는 매칭이 아직 맡고 있고 두 줄과 두 호출과 칸 예약이 온전한 제안만 B에 묻는다. B는 줄이 다 있다고 보고 읽으므로,
    줄을 잃었거나 끝났거나 남의 것이 된 제안을 물으면 오류가 나거나 다른 제안의 점유를 건드린다. 확보 근거를 읽을 수 없거나 어긋난 제안도 묻지 않는다.
    칸 예약과 구역, 정책, 칸은 B가 is_held에서 잠근다. 매칭은 먼저 잠그지 않고, B가 잠근 뒤에 근거를 다시 읽어 판정한다.
    전원이 동의한 제안은 지금 version의 할 일이 남아 있을 때만 매칭이 맡고 있다. 옛 version의 일만 남았으면 이미 B의 것이다.
    전원이 동의했다는데 그 기록이 온전하지 않으면 넘길 수 없으므로 역시 묻지 않는다.
    지금 version의 할 일을 남이 하나라도 쥐고 있으면 넘기거나 닫을 수 없으므로, B가 앞당긴 마감까지 점유를 묻기 전으로 되돌린다.
    점유를 묻지 않은 제안의 할 일은 여기서 잠그지 않는다. B가 풀며 칸을 잠그기 전에 할 일을 쥐면 순서가 거꾸로 되기 때문이다.
    B가 확인한 뒤 다시 읽은 근거, 동의, 마감으로 끝난 것이 드러난 제안도 같다. 응답(member_id)은 전원이 동의한 제안을 닫지 않으므로,
    그때는 B가 앞당긴 마감까지 점유를 묻기 전으로 되돌린다.
    is_asking이 False면 두 일행의 줄까지만 잠그고 누구의 제안인지만 읽는다. 점유를 묻거나 마감을 옮기거나 할 일을 잠그지 않는다.
    """
    if not skip_locked:
        await lock_dispatch(conn)
    elif not await repository.try_lock_dispatch(conn):
        return None
    if not await repository.lock_proposal(conn, proposal_id, skip_locked):
        return None
    if is_allowed and not await is_allowed():
        return None

    async def read(is_held: bool) -> Locked:
        proposal, offers = await repository.read_proposal(conn, proposal_id), await repository.read_offers(conn, proposal_id, member_id)
        is_origin_canceled = len(offers) == 1 and await repository.is_origin_canceled(conn, proposal_id, offers[0].call_id)
        is_unowned = len(offers) == 2 and all(o.is_canceled for o in offers) and not _was_held(proposal.route_plan)
        is_old_hold = is_unowned and any(repository.is_old_hold(e) for e in await repository.read_basis(conn, proposal_id))
        return Locked(proposal, offers, is_held, is_origin_canceled=is_origin_canceled, is_old_hold=is_old_hold)
    locked = await read(False)
    proposal = locked.proposal
    is_agreed = proposal.status == "DRIVER_PENDING" and await repository.has_handoff(conn, proposal_id, proposal.version)
    locked = replace(locked, is_agreed=is_agreed)
    if not is_asking:
        return locked

    async def lock_handoffs() -> list[Any] | None:
        """옛 version의 일만 남은 것과 가려, 지금 version의 일이 남았는데 잠그지 못했으면 None."""
        handoffs = await repository.lock_handoffs(conn, proposal_id)
        return None if is_agreed and all(h.version != proposal.version for h in handoffs) else handoffs

    async def judge(is_followed: bool) -> tuple[Any | None, str | None]:
        evidence = next(iter(await repository.read_basis(conn, proposal_id)), None)
        return evidence, evidence and repository.judge_basis(evidence, is_followed)
    is_judged = (is_agreed or proposal.status == "REP_PENDING") and _is_ours(locked) and not _lost_reason(locked)
    if is_judged:  # 예약을 잃은 것도 근거와 대조한다. 그래야 마감이 지난 뒤에도 시간만 지난 것과 가린다
        locked = replace(locked, basis=(await judge(False))[1])
    is_consent_lost = is_agreed and not _is_all_accepted(proposal, locked.offers)
    if not is_judged or locked.basis or is_consent_lost or proposal.held_until is None:
        return locked
    async with conn.transaction():
        is_held = await _port().is_held(conn, proposal_id)
        evidence, basis = await judge(True)
        if not basis and evidence and repository.is_held_by_dispatch(evidence):
            await _match_hold(conn, evidence)
        elif not basis:
            await _follow_hold(conn, await repository.read_proposal(conn, proposal_id))
        # 점유를 기다린 사이 바뀐 예약과 응답, 앞당긴 마감도 다시 읽는다
        latest = replace(await read(is_held), basis=basis, is_agreed=is_agreed)
        if _end_reason(latest, await repository.db_now(conn)):  # 닫을 제안이면 할 일은 B가 푼 뒤에 _end가 잠근다
            if is_agreed and member_id is not None:
                raise Rollback
            return latest
        if (handoffs := await lock_handoffs()) is None:
            raise Rollback  # 이 블록에서 쓴 것만 되돌아가고 아래로 이어진다
        return replace(latest, handoffs=handoffs)
    return replace(locked, handoffs=[])


def _exact(saved: str | None, at: datetime) -> str:
    """저장한 글이 이미 그 시각이면 그대로 둔다. 표기만 다른 것으로 제안을 다시 쓰지 않는다."""
    return saved if saved is not None and datetime.fromisoformat(saved) == at else at.isoformat()


async def _match_hold(conn: AsyncConnection, e: Any) -> None:
    """실제 B의 근거가 모두 맞는 제안의 마감을 B가 잠근 예약에 맞춘다. 처음 보는 때가 마감 뒤여도 같은 마감이 남는다.

    전체 마감의 사본이 예약보다 일러도 예약을 따른다. 전원이 동의한 뒤에는 지난 대표 마감과 그 까닭을 고치지 않는다.
    두 시각이 없는 옛 제안은 B의 근거로 채운다.
    """
    plan = {**e.route_plan, "held_at": _exact(e.route_plan.get("held_at"), e.held_at),
            "total_expires_at": _exact(e.route_plan["total_expires_at"], e.held_until)}
    expires_at = e.held_until
    if e.status == "REP_PENDING":
        expires_at = e.rep_by
        plan |= {"respond_by": _exact(plan.get("respond_by"), e.rep_by), "deadline_reason": repository.deadline_reason(e.rep_by, e.held_until)}
    elif "respond_by" not in plan:
        plan["respond_by"] = e.rep_by.isoformat()
    if (expires_at, plan) != (e.expires_at, e.route_plan):
        await repository.set_plan(conn, e.proposal_id, expires_at, plan)


def _earlier(saved: str, limit: datetime) -> str:
    return saved if datetime.fromisoformat(saved) <= limit else limit.isoformat()


async def _follow_hold(conn: AsyncConnection, proposal: Any) -> None:
    """B의 근거를 다 갖추지 않은 제안(시험용 대역)에 is_held에서 앞당긴 마감을 옮긴다. 늘리지 않는다. 실제 제안은 _match_hold를 쓴다.

    예약이 이미 끝났으면 B가 대표 마감까지 함께 앞당긴 때만 옮긴다. 예약만 먼저 끝난 것은 마감이 아니라 칸을 잃은 것이다.
    """
    until, rep_by, plan = proposal.held_until, proposal.rep_by, proposal.route_plan
    if until is None or not proposal.is_hold_live and (rep_by is None or rep_by > until):
        return
    is_rep_waiting = proposal.status == "REP_PENDING"
    expires_at = min(proposal.expires_at, until, rep_by if is_rep_waiting and rep_by else until)
    if _was_held(plan) and plan.get("total_expires_at"):
        plan = {**plan, "total_expires_at": _earlier(plan["total_expires_at"], until)}
        if is_rep_waiting:
            plan["respond_by"] = _earlier(plan["respond_by"], expires_at)
            if until <= proposal.expires_at:  # 전체 마감이 대표 마감과 같아졌으므로 대표 탓이 아니다
                plan["deadline_reason"] = DEADLINE_PASSED
    if (expires_at, plan) != (proposal.expires_at, proposal.route_plan):
        await repository.set_plan(conn, proposal.proposal_id, expires_at, plan)


def _is_hold_lost(proposal: Any, now: datetime) -> bool:
    """칸 예약이 없거나 풀렸거나 대표 응답 마감보다 먼저 끝났는지.

    B의 is_held는 지금 살아 있는지만 답하므로, 마감까지 버틴 점유를 늦게 정리할 때와 마감 전에 잃은 때를 가리지 못한다. 그래서 예약을 직접 본다.
    """
    return proposal.held_until is None or proposal.held_until < min(proposal.expires_at, now)


def _is_walk_late(proposal: Any, now: datetime) -> bool:
    """마감보다 먼저, 지금 걷기 시작해도 승차 시각에 닿지 못하게 됐는지. 출발해야 하는 시각 정각까지는 된다."""
    return proposal.leave_by is not None and proposal.leave_by < min(proposal.expires_at, now)


def _is_pair(offers: list[Any]) -> bool:
    """서로 다른 두 일행의 제안이고 제안을 받은 대표가 둘 다 지금도 대표인지."""
    return (len(offers) == 2 and all(o.rep_member_id for o in offers)
            and all(len({getattr(o, name) for o in offers}) == 2 for name in ("call_id", "party_id", "rep_member_id")))


def _is_all_accepted(proposal: Any, offers: list[Any], answering: str | None = None) -> bool:
    """두 대표가 지금 version에 수락했고 그 기록이 모두 온전한지.

    answering은 지금 처음 답하는 줄의 offer_party_id다. 영수증은 응답을 만든 뒤에 저장하므로 그 줄만 기록을 보지 않는다.
    """
    return len(offers) == 2 and all(
        o.decision == "ACCEPTED" and (o.offer_party_id == answering or repository.is_consent_right(proposal.proposal_id, proposal.version, o))
        for o in offers)


def _plan(proposal: Any) -> dict:
    """저장한 경로. 읽을 수 없으면 비어 있는 것으로 본다."""
    return proposal.route_plan if isinstance(proposal.route_plan, dict) else {}


def _dicts(value: Any) -> list[dict]:
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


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


def _lost_reason(locked: Locked) -> str | None:
    """점유를 묻지 않고도 끝난 것을 알 수 있는 사유. 취소가 먼저다. 줄이나 호출을 이미 놓쳤으면 마감이 지났어도 대표 탓이 아니다.

    취소된 호출은 그 일행의 줄까지 사라졌어도 취소다.
    """
    if locked.is_origin_canceled or any(o.is_canceled for o in locked.offers):
        return CALL_CANCELED
    return OFFER_INVALID if _is_offer_lost(locked) or not all(o.is_owned for o in locked.offers) else None


def _end_reason(locked: Locked, now: datetime) -> str | None:
    """이 제안을 더 진행할 수 없는 상세 사유. 취소가 마감보다 먼저다. now는 모두 잠근 뒤의 DB 시각이다."""
    proposal, offers = locked.proposal, locked.offers
    if reason := _lost_reason(locked):
        return reason
    if proposal.status == "REP_PENDING" and _is_hold_lost(proposal, now):  # 칸을 먼저 잃었으면 마감이 지났어도 대표 탓이 아니다
        return HOLD_LOST
    if locked.basis == repository.UNREADABLE or _is_walk_late(proposal, now):
        return HOLD_LOST
    # 응답했다는데 남긴 기록이 온전하지 않으면 동의를 받았다고 볼 수 없다. 기록을 잃은 것이라 마감이 지났어도 대표 탓이 아니다
    if not all(repository.is_consent_right(proposal.proposal_id, proposal.version, o) for o in offers):
        return OFFER_INVALID
    # 확보 근거가 어긋났으면 마감이 지났어도 그 탓으로 끝난 것이다. 시간만 지난 것과 가린다
    is_damaged = locked.basis == repository.DAMAGED
    if proposal.expires_at <= now and not is_damaged:
        return _deadline_reason(proposal)
    if not _is_pair(offers):
        return OFFER_INVALID
    if proposal.status == "DRIVER_PENDING" and any(o.decision != "ACCEPTED" for o in offers):
        return OFFER_INVALID
    return None if locked.is_held and not is_damaged else HOLD_LOST


def _deadline_reason(proposal: Any) -> str:
    """마감이 지난 까닭. 대표 마감이 먼저였다고 적혀 있지 않은 이상한 값이면 대표 탓으로 보지 않는다."""
    if proposal.status != "REP_PENDING":
        return DEADLINE_PASSED
    return REP_TIMEOUT if _plan(proposal).get("deadline_reason", REP_TIMEOUT) == REP_TIMEOUT else DEADLINE_PASSED


def _is_ours(locked: Locked) -> bool:
    """매칭이 닫거나 넘겨도 되는 제안인지. 두 일행의 제안이고 호출을 쥔 근거가 있어야 한다. repository.ended_proposals와 같은 기준이다.

    한 일행의 줄을 잃었어도 두 일행으로 칸을 잡은 기록이 있으면 두 일행의 제안으로 본다. 그래야 남은 호출과 칸이 풀린다.
    지금 쥔 호출이 있으면 된다. 모두 취소돼 소유자가 지워졌으면, create가 칸을 잡은 뒤에만 남기는 held_at과 respond_by로 가린다.
    두 시각을 남기기 전의 제안은 B가 남긴 확보 근거가 모두 맞을 때만(is_old_hold) 매칭이 쥐었던 것으로 본다.
    아니면 B의 단독 제안이거나, 호출이 모두 다른 제안으로 갔거나, 호출을 쥐기 전에 만든 옛 제안이다. 닫거나 알리지 않고 남은 일만 끝낸다.
    """
    offers = locked.offers
    if len(offers) != 2 and not _is_offer_lost(locked):
        return False
    is_known = _was_held(locked.proposal.route_plan) or locked.is_old_hold
    return any(o.is_owned for o in offers) or is_known and all(o.is_canceled for o in offers)


async def _complete(conn: AsyncConnection, handoffs: list[Any]) -> None:
    for handoff in handoffs:
        await repository.complete_handoff(conn, handoff.dispatch_event_id)


async def _end(conn: AsyncConnection, locked: Locked, reason: str, close_reason: str, canceled: "Canceled | None" = None) -> None:
    """제안을 끝내고 칸과 호출을 푼다. 짝 제외는 닫은 이유로 정해지므로 셋이 한 트랜잭션에 남는다. reason은 상세 사유다.

    B는 확보 근거가 없으면 풀지 않고 그냥 돌아온다. 그대로 닫으면 칸과 회원이 묶인 채 끝난 것으로 보이므로, 남은 것이 있으면 모두 되돌려 다음에 다시 한다.
    점유는 B의 것이라 매칭이 대신 풀지 않는다.
    전원이 동의한 제안의 기사 찾기는 B가 푼 뒤에 잠가 함께 끝낸다. 지금 version의 것을 잠그지 못했거나 그사이 사라졌으면 _HandoffBusy로
    모두 되돌리므로, 부른 쪽은 트랜잭션 밖에서 이 예외를 받는다.
    canceled는 받았을 때만 B에 그대로 넘긴다.
    """
    proposal = locked.proposal
    await repository.set_status(conn, proposal.proposal_id, "CLOSED", close_reason=close_reason)
    await _port().release(conn, proposal.proposal_id, reason, **({} if canceled is None else {"canceled": canceled}))
    if await repository.has_leftover(conn, proposal.proposal_id):
        raise repository.dispatch_unavailable()
    if proposal.status == "DRIVER_PENDING":
        handoffs = await repository.lock_handoffs(conn, proposal.proposal_id) if locked.handoffs is None else locked.handoffs
        if all(h.version != proposal.version for h in handoffs):
            raise _HandoffBusy(proposal.proposal_id)
        await _complete(conn, handoffs)
    await repository.record(conn, proposal.proposal_id, min(o.call_id for o in locked.offers), repository.HOLD_RELEASE, "SYSTEM", proposal.version,
                            reason, is_done=True)
    # 풀린 직후의 세대는 이 트랜잭션에서만 알 수 있다. 거절·무응답·신청 취소가 아니면 B가 남기지 않는다
    await reregistration.record_release(conn, proposal.proposal_id, [o.call_id for o in locked.offers if o.is_owned])


async def _close(conn: AsyncConnection, locked: Locked, reason: str, canceled: "Canceled | None" = None) -> None:
    """매칭이 닫고 proposal.updated를 보낸다. 이미 다른 제안으로 간 호출에는 알리지 않는다."""
    proposal, ids = locked.proposal, [o.call_id for o in locked.offers if o.is_owned or o.is_canceled]
    close_reason = reason if reason in (REP_REJECTED, REP_TIMEOUT, CALL_CANCELED, NO_DRIVER) else RECHECK_FAILED
    await _end(conn, locked, reason, close_reason, canceled)
    await _announce(conn, "proposal.updated", proposal.proposal_id, "CLOSED", proposal.expires_at, ids, close_reason)


async def _close_failed(conn: AsyncConnection, locked: Locked, reason: str) -> None:
    """B가 기사를 더 찾을 수 없다고 한 제안을 닫는다. reason은 B가 준 상세 사유다. 대기 한도가 지난 호출의 call.unmatched는 release가 따로 알린다."""
    if reason == NO_DRIVER:
        await _close(conn, locked, reason)
        return
    proposal = locked.proposal
    await _end(conn, locked, reason, RECHECK_FAILED)
    for call in await repository.read_owners(conn, [o.call_id for o in locked.offers]):  # 풀려난 뒤의 상태를 알린다
        state_version = await repository.bump_state(conn, call.call_id)
        await add_event(conn, "dispatch.failed", "CALL", call.call_id,
                        {"proposal_id": proposal.proposal_id, "close_reason": RECHECK_FAILED, "call_status": call.status,
                         "wait_limit_at": call.wait_limit_at and utc_z(call.wait_limit_at)}, state_version,
                        f"dispatch.failed:{proposal.proposal_id}:{proposal.version}:CALL:{call.call_id}")


async def _lock_if_free(conn: AsyncConnection, proposal_id: str, is_allowed: Check | None = None) -> Locked | None:
    """_lock과 같되 매칭과 B의 어느 잠금도 기다리지 않는다. 남이 쥐고 있으면 여기서 쓴 것과 잠근 것을 모두 되돌리고 None이다.

    구역, 정책, 칸, 예약은 B가 잠그므로 잠금을 기다릴 시간을 줄여 부른다. 잠금이 아닌 오류는 그대로 낸다.
    """
    try:
        async with conn.transaction():
            before = await repository.set_lock_timeout(conn, "1ms")
            locked = await _lock(conn, proposal_id, skip_locked=True, is_allowed=is_allowed)
            # 건너뛴 줄은 오류가 아니므로 직접 되돌린다. 그냥 나가면 먼저 얻은 잠금이 부른 쪽의 트랜잭션에 남는다.
            # 전원이 동의했는데 할 일이 비었으면 남이 쥔 것이다. 대표 응답을 기다리는 제안은 할 일이 없는 것이 정상이다
            if locked is None or locked.is_agreed and locked.handoffs == []:
                raise Rollback
            await repository.set_lock_timeout(conn, before)  # 잃은 것이 드러났으면 닫는 일은 전처럼 기다린다
            return locked
    except LockNotAvailable:
        pass
    return None


async def _close_ended(conn: AsyncConnection, proposal_id: str, is_allowed: Check | None = None, is_shortening_kept: bool = True,
                       skip_locked: bool = False) -> bool:
    """더 진행할 수 없는 제안을 닫는다. is_shortening_kept가 False면 멀쩡한 제안에서 앞당긴 마감은 남기지 않고 되돌린다.

    할 일을 남이 쥐고 있으면 B가 푼 것까지 되돌리고 False다. 다음에 다시 닫는다.
    skip_locked면 확인할 잠금을 남이 쥐고 있을 때 기다리지 않고 False다. 확인한 뒤에 닫는 일은 기다린다.
    """
    try:
        async with conn.transaction():
            locked = await (_lock_if_free(conn, proposal_id, is_allowed) if skip_locked else _lock(conn, proposal_id, is_allowed=is_allowed))
            if not locked or locked.proposal.status not in ("REP_PENDING", "DRIVER_PENDING"):
                return False
            proposal = locked.proposal
            # 잠금을 기다리는 사이 consume_next가 넘겼거나 남이 할 일을 쥐고 있다. 넘긴 뒤의 마감과 취소는 B가 처리한다
            if proposal.status == "DRIVER_PENDING" and (not locked.is_agreed or locked.handoffs == []):
                return False
            if not _is_ours(locked):  # B가 풀 것이 없으므로 남은 일만 잠가 끝낸다
                if locked.is_agreed:
                    await _complete(conn, [h for h in await repository.lock_handoffs(conn, proposal_id) if h.version == proposal.version])
                return False
            if reason := _end_reason(locked, await repository.db_now(conn)):
                await _close(conn, locked, reason)
                return True
            if is_shortening_kept:  # 멀쩡한 제안의 할 일은 consume_next가 넘기도록 남긴다
                return False
            raise Rollback  # B가 줄인 예약과 제안의 마감이 함께 되돌아가고 아래로 이어진다
    except _HandoffBusy:  # 트랜잭션을 빠져나오며 모두 되돌아갔다
        pass
    return False


async def _is_repair_needed(conn: AsyncConnection, proposal_id: str) -> bool:
    """B에 묻지 않고 DB만 읽어도 닫거나 마감을 옮겨야 하는 제안인지. 아무것도 잠그지 않는다."""
    async with conn.transaction():
        return bool(await repository.ended_proposals(conn, proposal_id, None, 1))


async def close_expired(conn: AsyncConnection, proposal_id: str | None = None, call_id: str | None = None, limit: int = 100,
                        is_allowed: ProposalCheck | None = None, is_view: bool = False) -> int:
    """대표 응답을 기다리거나 B에 넘기기 전인 제안 가운데 더 진행할 수 없는 것을 닫고, 앞당겨진 마감은 제안에 옮긴다. 닫은 수를 준다.

    바로 커밋되도록 다른 SQL을 쓰기 전의 연결을 준다. 승객의 요청이면 권한을 확인한 다음에 is_allowed와 함께 부른다.
    제안이나 호출을 지정하면 멀쩡해 보이는 제안도 B에 점유를 물어, 잃었으면 닫는다. B가 아직 없으면 묻지 않고 그대로 둔다.
    지정하지 않은 정리는 멀쩡한 제안을 잠그지 않는다.
    조회(is_view)면 멀쩡해 보이는 제안의 확인은 남이 잠금을 쥐고 있을 때 거른다. 이미 정리해야 하는 제안은 조회여도 기다려 정리한다.
    한 건이 오류로 되돌아가도 나머지를 마저 정리한 뒤 처음 오류를 낸다. 풀 수 없는 제안 하나가 뒤의 제안을 계속 막지 않게 한다.
    """
    is_single = proposal_id is not None or call_id is not None
    async with conn.transaction():
        found = await repository.ended_proposals(conn, proposal_id, call_id, limit, is_single and _dispatch is not None)
    closed, failed = 0, None
    for ended in found:
        check = is_allowed and partial(is_allowed, ended)
        try:
            if check is None or await check():  # 권한이 없으면 잠그지도 않는다. 잠근 뒤에 한 번 더 본다
                # 앞의 제안을 기다린 사이 마감이 지났을 수 있으므로 건마다 잠그기 직전에 가린다
                closed += await _close_ended(conn, ended, check, skip_locked=is_view and not await _is_repair_needed(conn, ended))
        except Exception as e:
            failed = failed or e
    if failed:
        raise failed
    return closed


async def cancel_pending(conn: AsyncConnection, proposal_id: str, canceled: "Canceled") -> bool:
    """취소하는 호출을 쥔 제안을 B에 넘기기 전이면 닫고 True를 준다. 제안, 점유, 할 일, 알림이 함께 저장되거나 함께 되돌아간다.

    B가 권한을 확인하고 배차 공통 잠금을 얻은 트랜잭션 안에서, 호출을 아직 이 제안이 쥐고 있을 때 부른다. 호출을 취소로 바꾸는 것은
    release에서 B가 한다. 이미 끝낼 제안이므로 점유가 살아 있는지 묻지 않는다.
    이미 B에 넘겼거나 끝났거나 매칭의 것이 아니거나 이 호출을 쥔 제안이 아니면 아무것도 바꾸지 않고 False다.
    할 일을 남이 쥐고 있어도 B가 푼 것까지 되돌리고 False이므로, B는 False를 받으면 호출이 정말 취소됐는지 확인해야 한다.
    """
    try:
        async with conn.transaction():
            locked = await _lock(conn, proposal_id, is_asking=False)
            if not locked or not (locked.proposal.status == "REP_PENDING" or locked.is_agreed) or not _is_ours(locked):
                return False
            if not any(o.call_id == canceled.call_id and o.is_owned for o in locked.offers):
                return False
            await _close(conn, locked, CALL_CANCELED, canceled)
            return True
    except _HandoffBusy:  # 저장점을 빠져나오며 모두 되돌아갔다. 부른 쪽의 트랜잭션은 이어진다
        return False


async def consume_next(conn: AsyncConnection, proposal_id: str | None = None, *, supply: Any = None) -> str | None:
    """전원이 동의한 제안 하나를 B의 request_driver에 넘기고 그 proposal_id를 준다. 넘기지 않았으면 None.

    도중에 죽거나 오류가 나면 기사 요청과 처리 표시가 함께 되돌아가 다음에 다시 넘길 수 있다.
    그 사이 취소되거나 마감이 지난 제안은 넘기지 않고 닫는다. 남이 배차 잠금이나 이 제안의 줄, B가 잠글 줄을 쥐고 있으면 기다리지 않고
    None이며 할 일은 남는다.
    supply는 열어 보지 않고 그대로 넘긴다. 다른 SQL을 쓰기 전의 연결을 준다.

    제안을 지정하면 그 제안만 넘기고 오류를 바로 낸다. 이때 supply를 주지 않으면 supply 없이 부른다.
    지정하지 않으면 오래 기다린 제안부터 같은 supply로 한 번씩 해 보고 처음 넘긴 것을 준다. supply를 주지 않아도 None으로 넘겨 B가 미룰 수 있게 한다.
    남이 쥐고 있거나 B가 미룬 제안은 할 일을 남긴 채 지나간다. 한 건의 오류는 그 건만 되돌리고 기록을 남기며, 하나도 넘기지 못했으면 처음 오류를 낸다.
    뒤의 제안을 넘기면 앞의 오류는 기록으로만 알 수 있다.
    """
    if proposal_id is not None:
        return await _consume(conn, proposal_id, {} if supply is None else {"supply": supply})
    async with conn.transaction():
        waiting = await repository.waiting_handoffs(conn)
    failed = None
    for found in waiting:
        try:
            if await _consume(conn, found, {"supply": supply}):
                return found
        except Exception as e:
            # 오류의 글에는 회원이나 위치 같은 DB 값이 섞일 수 있으므로 종류만 남긴다
            log.error("제안 %s의 기사 찾기를 넘기지 못함: %s", found, type(e).__name__)
            failed = failed or e
    if failed:
        raise failed
    return None


async def _consume(conn: AsyncConnection, proposal_id: str, given: dict[str, Any]) -> str | None:
    """given은 request_driver에 그대로 넘길 키워드다. supply를 넘길지는 consume_next가 정한다."""
    async with conn.transaction():
        if not await repository.has_handoff(conn, proposal_id):
            return None
    try:
        async with conn.transaction():
            # 구역, 정책, 칸, 예약은 B가 잠그므로 매칭이 먼저 확인하지 못한다. 대신 B도 기다리지 않게 한다
            before = await repository.set_lock_timeout(conn, "1ms")
            is_sent = await _hand_over(conn, proposal_id, given)
            await repository.set_lock_timeout(conn, before)  # 부른 쪽의 트랜잭션 안이면 여기서 끝나지 않으므로 직접 돌려놓는다
    except (LockNotAvailable, _HandoffBusy):  # 트랜잭션을 빠져나오며 모두 되돌아갔다
        return None
    return proposal_id if is_sent else None


async def _hand_over(conn: AsyncConnection, proposal_id: str, given: dict[str, Any]) -> bool:
    locked = await _lock(conn, proposal_id, skip_locked=True)
    if not locked:
        return False
    proposal = locked.proposal
    if not locked.is_agreed or not _is_ours(locked):
        # version이 다르거나 이미 다음 단계로 갔거나 호출을 쥐지 않은 제안이면 옛일이다. 제안은 그대로 두고 일만 끝낸다
        await _complete(conn, await repository.lock_handoffs(conn, proposal_id))
        return False
    if locked.handoffs == []:  # 지금 version의 일을 남이 쥐고 있다
        return False
    if reason := _end_reason(locked, await repository.db_now(conn)):
        await _close(conn, locked, reason)
        return False
    if locked.handoffs is None:  # 점유를 묻지 않은 제안은 위에서 닫혔어야 한다. 확인하지 않은 채 넘기지 않는다
        return False
    current = [h for h in locked.handoffs if h.version == proposal.version]
    await _complete(conn, [h for h in locked.handoffs if h not in current])
    try:
        async with conn.transaction():  # B가 예외를 내면 B가 쓴 것만 여기서 되돌아간다
            if await _port().request_driver(conn, proposal_id, proposal.version, **given) is not None:
                raise ValueError("request_driver는 값을 주지 않는다")
    except HandoffDeferred:
        return False
    except HandoffClosed as closed:
        if not isinstance(closed.reason, str) or not closed.reason or closed.reason in NOT_FROM_HANDOFF:
            raise
        await _close_failed(conn, locked, closed.reason)
        return False
    await _complete(conn, current)
    return True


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
    """일행이면 읽고, 하나뿐인 대표면 조건을 바꿀 수 있다. 쓰임은 _can_use_proposal과 같다."""
    async with conn.transaction():
        call = await repository.read_call(conn, call_id, member_id)
    return call is not None and (call.is_sole_representative if is_writing else call.is_representative is not None)


async def _can_close_for_call(conn: AsyncConnection, member_id: str, call_id: str, is_writing: bool, proposal_id: str) -> bool:
    """호출을 보거나 조건을 바꾸기 전에 이 제안을 정리해도 되는지. 확보한 뒤 자리에 들어온 회원은 제안을 볼 수 없으므로 조회로 정리하지도 못한다."""
    if not await _can_use_call(conn, member_id, call_id, is_writing):
        return False
    if is_writing:
        return True
    async with conn.transaction():
        offers = await repository.read_offers(conn, proposal_id, member_id)
    return any(o.call_id == call_id and o.is_member for o in offers)


async def _close_for_call(conn: AsyncConnection, member_id: str, call_id: str, is_writing: bool = False) -> None:
    if await _can_use_call(conn, member_id, call_id, is_writing):
        await close_expired(conn, call_id=call_id, is_allowed=partial(_can_close_for_call, conn, member_id, call_id, is_writing), is_view=not is_writing)


async def respond(member_id: str, proposal_id: str, decision: str, version: int, key: UUID, request_hash: str) -> dict:
    async with db.connection() as conn:
        if await pickup_change.is_change(conn, proposal_id):
            return await pickup_change.respond_as_representative(conn, member_id, proposal_id, decision, version, key, request_hash)
        is_allowed = partial(_can_use_proposal, conn, member_id, proposal_id, is_writing=True)
        if await is_allowed():
            # 닫은 일은 남아야 하므로, 오류가 나면 되돌아가는 아래 트랜잭션과 나눈다.
            # 거절은 곧 닫는 일이라 앞당긴 마감을 먼저 남기지 않는다. 아래에서 단축, 거절, 해제를 함께 저장하거나 함께 되돌린다
            await _close_ended(conn, proposal_id, is_allowed, is_shortening_kept=decision != "DECLINED")
        return await once(conn, member_id, key, request_hash, lambda: _respond(conn, member_id, proposal_id, decision, version))


async def _respond(conn: AsyncConnection, member_id: str, proposal_id: str, decision: str, version: int) -> dict:
    is_allowed = partial(_can_use_proposal, conn, member_id, proposal_id, is_writing=True)
    locked = await _lock(conn, proposal_id, member_id, is_allowed=is_allowed) if await is_allowed() else None
    mine = locked and _own_offer(locked.offers, is_writing=True)
    if not mine:
        # 확보한 뒤 자리가 바뀐 회원도 지금 일행이면 대표가 아니라고 답한다. 제안의 내용은 알려 주지 않는다
        offers = await repository.read_offers(conn, proposal_id, member_id)
        if _own_offer(offers, is_writing=True):  # 대표는 맞는데 잠그는 사이 제안의 일행이 바뀌었다
            raise _version_conflict()
        raise _not_representative() if any(o.is_in_party for o in offers) else _proposal_not_found()
    proposal = locked.proposal
    if mine.decision and proposal.version == version:
        if mine.decision != decision:
            raise ApiError(409, "PROPOSAL_ALREADY_RESPONDED", "이미 다르게 응답한 제안입니다.")
        # 이 대표가 이 version에 답한 기록이 온전하지 않거나 반대 결정의 이력이 함께 있으면 성공으로 답하지 않는다
        if not repository.is_consent_right(proposal_id, version, mine):
            raise ApiError(409, "PROPOSAL_ALREADY_RESPONDED", "이미 응답한 제안입니다.")
        return await _response(conn, member_id, proposal_id, mine.offer_party_id)  # 처음 결과가 아니라 지금 상태다. 처음 결과는 같은 키에만 준다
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
    now = await repository.db_now(conn)  # 잠근 뒤에 마감이나 출발할 시각이 지났으면 위에서 저장한 응답도 되돌린다
    if _is_walk_late(proposal, now):
        raise _closed()
    if proposal.expires_at <= now:
        raise _expired()
    ids = [o.call_id for o in locked.offers]
    if decision == "DECLINED":
        await _close(conn, locked, REP_REJECTED)
    elif _is_all_accepted(proposal, offers, mine.offer_party_id):
        # 제안을 잠근 채 상태를 바꾸므로 이 줄은 제안의 version마다 한 번만 지난다. 기사 요청은 여기서 하지 않고 할 일만 남긴다
        expires_at = proposal.expires_at
        if total := _plan(proposal).get("total_expires_at"):
            expires_at = min(datetime.fromisoformat(total), proposal.held_until)
        if expires_at <= now:  # 이미 끝난 전체 마감으로 기사를 찾지 않는다
            raise _expired()
        await repository.set_status(conn, proposal_id, "DRIVER_PENDING", expires_at)
        await repository.record(conn, proposal_id, min(ids), "ALL_ACCEPTED", "SYSTEM", proposal.version)
        await repository.record(conn, proposal_id, min(ids), repository.DRIVER_SEARCH, "SYSTEM", proposal.version)
        await _announce(conn, "proposal.updated", proposal_id, "DRIVER_PENDING", expires_at, ids)
    else:
        await _announce(conn, "proposal.updated", proposal_id, "REP_PENDING", proposal.expires_at, ids)
    result = await _response(conn, member_id, proposal_id, mine.offer_party_id, is_first=True)
    await repository.save_receipt(conn, mine.offer_party_id,
                                  {"version": proposal.version, "rep_id": mine.rep_id, "decision": decision, "response": result})
    return result


async def _response(conn: AsyncConnection, member_id: str, proposal_id: str, offer_party_id: str, is_first: bool = False) -> dict:
    """offer_party_id는 응답을 저장한 줄이다. 다시 고르지 않고 그 줄을 돌려준다. is_first면 그 줄의 영수증을 아직 저장하지 않았다.

    상대의 기록이 온전하지 않으면 내 응답은 그대로 주되 전원이 수락했다고 하지 않는다.
    """
    proposal = await repository.read_proposal(conn, proposal_id)
    offers = await repository.read_offers(conn, proposal_id, member_id)
    mine = next(o for o in offers if o.offer_party_id == offer_party_id)
    return {"proposal_id": proposal_id, "call_id": mine.call_id, "version": proposal.version, "decision": mine.decision,
            "replied_at": utc_z(mine.replied_at), "status": proposal.status,
            "is_all_accepted": _is_all_accepted(proposal, offers, offer_party_id if is_first else None),
            "expires_at": utc_z(proposal.expires_at), "close_reason": proposal.close_reason}


@asynccontextmanager
async def _snapshot(conn: AsyncConnection) -> AsyncIterator[None]:
    """여러 번 나눠 읽어도 한 시점의 내용만 보이게 한다. 트랜잭션을 시작하지 않은 연결을 준다."""
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        yield


async def read_proposal(member_id: str, proposal_id: str) -> dict:
    async with db.connection() as conn:
        is_allowed = partial(_can_use_proposal, conn, member_id)
        if await is_allowed(proposal_id):
            await close_expired(conn, proposal_id=proposal_id, is_allowed=is_allowed, is_view=True)
        async with _snapshot(conn):
            proposal = await repository.read_proposal(conn, proposal_id)
            offers = await repository.read_offers(conn, proposal_id, member_id)
    mine = _own_offer(offers)
    if not proposal or not mine:
        raise _proposal_not_found()
    plan, is_count = _plan(proposal), repository.is_count
    # 근거를 읽을 수 없어 닫은 제안도 조회는 된다. 읽을 수 없는 항목만 뺀다
    stops = [s for s in _dicts(plan.get("stops")) if is_count(s.get("sequence")) and is_count(s.get("arrival_seconds")) and isinstance(s.get("call_ids"), list)]
    duration = plan.get("duration_seconds")
    # 상대 일행의 하차 위치와 요금은 보내지 않는다
    return {"proposal_id": proposal_id, "call_id": mine.call_id, "version": proposal.version, "status": proposal.status,
            "expires_at": utc_z(proposal.expires_at), "pickup_at": utc_z(proposal.pickup_at), "entrance": proposal.entrance,
            "is_representative": mine.is_representative,
            "is_response_required": (_own_offer(offers, is_writing=True) is not None and proposal.status == "REP_PENDING"
                                     and mine.decision is None and not proposal.is_expired and proposal.is_hold_live and not proposal.is_walk_late
                                     and _is_pair(offers) and all(o.is_owned for o in offers)),
            # 응답 시각이 사라졌거나 처음 응답과 다르면 지금 시각이나 틀린 시각 대신 비워 둔다
            "decision": mine.decision, "replied_at": utc_z(mine.replied_at) if mine.decision and repository.is_reply_time_right(mine) else None,
            "companion_count": sum(p["headcount"] for p in _dicts(plan.get("parties")) if is_count(p.get("headcount")) and p.get("call_id") != mine.call_id),
            "solo_fare_est": mine.solo_est, "pooled_fare_est": mine.pooled_est, "fare_cap": mine.cap,
            # wait_seconds는 접수부터 승차까지다
            "detour_seconds": mine.detour, "wait_seconds": mine.wait, "duration_seconds": duration if is_count(duration) else None,
            "stops": [{"sequence": s["sequence"], "arrival_seconds": s["arrival_seconds"], "is_mine": mine.call_id in s["call_ids"]} for s in stops],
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
    """확보한 뒤 자리에 들어온 회원에게는 제안이 없는 것처럼 보인다."""
    if proposal is None or not proposal.is_visible:
        return None
    return {"proposal_id": proposal.proposal_id, "status": proposal.status, "expires_at": utc_z(proposal.expires_at),
            "decision": proposal.decision, "close_reason": proposal.close_reason}


def _is_wait_over(call: Any) -> bool:
    """대기 한도가 지나 상대를 더 찾지 않는 동승 호출. 제안이 쥔 호출(PROVISIONAL)은 그 상태를 먼저 알린다."""
    return (call.mode == "EXTERNAL_POOL" and call.status == "REQUESTED"
            and call.wait_limit_at is not None and call.wait_limit_at <= call.now)


async def read_matching(member_id: str, call_id: str) -> dict:
    async with db.connection() as conn:
        await _close_for_call(conn, member_id, call_id)
        async with _snapshot(conn):
            call = await _own_call(conn, call_id, member_id)
            proposal = await repository.latest_proposal(conn, call_id, member_id)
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
        await _close_for_call(conn, member_id, call_id, is_writing=True)
        return await once(conn, member_id, key, request_hash, lambda: _edit_preferences(conn, member_id, call_id, version, changes))


async def _represented_call(conn: AsyncConnection, call_id: str, member_id: str) -> Any:
    """조건을 바꿀 수 있는 사람의 호출. 대표가 둘 이상이면 누구의 뜻이 일행의 것인지 알 수 없으므로 모두 거절한다."""
    call = await _own_call(conn, call_id, member_id)
    if not call.is_sole_representative:
        raise _not_representative()
    return call


async def _edit_preferences(conn: AsyncConnection, member_id: str, call_id: str, version: int, changes: dict) -> dict:
    await _represented_call(conn, call_id, member_id)  # 바꿀 수 없는 사람은 배차나 동료의 잠금을 기다리지 않고 바로 거절한다
    await lock_dispatch(conn)
    asked = await repository.read_peers(conn, call_id)  # 함께 풀 동료도 ID 순으로 한 번에 잠근다. 나중에 따로 잠그면 순서가 어긋난다
    if not await repository.lock_calls(conn, [call_id, *asked], is_editing=True):  # 잠그는 사이 줄이 빠졌다. 바꾸지 않고 다시 요청하게 한다
        raise _version_conflict()
    call = await _represented_call(conn, call_id, member_id)  # 기다리는 사이 대표가 바뀌거나 늘었을 수 있다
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

    is_changed = wait_limit_at != call.wait_limit_at or any(value != getattr(call, column) for column, value in chosen.items())
    state_version = call.state_version
    if is_changed:
        peers = await repository.read_peers(conn, call_id)  # 잠그는 사이 빠진 동료는 건드리지 않는다
        if not set(peers) <= set(asked):  # 잠그지 않은 동료가 끼어들었다. 바꾸지 않고 다시 요청하게 한다
            raise _version_conflict()
        await repository.release_peers(conn, peers)  # save_preferences가 작업에서 빼면 동료를 찾을 수 없으므로 먼저 한다
        state_version = await repository.save_preferences(conn, call, chosen, wait_limit_at)
    result = {"call_id": call_id, "requested_at": utc_z(call.requested_at), "wait_limit_at": wait_limit_at and utc_z(wait_limit_at),
              "preferences": {"taxi_type": call.taxi_type, "gender_rule": chosen["gender_rule"], "max_size": chosen["max_size"],
                              **{name: chosen[column] for column, name in MINUTES.items()}}}
    if is_changed:  # 그대로면 진행 중인 매칭 작업도 번호도 그대로 두고 알리지 않는다
        await add_event(conn, "matching.updated", "CALL", call_id, result, state_version)
    return {**result, "state_version": state_version}


async def read_dispatch(member_id: str, call_id: str) -> dict:
    async with db.connection() as conn:
        await _close_for_call(conn, member_id, call_id)
        async with _snapshot(conn):
            call = await _own_call(conn, call_id, member_id)
            proposal = await repository.latest_proposal(conn, call_id, member_id)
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
