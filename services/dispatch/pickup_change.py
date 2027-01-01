import logging
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from core.http import ApiError, utc_z
from core.idempotency import once
from dispatch import pickup_change_apply, pickup_compare
from dispatch import repository as repo
from dispatch.pickup_reconsent import ON_BOARD, judge
from fares import quotes
from matching.repository import record

log = logging.getLogger("uvicorn.error")

REPLY = timedelta(seconds=45)
MINUTE = timedelta(minutes=1)
CONTROLS = "select control_id, zone_id, starts_at, ends_at, status from zone_controls where status <> all(%s) and (ends_at is null or ends_at > %s)"
DUE = """
    select target_trip_id as trip_id from proposals where kind = 'CHANGE' and status = 'HELD'
    union
    select t.trip_id from trips t join reservations r on r.proposal_id = t.final_proposal_id and r.status in ('RESERVED', 'OCCUPIED')
      join bays b using (bay_id) join zone_controls k on k.zone_id = b.zone_id
     where t.status = 'ASSIGNED' and k.status <> all(%s) and k.starts_at < r.end_at
       and (k.ends_at is null or k.ends_at > greatest(r.start_at, clock_timestamp()))"""
ROOT = """
    with recursive chain as (
      select proposal_id, prior_proposal_id, kind from proposals where proposal_id = %s
      union all
      select p.proposal_id, p.prior_proposal_id, p.kind from chain c join proposals p on p.proposal_id = c.prior_proposal_id where c.kind = 'CHANGE')
    select x.proposal_id, x.job_id, x.candidate_id, x.snapshot, q.basis, j.request_body, j.result_body
      from chain c join dispatch_context x using (proposal_id) join dispatch_quotes q using (quote_id) join dispatch_jobs j on j.job_id = x.job_id
     where c.kind = 'INITIAL'"""
PLACE = """
    select r.bay_id, b.bay_no || '번 칸' as bay_name, z.zone_id as pickup_zone_id, z.name,
           st_y(z.location::geometry) as lat, st_x(z.location::geometry) as lng
      from reservations r join bays b using (bay_id) join zones z using (zone_id) where r.proposal_id = %s"""


async def sweep(connect, cost_version: str | None) -> None:
    async with connect() as conn:
        due = await repo.rows(conn, DUE, list(repo.CONTROL_ENDED))
    for trip in due:
        try:
            async with connect() as conn, conn.transaction():
                await _refresh(conn, trip["trip_id"], cost_version)
        except Exception:
            log.exception("승차장 변경안을 처리하지 못함: %s", trip["trip_id"])


async def _refresh(conn: AsyncConnection, trip_id: str, cost_version: str | None) -> None:
    await repo.lock(conn)
    live = await repo.row(conn, "select proposal_id from proposals where target_trip_id = %s and kind = 'CHANGE' and status = 'HELD'", trip_id)
    if not live:
        return await _create(conn, trip_id, cost_version)
    change = await _load(conn, live["proposal_id"])
    now = await repo.clock(conn)
    if reason := await _end_reason(conn, change, now):
        await _close(conn, change, reason, "SYSTEM", now)


async def _load_trip(conn: AsyncConnection, trip_id: str) -> dict:
    trip = await repo.row(
        conn, "select t.trip_id, t.version, t.status, t.shift_id, t.final_proposal_id, t.boarding_deadline_at, s.driver_id, s.vehicle_id from trips t"
        " join shifts s using (shift_id) where t.trip_id = %s for update of t", trip_id)
    parties = await repo.rows(
        conn, "select y.call_id, y.current_rep_id as rep_id, c.agreed_cap as cap_krw, jsonb_object_agg(x.participant_id, x.status) as riders"
        " from trip_parties y join calls c using (call_id) join trip_passengers x using (trip_party_id)"
        " where y.trip_id = %s and y.left_at is null group by y.trip_party_id, c.call_id order by y.call_id", trip_id)
    return {**trip, "parties": {p["call_id"]: p for p in parties}}


