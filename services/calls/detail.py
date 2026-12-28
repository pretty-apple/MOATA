from boarding.current import call_not_found
from core.db import db
from core.http import ApiError, utc_z
from dispatch.repository import row
from matching import repository as matching

# 한 문장으로 읽어 모든 칸이 같은 시점의 값이다. participant_id가 비면 이 호출의 수락한 일행이 아니다.
# trip_id는 확정된 호출이 지금 참여 중인 실제 운행만, end_reason은 지금의 종료 상태로 바뀐 마지막 기록만 본다
DETAIL = f"""select c.call_id, c.mode, c.status, c.requested_at, {matching.WAIT_LIMIT_AT} as wait_limit_at, c.state_version, c.agreed_cap, m.participant_id,
    c.origin_name, c.origin_address, st_y(c.origin::geometry) as origin_lat, st_x(c.origin::geometry) as origin_lng,
    m.dropoff_name, m.dropoff_address, st_y(m.dropoff::geometry) as dropoff_lat, st_x(m.dropoff::geometry) as dropoff_lng,
    coalesce(k.headcount, (select count(*) from party_members x where x.party_id = c.party_id and x.invite_status = 'ACCEPTED')) as headcount,
    k.taxi_type, k.gender_rule, k.walk_limit, k.wait_limit, k.detour_limit, k.max_size,
    case when c.status in ('CONFIRMED', 'BOARDED') then (
      select t.trip_id from trip_parties y join trips t on t.trip_id = y.trip_id and t.final_proposal_id = y.accepted_proposal_id
      join offer_parties o on o.proposal_id = y.accepted_proposal_id and o.call_id = y.call_id
      where y.call_id = c.call_id and y.left_at is null and t.status in ('ASSIGNED', 'IN_PROGRESS')) end as trip_id,
    case when c.status in ('COMPLETED', 'CANCELED', 'UNMATCHED', 'NO_SHOW') then (
      select e.reason from call_events e
      where e.call_id = c.call_id and e.after_status = c.status and e.before_status is distinct from e.after_status
      order by e.occurred_at desc, e.event_no desc limit 1) end as end_reason
    from calls c left join call_conditions k using (call_id)
    left join party_members m on m.party_id = c.party_id and m.member_id = %s and m.invite_status = 'ACCEPTED'
    where c.call_id = %s"""


def _place(call: dict, kind: str) -> dict | None:
    if call[f"{kind}_lat"] is None:
        return None
    return {key: call[f"{kind}_{key}"] for key in ("name", "address", "lat", "lng")}


async def read_detail(member_id: str, call_id: str) -> dict:
    async with db.connection() as conn, conn.transaction():
        await conn.execute("set transaction read only")
        call = await row(conn, DETAIL, member_id, call_id)
    if not call:
        raise call_not_found()
    if not call["participant_id"]:
        raise ApiError(403, "NOT_CALL_MEMBER", "이 호출의 일행만 볼 수 있습니다.")
    return {
        "call_id": call["call_id"], "mode": call["mode"], "status": call["status"],
        "origin": _place(call, "origin"), "destination": _place(call, "dropoff"), "headcount": call["headcount"],
        "requested_at": utc_z(call["requested_at"]), "wait_limit_at": call["wait_limit_at"] and utc_z(call["wait_limit_at"]),
        "state_version": call["state_version"],
        # taxi_type은 신청한 조건에 반드시 있다. 비었으면 조건 줄이 없는 것이다
        "condition": call["taxi_type"] and {
            "taxi_type": call["taxi_type"], "gender_rule": call["gender_rule"], "walk_limit_minutes": call["walk_limit"],
            "wait_limit_minutes": call["wait_limit"], "detour_limit_minutes": call["detour_limit"], "max_size": call["max_size"]},
        "agreed_cap_krw": call["agreed_cap"], "trip_id": call["trip_id"], "end_reason": call["end_reason"]}
