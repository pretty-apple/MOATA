"""응답이 모두 모인 승차장 변경안을 다시 확인하고 운행에 반영한다 (#363).

부르는 쪽(pickup_change)의 트랜잭션, 배차 잠금, _load한 변경안을 그대로 쓴다. 중간에 실패하면 응답까지 함께 되돌아간다.
"""
import uuid
from datetime import datetime

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from core.http import utc_z
from dispatch import repository as repo
from dispatch.pickup_change_commit import ON_BOARD, judge

SPOT = """
    select r.bay_id, r.start_at, r.end_at, r.status, r.expires_at, z.zone_id, p.pickup_point_id
      from reservations r join bays b using (bay_id) join zones z using (zone_id) join dispatch_pickup_policy p using (zone_id)
     where r.proposal_id = %s for update of r"""
HAS_BOARDED = """
    select 1 from trip_passengers x join trip_parties y using (trip_party_id)
     where y.trip_id = %s and (x.boarded_at is not null or x.status = any(%s)) limit 1"""
OPEN_CONTACT = ("PENDING", "APPROVED", "CONNECTING", "IN_CALL")


async def apply(conn: AsyncConnection, change: dict, now: datetime) -> str | None:
    """확정하면 None, 조건이 어긋나 아무것도 바꾸지 않았으면 사유를 준다."""
    trip, request = change["trip"], change["request"]
    await repo.lock_drivers(conn, [trip["shift_id"]])
    driver = await repo.load_driver(conn, trip["shift_id"])
    spot = await repo.row(conn, SPOT, change["proposal_id"])
    # 구역을 잠근 뒤의 시각으로 통제와 기한을 본다. 여기서 기다리는 사이에 바뀔 수 있다
    place = spot and await repo.load_place(conn, spot["zone_id"], spot["bay_id"])
    now = await repo.clock(conn)
    is_blocked = bool(place) and await repo.find_block(conn, place, spot["start_at"], spot["end_at"], now) is not None
    heads = await repo.rows(conn, "select call_id, headcount from call_conditions where call_id = any(%s)", list(trip["parties"]))
    found = judge(
        {"change_id": change["proposal_id"], "version": change["version"], "trip_id": change["target_trip_id"],
         "trip_version": change["route_plan"]["change"]["trip_version"], "driver_id": request["driver_id"], "expires_at": change["expires_at"],
         "affected_calls": list(change["offers"]), "consent_calls": change["asked"], "driver_decision": request["decision"],
         "rep_decisions": {i: o["decision"] for i, o in change["offers"].items()},
         "new": spot and {"zone_id": spot["zone_id"], "pickup_point_id": spot["pickup_point_id"], "bay_id": spot["bay_id"],
                          "pickup_at": spot["start_at"], "end_at": spot["end_at"]}},
        {"latest_version": change["version"], "committed_version": None, "trip": trip,
         "passengers": {i: p["riders"] for i, p in trip["parties"].items()}, "headcounts": {h["call_id"]: h["headcount"] for h in heads},
         "seats": min(driver["capacity"], driver["vehicle_capacity"]),
         "has_boarding": await repo.row(conn, HAS_BOARDED, trip["trip_id"], list(ON_BOARD)) is not None,
         "is_blocked": is_blocked,
         "is_bay_free": bool(spot) and spot["status"] == "HELD" and spot["expires_at"] > now,
         "is_driver_available": (driver["driver_id"], driver["vehicle_id"], driver["duty_status"])
                                == (request["driver_id"], request["vehicle_id"], "ASSIGNED"),
         "is_fare_kept": {i: p["cap_krw"] is None or change["offers"][i]["pooled_est"] <= p["cap_krw"] for i, p in trip["parties"].items()}},
        now)
    if found.action != "COMMIT":
        return found.reason
    await _save(conn, change, place, found.plan, now)
    return None


