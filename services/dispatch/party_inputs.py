"""전원이 확인한 일행 전용 경로를 저장된 하차 순서 그대로 읽는다 (#297). 읽기만 하며 순서를 만들거나 고치지 않는다.

outcome은 READY 또는 HELD다. 접수된 호출(P07)에서 시작하면 read_for_call을 쓴다. 비용을 붙이는 일(#288)은 여기서 하지 않는다.
결과를 쓰기 직전에 is_unchanged로 다시 대조한다. 그 뒤에 바뀌는 것은 결과를 쓰는 쪽이 잠그고 막아야 한다.
"""
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from psycopg import AsyncConnection

from dispatch import repository as repo
from dispatch.basis import canonical


@dataclass(frozen=True)
class Basis:
    """회원과 좌표가 들어 있어 출력에 보이지 않는다. call_id가 있으면 호출까지 함께 대조한다."""
    body: str = field(repr=False)
    call_id: str | None = field(default=None, repr=False)


class _Held(Exception):
    pass


async def read(conn: AsyncConnection, party_id: str, route_plan_id: str, route_version: int) -> dict:
    """conn은 트랜잭션 밖이어야 한다."""
    ids = {"party_id": party_id, "route_plan_id": route_plan_id}
    try:
        party, people, plans = await _snapshot(conn, party_id)
        stops = _check(party, people, plans, route_plan_id, route_version)
    except _Held as held:
        return {"outcome": "HELD", "reason": str(held), **ids}
    return _ready(ids, route_version, people, stops, canonical([party, people, plans]))


async def read_for_call(conn: AsyncConnection, call_id: str) -> dict:
    """접수된 일행 전용 호출의 경로. 일행과 경로는 저장된 호출에서, 버전은 같은 시점의 경로에서 읽는다. conn은 트랜잭션 밖이어야 한다."""
    call, party, people, plans = await _call_snapshot(conn, call_id)
    ids = {"call_id": call_id, "party_id": call and call["party_id"], "route_plan_id": call and call["route_plan_id"]}
    try:
        _check_call(call, people)
        route_version = next((p["route_version"] for p in plans if p["route_plan_id"] == call["route_plan_id"]), None)
        stops = _check(party, people, plans, call["route_plan_id"], route_version)
    except _Held as held:
        return {"outcome": "HELD", "reason": str(held), **ids}
    return _ready(ids, route_version, people, stops, canonical([call, party, people, plans]), call_id)


async def is_unchanged(conn: AsyncConnection, found: dict) -> bool:
    """HELD는 대조할 근거가 없어 언제나 False다. read_for_call의 결과면 호출과 경로를 한 시점에서 함께 다시 읽는다."""
    if found["outcome"] != "READY":
        return False
    basis = found["basis"]
    now = await (_snapshot(conn, found["party_id"]) if basis.call_id is None else _call_snapshot(conn, basis.call_id))
    return canonical(list(now)) == basis.body


def _ready(ids: dict, route_version: int, people: list[dict], stops: list[dict], body: str | None, call_id: str | None = None) -> dict:
    """body가 None이면 나중에 대조할 수 없으므로 READY로 내보내지 않는다."""
    if body is None:
        return {"outcome": "HELD", "reason": "DATA_MISSING", **ids}
    return {"outcome": "READY", "reason": None, **ids, "route_version": route_version,
            "rep_id": next(p["participant_id"] for p in people if p["role"] == "REPRESENTATIVE"), "stops": stops,
            "dropoff_ids": {who: f"STOP-{stop['sequence']}" for stop in stops for who in stop["participant_ids"]}, "basis": Basis(body, call_id)}


@asynccontextmanager
async def _one_moment(conn: AsyncConnection) -> AsyncIterator[None]:
    """안에서 읽는 것은 모두 한 시점의 값이다. 잠그지 않는다."""
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read read only")
        yield


async def _snapshot(conn: AsyncConnection, party_id: str) -> tuple:
    async with _one_moment(conn):
        return await _load_party(conn, party_id)


async def _call_snapshot(conn: AsyncConnection, call_id: str) -> tuple:
    async with _one_moment(conn):
        call = await repo.row(conn, "select c.call_id, c.party_id, c.route_plan_id, c.mode, c.status, c.version, c.dispatch_generation, k.headcount"
                                    " from calls c left join call_conditions k using (call_id) where c.call_id = %s", call_id)
        return call, *await _load_party(conn, call and call["party_id"])


async def _load_party(conn: AsyncConnection, party_id: str | None) -> tuple:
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


def _check_call(call: dict | None, people: list[dict]) -> None:
    """호출이 이 경로를 가리킬 수 있는지만 본다. 버전과 배차 세대는 is_unchanged가 대조하고, 마감은 배차가 따로 판단한다."""
    if not call:
        raise _Held("DATA_MISSING")
    if call["mode"] != "PARTY_ONLY":
        raise _Held("NOT_PARTY_ONLY")
    if call["status"] != "REQUESTED":
        raise _Held("NOT_REQUESTED")
    if call["route_plan_id"] is None or call["headcount"] is None:
        raise _Held("DATA_MISSING")
    if call["headcount"] != len(people):
        raise _Held("HEADCOUNT_MISMATCH")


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