async def _load_controls(conn: AsyncConnection, now: datetime) -> list[dict]:
    found = await repo.rows(conn, CONTROLS, list(repo.CONTROL_ENDED), now)
    return [{**c, "version": 0} for c in found]


def _closed_by(controls: list[dict], held: dict) -> list[str]:
    return sorted(c["control_id"] for c in controls if c["zone_id"] == held["zone_id"] and c["starts_at"] < held["end_at"]
                  and (c["ends_at"] is None or c["ends_at"] > held["start_at"]))


async def _create(conn: AsyncConnection, trip_id: str, cost_version: str | None) -> None:
    trip, now = await _load_trip(conn, trip_id), await repo.clock(conn)
    deadline = trip["boarding_deadline_at"]
    if trip["status"] != "ASSIGNED" or deadline and deadline < now + REPLY or _has_boarded(trip):
        return
    prior = trip["final_proposal_id"]
    held = await repo.row(
        conn, "select r.bay_id, r.start_at, r.end_at, r.seat_count, b.zone_id from reservations r join bays b using (bay_id) where r.proposal_id = %s", prior)
    controls = await _load_controls(conn, now)
    closed_by = _closed_by(controls, held)
    if not closed_by or await repo.row(
            conn, "select 1 from proposals where kind = 'CHANGE' and prior_proposal_id = %s and route_plan->'change'->'closed_by' @> %s",
            prior, Jsonb(closed_by)):
        return
    root = await repo.row(conn, ROOT, prior)
    if not root or not root["result_body"] or not cost_version or root["request_body"]["route_cost_version"] != cost_version:
        return
    first = {o["call_id"]: o["pooled_est"] for o in await repo.rows(
        conn, "select call_id, pooled_est from offer_parties where proposal_id = %s", root["proposal_id"])}
    parties = {i: {**p, "original": {"fare_krw": first[i], "arrival_at": _arrival(root["snapshot"]["route_plan"], p["riders"])}}
               for i, p in trip["parties"].items()}
    places = await _find_places(conn, trip, held, root, now)
    found = judge({**trip, "zone_id": held["zone_id"], "bay_id": held["bay_id"], "pickup_at": held["start_at"], "end_at": held["end_at"]},
                  parties, controls, places, now)
    if found.state != "PROPOSABLE" or found.kept:
        return
    best = min(found.alternatives, key=lambda a: (
        sum(bool(p["reasons"]) for p in a["parties"].values()), max(p["arrival_at"] for p in a["parties"].values()),
        sum(p["fare_krw"] for p in a["parties"].values()), a["zone_id"], a["bay_id"]))
    place = next(p for p in places if (p["bay_id"], p["pickup_at"]) == (best["bay_id"], best["pickup_at"]))
    await _save(conn, trip, held, root, place, best, closed_by)


def _has_boarded(trip: dict) -> bool:
    return any(s in ON_BOARD for p in trip["parties"].values() for s in p["riders"].values())


def _etas(plan: dict, riders: dict) -> dict[str, datetime]:
    return {i: datetime.fromisoformat(s["eta"]) for s in plan["stops"] for i in s["alight"] if i in riders}


def _arrival(plan: dict, riders: dict) -> datetime:
    return max(_etas(plan, riders).values())


def _latest(first: dict, plan: dict, riders: dict) -> datetime:
    before, after = _etas(first, riders), _etas(plan, riders)
    return max(before.values()) + max(after[i] - before[i] for i in before)