async def _save(conn: AsyncConnection, change: dict, place: dict, plan: dict, now: datetime) -> None:
    trip, pid, prior, new = change["trip"], change["proposal_id"], change["prior_proposal_id"], plan["new"]
    trip_id, kept = trip["trip_id"], change["route_plan"]["change"]
    await _save_context(conn, change, place)
    # 이전 칸을 풀고 새 칸을 확정한다
    await conn.execute("update reservations set status = 'RELEASED' where proposal_id = %s and status <> 'RELEASED'", (prior,))
    await conn.execute("update reservations set status = 'RESERVED' where proposal_id = %s and status = 'HELD'", (pid,))
    await conn.execute("update proposals set status = 'CONFIRMED', shift_id = %s where proposal_id = %s", (trip["shift_id"], pid))
    # 승차 마감은 차가 새 지점에 처음 도착할 때 다시 정해진다
    await conn.execute("update trips set final_proposal_id = %s, version = version + 1, boarding_deadline_at = null where trip_id = %s", (pid, trip_id))
    await conn.execute(
        "update trip_stops set name = %s, location = %s, eta = %s, arrived_at = null, status = 'PLANNED' where trip_id = %s and kind = 'PICKUP'",
        (place["name"], place["location"], new["pickup_at"], trip_id))
    for stop in change["route_plan"]["stops"]:
        await conn.execute(
            "update trip_stops set eta = %s where trip_id = %s and stop_id in (select x.dropoff_stop_id from trip_passengers x"
            " join trip_parties y using (trip_party_id) where y.trip_id = %s and x.participant_id = any(%s))",
            (stop["eta"], trip_id, trip_id, stop["alight"]))
    # 이전 PIN, 체크인, 연락 권한은 다시 쓸 수 없다
    for call_id in change["offers"]:
        await conn.execute(
            "update trip_parties set accepted_proposal_id = %s, pin_ref = %s, pin_checked_at = null"
            " where trip_id = %s and call_id = %s and left_at is null", (pid, uuid.uuid4().hex, trip_id, call_id))
    rides = [r["ride_id"] for r in await repo.rows(
        conn, "update trip_passengers x set status = 'WAITING' from trip_parties y where y.trip_party_id = x.trip_party_id"
        " and y.trip_id = %s and x.participant_id = any(%s) returning x.ride_id", trip_id, plan["revoke_participants"])]
    await conn.execute("update check_ins set invalidated_at = %s where proposal_id = %s and invalidated_at is null", (now, prior))
    await conn.execute(
        "update contact_attempts set status = 'CANCELED', ended_at = %s where status = any(%s)"
        " and session_id in (select session_id from meet_sessions where ride_id = any(%s))", (now, list(OPEN_CONTACT), rides))
    await conn.execute("update meet_sessions set status = 'CLOSED', ended_at = %s where ride_id = any(%s) and ended_at is null", (now, rides))
    change["status"] = "CONFIRMED"
    await repo.note(conn, change, "CONFIRMED", "SYSTEM", now)
    data = {"trip_id": trip_id, "proposal_id": pid, "version": change["version"], "pickup": repo.pickup_of(place),
            "pickup_at": utc_z(new["pickup_at"]), "boarding_deadline_at": None, "closed_by": kept["closed_by"]}
    for call_id in change["offers"]:
        await repo.emit(conn, "pickup.changed", "CALL", call_id, data, pid, change["version"])
    await repo.emit(conn, "pickup.changed", "SHIFT", trip["shift_id"], data, pid, change["version"])


async def _save_context(conn: AsyncConnection, change: dict, place: dict) -> None:
    """요금 정산과 배정 조회는 운행의 확정 제안으로 배차 근거를 읽는다. 새 제안에도 새 견적을 가리키는 근거를 남긴다."""
    pid, kept, policy = change["proposal_id"], change["route_plan"]["change"], place["policy"]
    before = await repo.row(conn, "select * from dispatch_context where proposal_id = %s", change["prior_proposal_id"])
    quote = (await repo.row(conn, "select quote_body from dispatch_quotes where quote_id = %s", kept["quote_id"]))["quote_body"]
    route = {name: value for name, value in change["route_plan"].items() if name != "change"}
    snapshot = {**before["snapshot"], "route_plan": route, "quote": quote, "bay_id": place["bay"]["bay_id"],
                "location": place["location"], "pickup_point_id": policy["pickup_point_id"], "stop_seconds": policy["stop_seconds"],
                "policy_revision": policy["revision"],
                "calls": {i: {**c, "walk_seconds": kept["walks"][i]} for i, c in before["snapshot"]["calls"].items()}}
    # 작업의 후보 하나에는 근거가 한 줄만 있다. 전에 쓴 지점으로 되돌아가면 제안 번호를 붙여 구분한다
    used = await repo.row(conn, "select 1 from dispatch_context where job_id = %s and candidate_id = %s", before["job_id"], kept["candidate_id"])
    await conn.execute(
        "insert into dispatch_context (proposal_id, job_id, candidate_id, zone_id, held_at, rep_by, secure_by, quote_id, quote_until, snapshot)"
        " values (%s, %s, %s, %s, %s, null, %s, %s, %s, %s)",
        (pid, before["job_id"], f"{kept['candidate_id']}@{pid}" if used else kept["candidate_id"], place["zone_id"],
         change["request"]["requested_at"], change["expires_at"], kept["quote_id"], quote["valid_until"], Jsonb(snapshot)))
