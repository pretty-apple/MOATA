"""다른 승차장 비교(P9). 읽기만 한다. 배정의 원 작업에 저장된 후보와 견적이 모두 유효할 때만 보여 주고, 만들거나 바꾸지 않는다."""
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import bay_change, rules
from dispatch import repository as repo


async def other_zones(conn: AsyncConnection, proposal_id: str, call_id: str, cap_krw: int | None, now: datetime,
                      cost_version: str | None) -> dict:
    """원 호출의 도보 시간, 후보의 승차 시각, 저장된 견적의 본인 일행 금액으로 현재안과 비교한다."""
    job = await repo.row(
        conn, "select j.request_body, j.result_body, coalesce(p.route_plan -> 'change' ->> 'candidate_id', x.candidate_id) as candidate_id,"
        " case when p.kind = 'CHANGE' then p.pickup_at end as changed_at"
        " from dispatch_context x join dispatch_jobs j using (job_id) join proposals p using (proposal_id) where x.proposal_id = %s", proposal_id)
    if not job or not job["result_body"]:
        return _none("NO_EVIDENCE")
    if not cost_version or job["request_body"]["route_cost_version"] != cost_version:
        return _none("ROUTE_COST_OUTDATED")
    candidates = {c["candidate_id"]: c for c in job["result_body"]["candidates"]}
    current = candidates.get(job["candidate_id"])
    asked = next((c for c in job["request_body"]["calls"] if c["call_id"] == call_id), None)
    if not current or not asked or not await _same_parties(conn, job["request_body"], current):
        return _none("NO_EVIDENCE")
    walks = {p["pickup_point_id"]: p["walk_seconds"] for p in asked["pickup_candidates"]}
    base = await _compared(conn, proposal_id, call_id, current, walks, now, job["changed_at"])
    here = await zone_of(conn, current["pickup_point_id"])
    if not base or not here:
        return _none("NO_EVIDENCE")
    found = []
    for candidate in candidates.values():
        zone = await zone_of(conn, candidate["pickup_point_id"])
        if not zone or zone["zone_id"] == here["zone_id"] or _calls(candidate) != _calls(current):
            continue
        shown = await _compared(conn, proposal_id, call_id, candidate, walks, now)
        if not shown or cap_krw is not None and shown["estimate_krw"] > cap_krw:
            continue
        if not await free_bays(conn, zone, datetime.fromisoformat(shown["pickup_at"]), now):
            continue
        found.append({"pickup_zone_id": zone["zone_id"], "name": zone["name"], **shown, "cap_krw": cap_krw,
                      "walk_change_seconds": shown["walk_seconds"] - base["walk_seconds"],
                      "estimate_change_krw": shown["estimate_krw"] - base["estimate_krw"], "needs_consent": True})
    return {"current_offer": {**base, "cap_krw": cap_krw}, "other_zones": sorted(found, key=lambda z: z["pickup_zone_id"]),
            "other_zones_reason": None if found else "NO_VALID_ALTERNATIVE"}


def _none(reason: str) -> dict:
    return {"current_offer": None, "other_zones": [], "other_zones_reason": reason}


def _calls(candidate: dict) -> set[tuple[str, int]]:
    return {(c["call_id"], c["party_route_version"]) for c in candidate["calls"]}


async def _same_parties(conn: AsyncConnection, request: dict, candidate: dict) -> bool:
    for call_id, version in _calls(candidate):
        row = await repo.row(conn, "select p.route_version from calls c join parties p using (party_id) where c.call_id = %s", call_id)
        if not row or row["route_version"] != version:
            return False
    return True


async def _compared(conn: AsyncConnection, proposal_id: str, call_id: str, candidate: dict, walks: dict, now: datetime,
                    changed_at: datetime | None = None) -> dict | None:
    walk = walks.get(candidate["pickup_point_id"])
    pickup_at = changed_at or datetime.fromisoformat(candidate["route_plan"]["pickup_at"])
    if walk is None or pickup_at <= now:
        return None
    quotes = await repo.rows(
        conn, "select q.basis, q.quote_body from dispatch_quotes q join dispatch_context x using (job_id)"
        " where x.proposal_id = %s and q.candidate_id = %s and q.quote_body is not null"
        " order by q.quote_id = x.quote_id desc, q.received_at desc",  # 현재안은 확정할 때 쓴 견적을 먼저 본다
        proposal_id, candidate["candidate_id"])
    for q in quotes:
        if not rules.check_quote(q["basis"]["candidate"], q["basis"]["parties"], q["quote_body"], now):
            mine = next((f for f in q["quote_body"]["parties"] if f["call_id"] == call_id), None)
            if mine:
                return {"pickup_at": utc_z(pickup_at), "walk_seconds": walk,
                        "estimate_krw": mine["pooled_estimate_krw"]}
    return None


async def zone_of(conn: AsyncConnection, pickup_point_id: str) -> dict | None:
    return await repo.row(conn, "select z.zone_id, z.name, z.status, p.stop_seconds from dispatch_pickup_policy p join zones z using (zone_id)"
                                " where p.pickup_point_id = %s", pickup_point_id)


async def free_bays(conn: AsyncConnection, zone: dict, pickup_at: datetime, now: datetime) -> list[str]:
    blocked = [(x["starts_at"], x["ends_at"]) for x in await repo.rows(
        conn, "select starts_at, ends_at from zone_controls where zone_id = %s and status <> all(%s) and (ends_at is null or ends_at > %s)",
        zone["zone_id"], list(repo.CONTROL_ENDED), now)]
    bays = await repo.rows(conn, "select bay_id, zone_id, status from bays where zone_id = %s", zone["zone_id"])
    taken = await repo.rows(conn, "select r.bay_id, r.status, r.start_at, r.end_at, r.expires_at from reservations r join bays b using (bay_id)"
                                  " where b.zone_id = %s and r.status <> 'RELEASED'", zone["zone_id"])
    place = {"zone_id": zone["zone_id"], "status": zone["status"], "blocked": blocked}
    return bay_change.replacement_bays("", place, [{**b, "blocked": []} for b in bays], taken, start_at=pickup_at,
                                       end_at=pickup_at + timedelta(seconds=zone["stop_seconds"]), now=now)