async def _find_places(conn: AsyncConnection, trip: dict, held: dict, root: dict, now: datetime) -> list[dict]:
    asked = {c["call_id"]: {p["pickup_point_id"]: p["walk_seconds"] for p in c["pickup_candidates"]} for c in root["request_body"]["calls"]}
    parties, found = trip["parties"], []
    for candidate in root["result_body"]["candidates"]:
        zone = await pickup_compare.zone_of(conn, candidate["pickup_point_id"])
        walks = {i: asked.get(i, {}).get(candidate["pickup_point_id"]) for i in parties}
        if not zone or zone["zone_id"] == held["zone_id"] or {c["call_id"] for c in candidate["calls"]} != set(parties) or None in walks.values():
            continue
        planned = datetime.fromisoformat(candidate["route_plan"]["pickup_at"])
        soonest = now + REPLY + timedelta(seconds=max(walks.values())) + MINUTE
        pickup_at = max(planned, held["start_at"], soonest.replace(second=0, microsecond=0))
        end_at = pickup_at + timedelta(seconds=zone["stop_seconds"])
        bays = await pickup_compare.free_bays(conn, zone, pickup_at, now)
        taken = {r["bay_id"] for r in await repo.rows(
            conn, "select bay_id from reservations where bay_id = any(%s) and status <> 'RELEASED' and start_at < %s and end_at > %s", bays, end_at, pickup_at)}
        bays = [b for b in bays if b not in taken]
        if not bays:
            continue
        # 확정할 때와 같은 기준으로 거른다. 승차 전에 끝나는 통제라도 지금 통제 중이면 확정되지 않는다
        if await repo.find_block(conn, {**zone, "bay": {"status": "OPEN"}}, pickup_at, end_at, now):
            continue
        plan = {**candidate["route_plan"], "pickup_at": utc_z(pickup_at), "stops": [
            {**s, "eta": utc_z(datetime.fromisoformat(s["eta"]) + (pickup_at - planned))} for s in candidate["route_plan"]["stops"]]}
        basis = {**root["basis"], "candidate": {**candidate, "route_plan": plan}, "parties": {
            i: {**root["basis"]["parties"][i], "agreed_cap": parties[i]["cap_krw"]} for i in parties}}
        quote = await quotes.make_quote(conn, basis)
        if quote:
            found.append({
                "zone_id": zone["zone_id"], "bay_id": bays[0], "pickup_at": pickup_at, "end_at": end_at,
                "valid_until": datetime.fromisoformat(quote["valid_until"]), "plan": plan, "walks": walks, "basis": basis, "quote": quote,
                "quotes": {f["call_id"]: {"fare_krw": f["pooled_estimate_krw"], "arrival_at": _latest(root["snapshot"]["route_plan"], plan, parties[f["call_id"]]["riders"])}
                           for f in quote["parties"]}})
    return found


async def _save(conn: AsyncConnection, trip: dict, held: dict, root: dict, place: dict, best: dict, closed_by: list[str]) -> None:
    await conn.execute("select 1 from drivers where driver_id = %s for key share", (trip["driver_id"],))
    now = await repo.clock(conn)
    until = min(now + REPLY, place["valid_until"])
    if place["pickup_at"] < until + timedelta(seconds=max(place["walks"].values())):
        return
    quote, candidate = place["quote"], place["basis"]["candidate"]
    await conn.execute(
        "insert into dispatch_quotes (quote_request_id, job_id, candidate_id, basis, requested_at, quote_id, quote_body, received_at)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s)",
        (f"qr_{uuid4().hex}", root["job_id"], candidate["candidate_id"], Jsonb(place["basis"]), now, quote["quote_id"], Jsonb(quote), now))
    prior = await repo.row(
        conn, "select p.route_plan, jsonb_object_agg(o.call_id, o.pooled_est) as fares from proposals p join offer_parties o using (proposal_id)"
        " where p.proposal_id = %s group by p.proposal_id", trip["final_proposal_id"])
    was = prior["route_plan"].get("change", {}).get("candidate_id", root["candidate_id"])
    point = next(c["pickup_point_id"] for c in root["result_body"]["candidates"] if c["candidate_id"] == was)
    before = {c["call_id"]: {"pickup_at": utc_z(held["start_at"]), "estimate_krw": prior["fares"][c["call_id"]],
                             "walk_seconds": next((p["walk_seconds"] for p in c["pickup_candidates"] if p["pickup_point_id"] == point), None)}
              for c in root["request_body"]["calls"] if c["call_id"] in trip["parties"]}
    kept = {"closed_by": closed_by, "before": before, "trip_version": trip["version"], "quote_id": quote["quote_id"], "candidate_id": candidate["candidate_id"],
            "walks": place["walks"], "reasons": {i: p["reasons"] for i, p in best["parties"].items()}}
    spot = await repo.load_place(conn, place["zone_id"], place["bay_id"])
    change = await repo.row(
        conn, "insert into proposals (prior_proposal_id, target_trip_id, kind, pickup_at, expires_at, status, route_plan, entrance, change_reason)"
        " values (%s, %s, 'CHANGE', %s, %s, 'HELD', %s, %s, 'ZONE_CLOSED') returning proposal_id, version, status, expires_at, close_reason",
        trip["final_proposal_id"], trip["trip_id"], place["pickup_at"], until, Jsonb({**place["plan"], "change": kept}), spot["entrance"])
    pid = change["proposal_id"]
    later = int((place["pickup_at"] - held["start_at"]).total_seconds())
    for call_id, party in best["parties"].items():
        await conn.execute(
            "insert into offer_parties (proposal_id, call_id, rep_id, solo_est, pooled_est, cap, detour, wait)"
            " select %s, call_id, %s, solo_est, %s, cap, detour, wait + %s from offer_parties where proposal_id = %s and call_id = %s",
            (pid, party["rep_id"], party["fare_krw"], later, trip["final_proposal_id"], call_id))
    await conn.execute(
        "insert into reservations (bay_id, proposal_id, start_at, end_at, seat_count, status, expires_at) values (%s, %s, %s, %s, %s, 'HELD', %s)",
        (place["bay_id"], pid, place["pickup_at"], place["end_at"], held["seat_count"], until))
    await conn.execute(
        "insert into driver_requests (proposal_id, attempt_no, shift_id, driver_id, vehicle_id, requested_at, expires_at) values (%s, 1, %s, %s, %s, %s, %s)",
        (pid, trip["shift_id"], trip["driver_id"], trip["vehicle_id"], now, until))
    await _tell(conn, {**change, "trip": trip, "offers": best["parties"]}, "SYSTEM", now)


