"""기사 수락 직후 다시 검사하고 운행 하나로 저장한다. 수락을 기록한 연결과 트랜잭션을 그대로 쓴다."""
import uuid
from datetime import timedelta

from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation

from core.http import utc_z
from dispatch import repository as repo
from dispatch import rules, search
from planning.supply import offers

RACED = {"trips_active_shift": "DRIVER_BUSY", "trip_parties_active_call": "CALL_CHANGED"}


class RecheckFailed(Exception):
    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


class EvidenceStale(Exception):
    """조회해 온 위치·도착 시각이 잠금 뒤의 값과 다르다. 아무것도 바꾸지 말고 다시 조회해야 한다."""


async def finalize_locked(conn: AsyncConnection, p: dict, attempt: dict, supply: dict) -> dict:
    """조건이 하나라도 깨졌으면 RecheckFailed. 부르는 쪽이 이 함수가 쓴 것만 되돌리고 제안을 닫는다.

    기록이 어긋났는지(repo.is_torn)는 부르는 쪽이 수락을 적기 전에 본다. 이때는 수락한 차례가 있는 것이 맞다.
    """
    now = await repo.clock(conn)
    if now >= p["expires_at"]:
        raise RecheckFailed("HOLD_EXPIRED")
    if not repo.has_consent(p):
        raise RecheckFailed("CONSENT_MISSING")
    until = await search.rematch_until(conn, list(p["calls"]))  # 기한 전에 만든 제안이라도 재탐색 창이 닫힌 뒤에는 확정하지 않는다
    if until and now >= until:
        raise RecheckFailed("REMATCH_WINDOW_CLOSED")
    if supply["route_cost_version"] is None:
        raise EvidenceStale("ROUTE_COST")
    if changed := await repo.find_change(conn, p, now, supply["route_cost_version"]):
        raise RecheckFailed(changed)
    driver = await repo.load_driver(conn, attempt["shift_id"])  # 제안을 읽을 때 이미 잠갔다
    found, reasons = rules.rank_drivers(repo.need_of(p), [driver], supply, set(), now)
    if not found:
        reason = reasons[attempt["shift_id"]]
        raise EvidenceStale(reason) if reason == "ETA_UNKNOWN" else RecheckFailed(reason)
    if (driver["driver_id"], driver["vehicle_id"]) != (attempt["driver_id"], attempt["vehicle_id"]):
        raise RecheckFailed("SHIFT_CHANGED")
    basis = (repo.need_of(p), driver, supply, now)
    try:
        return await _save(conn, p, attempt, driver, rules.eta_of(*basis), rules.confirm_by_of(*basis), now, until)
    except UniqueViolation as e:
        if e.diag.constraint_name not in RACED:
            raise
        raise RecheckFailed(RACED[e.diag.constraint_name]) from None


