"""전원이 확인한 일행 전용 경로를 저장된 하차 순서 그대로 읽는다 (#297). 읽기만 하며 순서를 만들거나 고치지 않는다.

outcome은 READY 또는 HELD다. 비용을 붙이는 일(#288)과 호출에서 경로를 찾는 일(P07)은 여기서 하지 않는다.
결과를 쓰기 직전에 is_unchanged로 다시 대조한다.
"""
from dataclasses import dataclass, field

from psycopg import AsyncConnection

from dispatch import repository as repo
from dispatch.basis import canonical


@dataclass(frozen=True)
class Basis:
    """회원과 좌표가 들어 있어 출력에 보이지 않는다."""
    body: str = field(repr=False)


class _Held(Exception):
    pass


async def read(conn: AsyncConnection, party_id: str, route_plan_id: str, route_version: int) -> dict:
    """conn은 트랜잭션 밖이어야 한다."""
    try:
        party, people, plan = await _snapshot(conn, party_id)
        stops = _check(party, people, plan, route_plan_id, route_version)
    except _Held as held:
        return {"outcome": "HELD", "reason": str(held), "party_id": party_id, "route_plan_id": route_plan_id}
    return {"outcome": "READY", "reason": None, "party_id": party_id, "route_plan_id": route_plan_id, "route_version": route_version,
            "rep_id": next(p["participant_id"] for p in people if p["role"] == "REPRESENTATIVE"), "stops": stops,
            "dropoff_ids": {who: f"STOP-{stop['sequence']}" for stop in stops for who in stop["participant_ids"]},
            "basis": Basis(canonical([party, people, plan]))}


async def is_unchanged(conn: AsyncConnection, found: dict) -> bool:
    return canonical(list(await _snapshot(conn, found["party_id"]))) == found["basis"].body


async def _snapshot(conn: AsyncConnection, party_id: str) -> tuple:
    """한 시점의 일행·참여자·경로. 잠그지 않는다."""
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read read only")
        party = await repo.row(conn, "select party_status, mode, route_version, st_y(origin::geometry) as lat, st_x(origin::geometry) as lng"
                                     " from parties where party_id = %s", party_id)
        people = await repo.rows(
            conn, "select m.participant_id, m.member_id, m.role, m.confirmed_route_version, st_y(m.dropoff::geometry) as lat,"
            " st_x(m.dropoff::geometry) as lng, u.status from party_members m left join members u using (member_id)"
            " where m.party_id = %s and m.invite_status = 'ACCEPTED' order by m.participant_id", party_id)
        plans = await repo.rows(
            conn, "select route_plan_id, route_version, status, stops from route_plans where party_id = %s"
            " and status not in ('EXPIRED', 'CANCELED') and route_version >= (select route_version from parties where party_id = %s)"
            " order by route_plan_id", party_id, party_id)
    return party, people, plans


def _check(party: dict | None, people: list[dict], plans: list[dict], route_plan_id: str, route_version: int) -> list[dict]:
    if not party or party["party_status"] != "ACTIVE":
        raise _Held("DATA_MISSING")
    if party["mode"] != "PARTY_ONLY":
        raise _Held("NOT_PARTY_ONLY")
    if ([(p["route_plan_id"], p["route_version"]) for p in plans] != [(route_plan_id, route_version)]
            or party["route_version"] != route_version):
        raise _Held("ROUTE_VERSION_CHANGED")
    if (party["lat"] is None or [p["role"] for p in people].count("REPRESENTATIVE") != 1
            or any(p["lat"] is None or p["status"] != "ACTIVE" for p in people)):
        raise _Held("DATA_MISSING")
    if plans[0]["status"] != "CONFIRMED" or any(p["confirmed_route_version"] != route_version for p in people):
        raise _Held("NOT_CONFIRMED")
    return _stops(plans[0]["stops"], {p["participant_id"]: (p["lat"], p["lng"]) for p in people})


def _stops(saved, dropoffs: dict[str, tuple]) -> list[dict]:
    """정차 한 곳은 하차 위치 하나이고, 모든 참여자가 한 번씩 나와야 한다."""
    if not isinstance(saved, list):
        raise _Held("STOPS_MISMATCH")
    stops, riders, places = [], [], []
    for sequence, stop in enumerate(saved, 1):
        ids = stop.get("participant_ids") if isinstance(stop, dict) else None
        if not (isinstance(ids, list) and ids and all(isinstance(i, str) and i in dropoffs for i in ids)
                and type(stop.get("sequence")) is int and stop["sequence"] == sequence and len({dropoffs[i] for i in ids}) == 1):
            raise _Held("STOPS_MISMATCH")
        stops.append({"sequence": sequence, "participant_ids": list(ids)})
        riders += ids
        places.append(dropoffs[ids[0]])
    if sorted(riders) != sorted(dropoffs) or len(set(places)) != len(places):
        raise _Held("STOPS_MISMATCH")
    return stops