async def _tell(conn: AsyncConnection, change: dict, actor: str, now: datetime) -> None:
    pid, version, status = change["proposal_id"], change["version"], change["status"]
    await repo.note(conn, change, status, actor, now, change["close_reason"])
    data = {"trip_id": change["trip"]["trip_id"], "proposal_id": pid, "version": version, "status": status,
            "expires_at": utc_z(change["expires_at"]), "close_reason": change["close_reason"]}
    for call_id in change["offers"]:
        await repo.emit(conn, "pickup.change_proposed", "CALL", call_id, data, pid, version, status)
    await repo.emit(conn, "pickup.change_proposed", "SHIFT", change["trip"]["shift_id"], data, pid, version, status)


async def _load(conn: AsyncConnection, proposal_id: str) -> dict:
    change = await repo.row(conn, "select * from proposals where proposal_id = %s and kind = 'CHANGE' for update", proposal_id)
    offers = await repo.rows(conn, "select * from offer_parties where proposal_id = %s order by call_id for update", proposal_id)
    request = await repo.row(conn, "select * from driver_requests where proposal_id = %s and attempt_no = 1 for update", proposal_id)
    reasons = change["route_plan"]["change"]["reasons"]
    return {**change, "trip": await _load_trip(conn, change["target_trip_id"]), "offers": {o["call_id"]: o for o in offers}, "request": request,
            "asked": [i for i in reasons if reasons[i]]}


