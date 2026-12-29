"""동의한 호출 방식 전환을 원호출 종료와 후속 접수에 연결한다 (#302). 공개 API와 결제·혜택은 A의 몫이다.

switch는 A가 연 트랜잭션 안에서 부른다. 배차 잠금은 그 트랜잭션이 끝날 때까지 잡힌다. 주입받는 것:
recheck(conn) -> #301 recheck의 결과(reason, data{target_mode, valid_until, basis, …})
end_original(conn, data, now)  # 원호출을 MODE_CHANGED로 끝낸다. 점유한 혜택 해제도 여기다
open_successor(conn, data, now) -> 새 call_id  # 최초 마감을 물려받는다
거절하거나 실패하면 원호출과 그 작업은 그대로다. 커밋한 뒤 prepare_after_commit으로 후속 배차를 연다.
"""
import logging
from collections.abc import Awaitable, Callable
from typing import NamedTuple

from psycopg import AsyncConnection
from psycopg.pq import TransactionStatus

from dispatch import repository as repo

log = logging.getLogger("uvicorn.error")
SAME = ("status", "version", "state_version", "route_version", "dispatch_generation", "rep_id", "wait_limit_at")


class Switched(NamedTuple):
    reason: str | None  # recheck의 사유, ALREADY_SWITCHED, BASIS_CHANGED, QUOTE_EXPIRED, SWITCH_FAILED
    call_id: str
    follow_up: dict | None = None  # {"call_id", "mode", "dispatch_generation"}


class _Incomplete(Exception):
    """주입한 단계가 약속한 상태를 남기지 않았다."""


async def switch(conn: AsyncConnection, call_id: str, *, recheck: Callable[..., Awaitable],
                 end_original: Callable[..., Awaitable], open_successor: Callable[..., Awaitable]) -> Switched:
    if conn.info.transaction_status == TransactionStatus.IDLE:
        raise RuntimeError("switch는 호출자의 트랜잭션 안에서 부른다")
    await repo.lock(conn)
    if follow_up := await _follow_up(conn, call_id):
        return Switched("ALREADY_SWITCHED", call_id, follow_up)
    found = await recheck(conn)
    if found.reason:
        return Switched(found.reason, call_id)
    data, basis = found.data, found.data["basis"]
    call = (await repo.load_calls(conn, [call_id])).get(call_id)
    now = await repo.clock(conn)
    if not call or basis["call_id"] != call_id or call["status"] != "REQUESTED" or call["active_proposal_id"] or any(call[name] != basis[name] for name in SAME):
        return Switched("BASIS_CHANGED", call_id)
    if now >= min(data["valid_until"], call["wait_limit_at"]):
        return Switched("QUOTE_EXPIRED", call_id)
    try:
        async with conn.transaction():  # 저장점. 실패하면 여기부터만 되돌린다
            # 같은 작업에서 답을 기다리던 상대도 풀어 다시 찾게 한다
            if released := {*await repo.find_job_calls(conn, call_id), *([call_id] if call["dispatch_job_id"] else [])}:
                await repo.load_calls(conn, sorted(released))
                await repo.leave_job(conn, sorted(released))
            await end_original(conn, data, now)
            opened = await open_successor(conn, data, now)
            follow_up = await _follow_up(conn, call_id)
            if not follow_up or follow_up["call_id"] != opened or not await _is_complete(conn, call, follow_up, data):
                raise _Incomplete(call_id)
    except Exception:
        log.exception("호출 방식 전환 실패 %s", call_id)
        return Switched("SWITCH_FAILED", call_id)
    return Switched(None, call_id, follow_up)


async def prepare_after_commit(conn: AsyncConnection, done: Switched, dispatch: Callable[..., Awaitable]) -> bool:
    """커밋한 후속 호출이 그 세대 그대로 기다리는 동안만 배차 준비를 부른다. 중복 등록은 dispatch가 막는다."""
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("prepare_after_commit은 커밋한 뒤 트랜잭션 밖에서 부른다")
    if done.reason or not done.follow_up:
        return False
    async with conn.transaction():
        current = await _follow_up(conn, done.call_id)
        status = current and await repo.row(conn, "select status, dispatch_job_id from calls where call_id = %s", current["call_id"])
    if current != done.follow_up or status["status"] != "REQUESTED" or status["dispatch_job_id"]:
        return False
    await dispatch(conn, current)
    return True


async def _follow_up(conn: AsyncConnection, call_id: str) -> dict | None:
    """전환으로 끝난 호출의 직전 후속. 종료 사건과 접수 시각까지 #300의 최초 마감 추적과 맞아야 한다."""
    return await repo.row(
        conn, "select n.call_id, n.mode, n.dispatch_generation from calls n join calls c on c.call_id = n.parent_call_id"
        " where c.call_id = %s and c.status = 'CANCELED' and exists (select 1 from call_events v"
        " where v.call_id = c.call_id and v.reason = 'MODE_CHANGED' and v.before_status = 'REQUESTED' and v.after_status = 'CANCELED'"
        " and v.occurred_at = n.requested_at)", call_id)


async def _is_complete(conn: AsyncConnection, original: dict, follow_up: dict, data: dict) -> bool:
    new = await repo.row(conn, "select status, mode, wait_limit_at from calls where call_id = %s", follow_up["call_id"])
    return (new["status"], new["mode"], new["wait_limit_at"]) == ("REQUESTED", data["target_mode"], original["wait_limit_at"])
