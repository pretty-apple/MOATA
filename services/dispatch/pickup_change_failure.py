"""승차 지점이 통제됐는데 새 승차장으로 바꾸지 못한 호출을 DB에서 찾는다 (#364). 판정은 pickup_change_recovery가 하고 여기서는 읽기만 한다."""
from datetime import datetime

from psycopg import AsyncConnection

from dispatch import pickup_change, pickup_change_recovery
from dispatch import repository as repo

EVENT = "PICKUP_CHANGE_FAILED"  # 이 사유로 한 무료 취소. 자진 취소에서 뺀다
OFFERED = ("FIND_OTHER_CAR", "OFFER_REASSIGN_OR_CANCEL")
# 원확정에서 나왔고 지금 막는 통제 때문에 만든 변경안. 답을 기다리는 것이 있으면 그것을, 없으면 마지막에 끝난 것을 본다
CHANGE = """
    select p.proposal_id as change_id, p.version, p.target_trip_id as trip_id, p.prior_proposal_id, p.close_reason, q.driver_id,
           p.route_plan->'change'->'closed_by' as closed_by,
           array(select o.call_id from offer_parties o where o.proposal_id = p.proposal_id) as calls
      from proposals p join driver_requests q on q.proposal_id = p.proposal_id and q.attempt_no = 1
     where p.kind = 'CHANGE' and p.prior_proposal_id = %s and p.route_plan->'change'->'closed_by' ?| %s
     order by p.status = 'HELD' desc, p.expires_at desc limit 1"""
PASSENGERS = """
    select y.call_id, jsonb_object_agg(x.participant_id, x.status) as riders,
           bool_or(x.boarded_at is not null or x.status in ('BOARDED', 'ALIGHTED')) as has_boarded
      from trip_parties y join trip_passengers x using (trip_party_id)
     where y.trip_id = %s and y.left_at is null group by y.call_id"""


async def is_failed(conn: AsyncConnection, trip_id: str, call_id: str, now: datetime) -> bool:
    """이 호출에 무료 취소를 열어야 하는가. 출발 전이고, 통제가 아직 원 승차 지점을 막고, 이 일행이 아무도 타지 않았을 때만 참이다."""
    trip = await repo.row(conn, "select t.trip_id, t.status, t.final_proposal_id, s.driver_id from trips t join shifts s using (shift_id)"
                                " where t.trip_id = %s and t.status = 'ASSIGNED'", trip_id)
    held = trip and await repo.row(conn, "select b.zone_id, r.start_at, r.end_at from reservations r join bays b using (bay_id)"
                                         " where r.proposal_id = %s and r.status <> 'RELEASED'", trip["final_proposal_id"])
    closed_by = held and pickup_change._closed_by(await pickup_change._load_controls(conn, now), held)
    if not closed_by:
        return False
    change = await repo.row(conn, CHANGE, trip["final_proposal_id"], closed_by)
    control_id = next(i for i in closed_by if not change or i in change["closed_by"])
    parties = {p["call_id"]: p for p in await repo.rows(conn, PASSENGERS, trip_id)}
    proposal = change and {**change, "control_id": control_id}
    if change and set(change["calls"]) != set(parties):  # 상대가 빠져 이 변경안은 확정될 수 없고 같은 통제로 다시 만들지도 않는다
        proposal["close_reason"] = "RECHECK_FAILED"
    boarded = [i for i, p in parties.items() if p["has_boarded"]]
    found = pickup_change_recovery.judge(proposal, {
        "latest_version": change and change["version"], "committed_version": None, "recovered_version": None,
        "control": {"control_id": control_id, "is_active": True}, "trip": trip, "affected_calls": list(parties),
        "passengers": {i: p["riders"] for i, p in parties.items()}, "has_boarding": bool(boarded), "boarded_calls": boarded,
        "change_holds": [], "recovered_calls": []})
    return found.action in OFFERED and call_id in found.plan["calls"]