async def _end_reason(conn: AsyncConnection, change: dict, now: datetime) -> str | None:
    trip = change["trip"]
    if trip["status"] != "ASSIGNED" or trip["final_proposal_id"] != change["prior_proposal_id"] or set(trip["parties"]) != set(change["offers"]):
        return "CALL_CANCELED"
    if now >= change["expires_at"]:
        if any(change["offers"][i]["decision"] is None for i in change["asked"]):
            return "REP_TIMEOUT"
        return "NO_DRIVER" if change["request"]["decision"] is None else "RECHECK_FAILED"
    controls = await _load_controls(conn, now)
    spots = {r["proposal_id"]: r for r in await repo.rows(
        conn, "select r.proposal_id, r.start_at, r.end_at, z.zone_id, r.status = 'HELD' and b.status = 'OPEN' and z.status = 'OPEN' as is_open"
        " from reservations r join bays b using (bay_id) join zones z using (zone_id) where r.proposal_id = any(%s)",
        [change["proposal_id"], change["prior_proposal_id"]])}
    old, new = spots[change["prior_proposal_id"]], spots[change["proposal_id"]]
    is_needed = set(change["route_plan"]["change"]["closed_by"]) & set(_closed_by(controls, old)) and new["is_open"] and not _closed_by(controls, new)
    has_reps = all(trip["parties"][i]["rep_id"] == o["rep_id"] for i, o in change["offers"].items())
    return None if is_needed and has_reps and not _has_boarded(trip) else "RECHECK_FAILED"


async def _close(conn: AsyncConnection, change: dict, reason: str, actor: str, now: datetime) -> None:
    pid, trip = change["proposal_id"], change["trip"]
    if reason == "NO_DRIVER":  # 운행까지 끝낼 수 있어 근무를 바꾸기 전에 호출 → 기사 순으로 잠근다. 늦게 잠그면 위치 보고와 교착된다
        await repo.load_calls(conn, list(trip["parties"]))
        await repo.lock_drivers(conn, [trip["shift_id"]])
        now = await repo.clock(conn)  # 기다리는 사이 통제나 대기 마감이 지났을 수 있다
    await conn.execute("update proposals set status = 'CLOSED', close_reason = %s where proposal_id = %s", (reason, pid))
    await conn.execute("update reservations set status = 'RELEASED' where proposal_id = %s and status = 'HELD'", (pid,))
    await conn.execute("update driver_requests set closed_at = %s, close_reason = %s where proposal_id = %s and closed_at is null", (now, reason, pid))
    change |= {"status": "CLOSED", "close_reason": reason}
    await _tell(conn, change, actor, now)
    if reason == "NO_DRIVER":  # 기사가 거절했거나 답하지 않았다. 승객의 신청은 남기고 이 기사만 뺀다
        from dispatch import pickup_change_failure  # cancel → matching → 이 모듈로 돌아와 위에서는 부를 수 없다
        await pickup_change_failure.find_other_car(conn, trip["trip_id"], actor, now)


def _result(change: dict, decision: str, now: datetime) -> str:
    if decision == "DECLINED":
        return decision
    if change["status"] == "HELD" and now >= change["expires_at"]:
        return "CLOSED"
    if change["status"] != "HELD":
        return change["status"]
    if any(change["offers"][i]["decision"] is None for i in change["asked"]):
        return "WAITING_CONSENT"
    return "WAITING_DRIVER" if change["request"]["decision"] is None else "READY"


async def is_change(conn: AsyncConnection, proposal_id: str) -> bool:
    async with conn.transaction():
        return bool(await repo.row(conn, "select 1 from proposals where proposal_id = %s and kind = 'CHANGE'", proposal_id))


async def respond_as_representative(conn: AsyncConnection, member_id: str, proposal_id: str, decision: str, version: int, key: UUID,
                                    request_hash: str) -> dict:
    return await once(conn, member_id, key, request_hash, lambda: _answer_offer(conn, member_id, proposal_id, decision, version))


