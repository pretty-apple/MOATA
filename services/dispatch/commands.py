from uuid import UUID

from psycopg import AsyncConnection

from dispatch import repository as repo

DECISIONS = {"ACCEPTED": "ACCEPTED", "DECLINED": "REJECTED"}
NO_SUPPLY = {"route_cost_version": None, "etas": {}}
TRIES = 3


async def respond(conn: AsyncConnection, driver_id: str, proposal_id: str, body: dict, key: UUID, request_hash: str, *, reply_driver,
                  collect_supply, stale: type[Exception], started: float) -> dict:
    """request_hash는 변환 전 공개 원문의 지문이다. 중복 처리와 상태 전이는 reply_driver(#91)가 한다.

    reply_driver·collect_supply(proposal_id, driver_id)·stale(EvidenceStale)은 주입한다.
    """
    if body.get("decision") not in DECISIONS:
        raise ValueError("INVALID_DECISION")
    inner = {**body, "decision": DECISIONS[body["decision"]], "decline_reason": body.get("decline_reason")}
    for attempt in range(1, TRIES + 1):
        needs_eta = inner["decision"] == "ACCEPTED" and await _is_new(conn, driver_id, proposal_id, body["attempt_no"], key)
        supply = await collect_supply(proposal_id, driver_id) if needs_eta else NO_SUPPLY
        try:
            return await reply_driver(conn, driver_id, proposal_id, inner, key, request_hash, supply, started)
        except stale:
            if attempt == TRIES:
                raise


async def _is_new(conn: AsyncConnection, driver_id: str, proposal_id: str, attempt_no: int, key: UUID) -> bool:
    async with conn.transaction():
        return bool(await repo.row(
            conn, "select 1 from driver_requests where proposal_id = %s and attempt_no = %s and driver_id = %s and decision is null"
            " and closed_at is null and not exists (select 1 from idempotency_keys where user_id = %s and key = %s)",
            proposal_id, attempt_no, driver_id, driver_id, key))
