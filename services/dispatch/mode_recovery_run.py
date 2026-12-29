"""중단된 방식 전환(#303)을 저장된 사실로 확인하고 배차를 이어 간다. 판정은 mode_recovery.decide, 재개는 mode_switch.prepare_after_commit이 맡는다.

전환은 한 트랜잭션에 남으므로 고칠 저장은 없다. 되돌려 주지 못한 앞 호출의 혜택만 푼다. 여러 번 불러도 결과가 같다.
dispatch(conn, follow_up)는 후속 호출을 배차에 등록하는 쪽(#278)이 준다. 운영 공급자가 아직 없어 워커에는 연결하지 않았다.
"""
from collections.abc import Awaitable, Callable

from psycopg import AsyncConnection
from psycopg.pq import TransactionStatus

from dispatch import repository as repo
from dispatch.mode_recovery import NOT_CHECKED, SWITCHED, Call, Decision, decide
from dispatch.mode_switch import Switched, prepare_after_commit
from payments.switched import check_switched_payment

FACTS = """
    select c.call_id, c.call_no, c.status, c.mode, c.wait_limit_at, c.parent_call_id, c.dispatch_job_id, c.dispatch_generation, c.party_id, c.requested_at,
           (select e.reason from call_events e where e.call_id = c.call_id and e.after_status = c.status and e.before_status <> e.after_status
             order by e.occurred_at desc, e.event_no desc limit 1) as end_reason
      from calls c where c.call_id = %s or c.parent_call_id = %s order by c.call_no"""
# core.idempotency.once가 전환과 같은 트랜잭션에 남긴 응답. 응답의 모양은 공개 API(#339)가 정하므로 후속 호출의 ID가 들어 있는지만 본다.
# created_at은 그 트랜잭션이 시작한 때라 후속 접수보다 늦지 않다. 접수한 뒤에 같은 호출을 다룬 다른 요청의 응답은 여기서 빠진다
RECORD = """
    select 1 from idempotency_keys k join party_members m on m.member_id = k.user_id
     where m.party_id = %s and m.role = 'REPRESENTATIVE' and k.created_at <= %s
       and jsonb_path_exists(k.response, '$.** ? (@ == $id)', jsonb_build_object('id', %s::text)) limit 1"""
PENDING = """
    select n.call_no, n.parent_call_id from calls n join calls c on c.call_id = n.parent_call_id
     where n.status = 'REQUESTED' and n.dispatch_job_id is null and n.dispatch_generation = 0 and n.wait_limit_at > clock_timestamp() and n.call_no > %s
       and c.status = 'CANCELED' and exists (select 1 from call_events e where e.call_id = c.call_id and e.after_status = 'CANCELED' and e.reason = %s)
     order by n.call_no limit %s"""


async def recover(conn: AsyncConnection, call_id: str, dispatch: Callable[..., Awaitable],
                  check_payment: Callable[..., Awaitable[str]] = check_switched_payment) -> Decision:
    """call_id는 바꾸기 전 호출이다. RESUME_REGISTRATION이면 후속 호출의 등록을 부른 뒤다. 나머지는 아무것도 시작하지 않았다."""
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("recover는 트랜잭션 밖에서 부른다")
    async with conn.transaction():
        await repo.lock(conn)  # 진행 중인 전환이 끝난 뒤의 사실을 읽는다
        found, _ = await _decide(conn, call_id, None)
        if found.reason != "PAYMENT_UNCLEAR":  # 결제를 볼 것도 없이 정해졌다
            return found
        await repo.return_benefits(conn, (await repo.row(conn, "select party_id from calls where call_id = %s", call_id))["party_id"])
    payment = await check_payment(conn, call_id, found.call_id)
    async with conn.transaction():
        await repo.lock(conn)
        found, follow_up = await _decide(conn, call_id, payment)
    if found.action != "RESUME_REGISTRATION" or await prepare_after_commit(conn, Switched(None, call_id, follow_up), dispatch):
        return found
    async with conn.transaction():  # 그 사이에 다른 쪽이 등록했거나 끝냈다
        await repo.lock(conn)
        now, _ = await _decide(conn, call_id, payment)
    return now if now.action != "RESUME_REGISTRATION" else Decision("HOLD", found.call_id, "NOT_PREPARED")


async def pending(conn: AsyncConnection, after: int = 0, limit: int = 20) -> list[tuple[int, str]]:
    """전환은 저장됐지만 배차에 한 번도 등록되지 않은 (후속 호출의 번호, 앞 호출). 다음에는 마지막 번호를 after로 준다."""
    async with conn.transaction():
        return [(r["call_no"], r["parent_call_id"]) for r in await repo.rows(conn, PENDING, after, SWITCHED, limit)]


async def _decide(conn: AsyncConnection, call_id: str, payment: str | None) -> tuple[Decision, dict | None]:
    found = await repo.rows(conn, FACTS, call_id, call_id)
    old = next((c for c in found if c["call_id"] == call_id), None)
    if not old:
        return Decision("HOLD", call_id, "CALL_NOT_FOUND"), None
    successors = [c for c in found if c["parent_call_id"] == call_id]
    recorded = NOT_CHECKED  # 후속이 없으면 무엇을 찾을지 모른다
    if len(successors) == 1:
        new, = successors
        recorded = (call_id, new["call_id"]) if await repo.row(conn, RECORD, new["party_id"], new["requested_at"], new["call_id"]) else None
    done = decide(_to_call(old), [_to_call(c) for c in successors], recorded=recorded, payment=payment, now=await repo.clock(conn))
    return done, {k: successors[0][k] for k in ("call_id", "mode", "dispatch_generation")} if successors else None


def _to_call(found: dict) -> Call:
    return Call(**{name: found[name] for name in Call.__dataclass_fields__})