async def _answer_offer(conn: AsyncConnection, member_id: str, proposal_id: str, decision: str, version: int) -> dict:
    me = await repo.row(
        conn, "select o.call_id, m.participant_id from offer_parties o join calls c using (call_id) join party_members m using (party_id)"
        " where o.proposal_id = %s and m.member_id = %s and m.invite_status = 'ACCEPTED'", proposal_id, member_id)
    if not me:
        raise ApiError(404, "PROPOSAL_NOT_FOUND", "제안을 찾을 수 없습니다.")
    await repo.lock(conn)
    change, now = await _load(conn, proposal_id), await repo.clock(conn)
    call_id = me["call_id"]
    offer, party = change["offers"][call_id], change["trip"]["parties"].get(call_id)
    if me["participant_id"] != (party or offer)["rep_id"]:
        raise ApiError(403, "NOT_REPRESENTATIVE", "일행의 대표만 할 수 있습니다.")
    if change["version"] != version:
        raise ApiError(409, "VERSION_CONFLICT", "내용이 바뀌었습니다. 최신 내용을 확인해 주세요.")
    if offer["decision"] and offer["decision"] != decision:
        raise ApiError(409, "PROPOSAL_ALREADY_RESPONDED", "이미 다르게 응답한 제안입니다.")
    if not offer["decision"]:
        _check_open(change, await _end_reason(conn, change, now), now, "PROPOSAL_CLOSED", 409)
        if call_id not in change["asked"]:
            raise ApiError(409, "CONSENT_NOT_REQUIRED", "동의하지 않아도 되는 변경입니다.")
        await conn.execute("update offer_parties set decision = %s, replied_at = %s where offer_party_id = %s", (decision, now, offer["offer_party_id"]))
        await record(conn, proposal_id, call_id, f"REP_{decision}", "CUSTOMER", version)
        offer |= {"decision": decision, "replied_at": now}
        if decision == "DECLINED":
            await _close(conn, change, "REP_REJECTED", "CUSTOMER", now)
        else:
            await repo.bump(conn, call_id)
            await _confirm(conn, change, decision, now)
    return {"proposal_id": proposal_id, "version": version, "decision": decision, "replied_at": utc_z(offer["replied_at"]), "call_id": call_id,
            "status": change["status"], "result": _result(change, decision, now), "expires_at": utc_z(change["expires_at"]), "close_reason": change["close_reason"],
            "is_all_accepted": all(change["offers"][i]["decision"] == "ACCEPTED" for i in change["asked"])}


async def respond_as_driver(conn: AsyncConnection, driver_id: str, proposal_id: str, body: dict, key: UUID, request_hash: str) -> dict:
    return await once(conn, driver_id, key, request_hash, lambda: _answer_request(conn, driver_id, proposal_id, body))


async def _answer_request(conn: AsyncConnection, driver_id: str, proposal_id: str, body: dict) -> dict:
    await repo.lock(conn)
    change, now = await _load(conn, proposal_id), await repo.clock(conn)
    request, decision = change["request"], body["decision"]
    if request["driver_id"] != driver_id:
        raise ApiError(403, "NOT_REQUESTED_DRIVER", "이 요청을 받은 기사가 아닙니다.")
    if (change["version"], request["attempt_no"]) != (body["version"], body["attempt_no"]):
        raise ApiError(409, "PROPOSAL_VERSION_CONFLICT", "제안이 바뀌었습니다.")
    if request["decision"] and request["decision"] != decision:
        raise ApiError(409, "PROPOSAL_ALREADY_RESPONDED", "이미 다르게 응답한 요청입니다.")
    if not request["decision"]:
        _check_open(change, await _end_reason(conn, change, now), now, "PROPOSAL_ALREADY_CLOSED", 410)
        await conn.execute(
            "update driver_requests set decision = %s, decline_reason = %s, replied_at = %s, closed_at = %s, close_reason = %s"
            " where proposal_id = %s and attempt_no = 1", (decision, body["decline_reason"], now, now, decision, proposal_id))
        await repo.note(conn, change, f"DRIVER_{decision}", "DRIVER", now)
        request |= {"decision": decision}
        if decision == "DECLINED":
            await _close(conn, change, "NO_DRIVER", "DRIVER", now)
        else:
            await _confirm(conn, change, decision, now)
    shift = await repo.row(conn, "select duty_status, state_version from shifts where shift_id = %s", request["shift_id"])
    return {"proposal_id": proposal_id, "decision": decision, "result": _result(change, decision, now), "trip_id": change["target_trip_id"], **shift}


async def _confirm(conn: AsyncConnection, change: dict, decision: str, now: datetime) -> None:
    """마지막 수락이면 같은 트랜잭션에서 확정한다. 확정할 수 없게 됐으면 새 칸만 풀고 기존 배정을 남긴다."""
    if _result(change, decision, now) == "READY" and await pickup_change_apply.apply(conn, change, now):
        await _close(conn, change, "RECHECK_FAILED", "SYSTEM", now)