async def _save(conn, p, attempt, driver, eta, confirm_by, now, until) -> dict:
    pid, shift_id, plan = p["proposal_id"], attempt["shift_id"], p["route_plan"]
    trip_id = (await repo.row(conn, "insert into trips (shift_id, final_proposal_id, plate_shown, assigned_at) values (%s, %s, %s, %s) returning trip_id",
                              shift_id, pid, driver["plate"], now))["trip_id"]
    people = {x["participant_id"]: x for call in p["calls"].values() for x in call["people"]}
    stop = "insert into trip_stops (trip_id, sequence, kind, name, location, eta) values (%s, %s, %s, %s, %s, %s)"\
           " returning stop_id, sequence, kind, name, st_y(location::geometry) as lat, st_x(location::geometry) as lng, eta"
    stops = [await repo.row(conn, stop, trip_id, 1, "PICKUP", p["place"]["name"], p["place"]["location"], p["pickup_at"])]
    dropoffs = {}
    for sequence, planned in enumerate(plan["stops"], 2):
        first = people[planned["alight"][0]]
        name = first["dropoff_name"] or repo.area_of(first["dropoff_address"]) or "하차 지점"
        stops.append(await repo.row(conn, stop, trip_id, sequence, "DROPOFF", name, first["dropoff"], planned["eta"]))
        dropoffs |= dict.fromkeys(planned["alight"], stops[-1]["stop_id"])
    for call_id, offer in p["offers"].items():
        call = p["calls"][call_id]
        party = (await repo.row(
            conn, "insert into trip_parties (trip_id, accepted_proposal_id, call_id, pin_ref, current_rep_id, joined_at) values (%s, %s, %s, %s, %s, %s)"
            " returning trip_party_id", trip_id, pid, call_id, uuid.uuid4().hex, call["rep_id"], now))["trip_party_id"]
        for x in call["people"]:
            await conn.execute("insert into trip_passengers (trip_party_id, participant_id, pickup_stop_id, dropoff_stop_id) values (%s, %s, %s, %s)",
                               (party, x["participant_id"], stops[0]["stop_id"], dropoffs[x["participant_id"]]))
        # 상한은 대표가 보고 동의한 외부 동승에만 남긴다. 정산이 이 값을 넘는 요금을 깎는다. 다시 배차해도 오르지 않는 것은 재검사의 check_quote가 지킨다
        if await repo.change(conn, "update calls set status = 'CONFIRMED', active_proposal_id = null, dispatch_generation = dispatch_generation + 1,"
                                   " agreed_cap = case when mode = 'EXTERNAL_POOL' then %s else agreed_cap end"
                                   " where call_id = %s and status = 'PROVISIONAL' and active_proposal_id = %s and version = %s",
                             offer["cap"], call_id, pid, call["version"]) != 1:
            raise RecheckFailed("CALL_CHANGED")
        await repo.note_call(conn, call_id, "PROVISIONAL", "CONFIRMED", None, "DRIVER", now)
    await conn.execute("delete from dispatch_member_holds where proposal_id = %s", (pid,))
    if await repo.change(conn, "update shifts set duty_status = 'ASSIGNED' where shift_id = %s and duty_status = 'ONLINE'", shift_id) != 1:
        raise RecheckFailed("DRIVER_BUSY")
    await offers.close(conn, driver["driver_id"], driver["vehicle_id"], "ACTUAL_DISPATCH", now)
    await repo.note(conn, p, "CONFIRMED", "DRIVER", now)
    await conn.execute("insert into trip_events (trip_id, event_type, actor, occurred_at) values (%s, 'ASSIGNED', 'DRIVER', %s)", (trip_id, now))
    shared = {"trip_id": trip_id, "proposal_id": pid, "call_status": "CONFIRMED", "trip_status": "ASSIGNED", "pickup": repo.pickup_of(p["place"]),
              "pickup_at": utc_z(p["pickup_at"]), "boarding_deadline_at": None}  # 승차 마감은 차가 지점에 처음 도착할 때 정해진다
    car = {"driver": {"driver_id": driver["driver_id"], "display_name": f"{driver['name'][0]}**"},
           "vehicle": {"plate_number": driver["plate"], "model": driver["model"], "color": driver["color"]},
           "driver_eta_seconds": round(max(eta - now, timedelta(0)).total_seconds())}
    for call_id in p["offers"]:  # 승객에게는 정차 목록을 주지 않는다. 다른 일행의 하차 지점이 들어 있다
        await repo.emit(conn, "dispatch.assigned", "CALL", call_id, {**shared, **car}, pid, p["version"], trip_id)
    await repo.emit(conn, "dispatch.assigned", "SHIFT", shift_id, {**shared, "stops": [{**s, "eta": utc_z(s["eta"])} for s in stops]}, pid, p["version"], trip_id)
    # 앞의 저장이 늦어져 마감에 닿았거나 승객이나 차가 제때 닿을 수 없게 됐어도 확정하지 않도록 기한 조건을 마지막에 건다
    if await repo.change(conn, "update reservations set status = 'RESERVED' where proposal_id = %s and status = 'HELD' and expires_at > clock_timestamp()", pid) != 1:
        raise RecheckFailed("HOLD_EXPIRED")
    if await repo.change(conn, "update proposals set status = 'CONFIRMED', shift_id = %s where proposal_id = %s and version = %s"
                               " and status = 'DRIVER_PENDING' and expires_at > clock_timestamp() and clock_timestamp() <= %s and clock_timestamp() <= %s"
                               " and clock_timestamp() < coalesce(%s::timestamptz, 'infinity')",
                         shift_id, pid, p["version"], repo.leave_by_of(p), confirm_by, until) != 1:
        late = await repo.clock(conn)
        if late >= p["expires_at"]:
            raise RecheckFailed("HOLD_EXPIRED")
        if until and late >= until:
            raise RecheckFailed("REMATCH_WINDOW_CLOSED")
        raise RecheckFailed("PICKUP_UNREACHABLE" if late > repo.leave_by_of(p) else "ETA_LATE")
    return {"proposal_status": "CONFIRMED", "trip_id": trip_id}