def _check_open(change: dict, reason: str | None, now: datetime, closed: str, expired_status: int) -> None:
    is_late = change["status"] == "HELD" and now >= change["expires_at"] and reason != "CALL_CANCELED"
    if is_late or change["close_reason"] == "REP_TIMEOUT":
        raise ApiError(expired_status, "PROPOSAL_EXPIRED", "응답 시간이 지났습니다.")
    if change["status"] != "HELD" or reason:
        raise ApiError(409, closed, "이미 끝난 제안입니다.")


async def _find_live(conn: AsyncConnection, trip_id: str) -> dict | None:
    return await repo.row(
        conn, "select p.proposal_id, p.version, p.pickup_at, p.expires_at, p.change_reason, p.prior_proposal_id, p.route_plan, p.route_plan->'change' as change,"
        " q.attempt_no, q.decision as driver_decision,"
        " (select jsonb_object_agg(o.call_id, o.decision) from offer_parties o where o.proposal_id = p.proposal_id) as decisions"
        " from proposals p join driver_requests q using (proposal_id)"
        " where p.target_trip_id = %s and p.kind = 'CHANGE' and p.status = 'HELD' and p.expires_at > clock_timestamp()", trip_id)


def _is_answered(live: dict) -> bool:
    return bool(live["driver_decision"]) and all(live["decisions"][i] for i, reasons in live["change"]["reasons"].items() if reasons)


async def read_for_call(conn: AsyncConnection, trip: dict, call_id: str, now: datetime) -> dict[str, Any]:
    live = await _find_live(conn, trip["trip_id"])
    offer = live and await repo.row(
        conn, "select rep_id, pooled_est, decision from offer_parties where proposal_id = %s and call_id = %s", live["proposal_id"], call_id)
    is_changed = await is_change(conn, trip["final_proposal_id"])
    if not offer:
        return {"is_changed": is_changed, "change_reason": None, "alternatives": []}
    reasons, walk = live["change"]["reasons"][call_id], live["change"]["walks"][call_id]
    riders = {r["participant_id"]: None for r in await repo.rows(
        conn, "select participant_id from trip_passengers where trip_party_id = %s", trip["trip_party_id"])}
    return {"is_changed": is_changed, "change_reason": live["change_reason"], "alternatives": [{
        "proposal_id": live["proposal_id"], "version": live["version"], "pickup": await repo.row(conn, PLACE, live["proposal_id"]),
        "pickup_at": utc_z(live["pickup_at"]), "walk_seconds": walk,
        "wait_seconds": max(0, int((live["pickup_at"] - now).total_seconds()) - walk),
        "party_fare_estimate_krw": offer["pooled_est"], "party_fare_cap_krw": trip["agreed_cap"], "is_consent_required": bool(reasons),
        "is_representative": trip["participant_id"] == offer["rep_id"],
        "consent_reasons": reasons, "decision": offer["decision"], "before": live["change"]["before"][call_id],
        "arrival_at": utc_z(_arrival(live["route_plan"], riders)), "is_all_answered": _is_answered(live), "respond_by": utc_z(live["expires_at"]) if reasons else None,
        "expires_at": utc_z(live["expires_at"])}]}


async def read_for_driver(conn: AsyncConnection, trip_id: str) -> dict | None:
    live = await _find_live(conn, trip_id)
    if not live:
        return None
    asked = [i for i, reasons in live["change"]["reasons"].items() if reasons]
    return {"proposal_id": live["proposal_id"], "version": live["version"], "attempt_no": live["attempt_no"], "reason": live["change_reason"],
            "current": await repo.row(conn, PLACE, live["prior_proposal_id"]), "pickup": await repo.row(conn, PLACE, live["proposal_id"]),
            "pickup_at": utc_z(live["pickup_at"]), "respond_by": utc_z(live["expires_at"]), "decision": live["driver_decision"],
            "consent": {"required_count": len(asked), "waiting_count": sum(live["decisions"][i] is None for i in asked)}}
