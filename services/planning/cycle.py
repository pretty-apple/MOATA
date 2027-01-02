"""한 장소의 계획을 한 번 계산한다: 한 시점의 스냅샷 → 예측 → 승차 지점과 목표 → 도착 시간 → 추천.

DB 연결은 읽을 때와 저장할 때만 쥔다. 보행·길찾기는 연결 없이 돌고, 저장하기 직전에 통제·지도·세대·기사 자격을 다시 본다.
실제 호출의 배차는 dispatch가 한다. 여기서는 운행을 만들지 않는다.
"""
import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import repository as repo
from planning import demand
from planning.contract import DEFAULTS, LEAD, LIFETIME_SECONDS, SLOT_SECONDS, VERSION, PlanningError, check_document
from planning.spatial import site_map
from planning.spatial.curb import generate, split_candidate_id
from planning.spatial.zones import build_zones
from planning.supply import calls, fleet, ledger

log = logging.getLogger("uvicorn.error")
LIFETIME = timedelta(seconds=LIFETIME_SECONDS)  # 계획의 유효 기간. 예측이 먼저 만료되면 그때까지다

ReadForecast = Callable[[AsyncConnection, str, datetime], Awaitable[dict | None]]


def window_start(now: datetime) -> datetime:
    """now에서 LEAD가 지난 뒤 처음 오는 5분 경계."""
    at = now + LEAD
    over = (at.minute * 60 + at.second) % SLOT_SECONDS + at.microsecond / 1_000_000
    return at if not over else at + timedelta(seconds=SLOT_SECONDS - over)


# 승객이 약속했거나 기사가 가고 있는 도로 구간의 자리. 수요가 움직여도 옮기지 않는다. 떠난 승객과 이미 늦은 질문의 자리는 지키지 않는다
PINNED = """
    with h as (select h.* from planning_call_holds h join calls c using (call_id) where h.event_venue_id = %(venue)s and c.status in ('REQUESTED', 'PROVISIONAL'))
    select place_id, offset_m from (
      select split_part(candidate_id, '@', 1) as place_id, split_part(candidate_id, '@', 2)::int as offset_m, sum(weight) as weight from (
        select candidate_id, 100 as weight from h where status = 'HELD'
        union all select candidate_id, 10 from zone_recommendations where event_venue_id = %(venue)s and closed_at is null and status = 'ACCEPTED' and plan_id is not null
        union all select alternative_id, 1 from h where alternative_id is not null and slot_at + interval '5 minutes' > clock_timestamp()) c
       where candidate_id like '%%@%%' group by 1, 2) w order by weight, offset_m"""


async def _snapshot(conn, venue_id: str, origins: list[str], read_forecast: ReadForecast) -> dict:
    """통제·호출·공급·지도·예측을 같은 시점에서 읽는다. 격리 수준을 여기서 정하므로 트랜잭션 밖에서 부른다."""
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read read only")
        now = await repo.clock(conn)
        saved = await repo.row(conn, "select control_version, blocks from planning_controls where event_venue_id = %s", venue_id)
        if not saved:
            raise PlanningError("CONTROL_UNKNOWN")  # 통제를 한 번도 읽지 못했으면 열려 있다고 보지 않는다
        last = await repo.row(conn, "select plan_id, generation from planning_runs where event_venue_id = %s order by generation desc limit 1", venue_id)
        points = await repo.rows(conn, "select distinct candidate_id from planning_targets where plan_id = %s", last["plan_id"]) if last else []
        offered = await repo.rows(conn, "select shift_id from zone_recommendations where event_venue_id = %s and closed_at is null", venue_id)
        pinned = await (await conn.execute(PINNED, {"venue": venue_id})).fetchall()
        accepted = await repo.rows(conn, "select distinct candidate_id from zone_recommendations where event_venue_id = %s and closed_at is null"
                                         " and status = 'ACCEPTED' and candidate_id is not null", venue_id)
        start, centers = window_start(now), await site_map.read_centers(conn, origins)
        found = await site_map.read_places(conn, venue_id)
        ledger = await calls.read_ledger(conn, venue_id, start, centers, found)
        return {"now": now, "start": start, "control_version": saved["control_version"], "generation": last["generation"] + 1 if last else 1,
                "centers": centers, "previous": dict(filter(None, (split_candidate_id(p["candidate_id"]) for p in points))), "pinned": dict(pinned),
                "map": await site_map.read(conn, found, start, saved["blocks"], calls.proposals_of(ledger)), "fleet": await fleet.read(conn, now, centers),
                "offered": {r["shift_id"] for r in offered}, "ledger": ledger, "asked": await calls.read_asked(conn, venue_id),
                "accepted": [r["candidate_id"] for r in accepted], "forecast": await read_forecast(conn, venue_id, now)}


def _forecast_doc(venue_id: str, s: Mapping) -> dict:
    """구역 계산이 받는 문서. 예측이 있으면 그 시한을 넘겨 쓰지 않는다."""
    found = demand.compose(s["forecast"], s["start"], list(s["centers"]), s["ledger"])
    rows, until = found.pop("rows"), found.pop("valid_until")
    doc = {"stage": "forecast", "rows": rows, "context": {
        **found, "version": VERSION, "dispatch_enabled": False, "plan_id": found["forecast_id"], "venue_id": venue_id, "generation": s["generation"],
        "control_version": s["control_version"], "map_version": s["map"]["map_version"], "fleet_id": s["fleet"]["snapshot_id"], "issued_at": utc_z(s["now"]),
        "valid_until": utc_z(min(s["now"] + LIFETIME, until or s["now"] + LIFETIME)), "bucket_at": utc_z(s["start"]), "origins": list(s["centers"])}}
    check_document(doc, "forecast")
    return doc


async def run(connect, venue_id: str, origins: list[str], read_forecast: ReadForecast, estimate, *, walk=site_map.find_walk, settings: Mapping | None = None):
    """(zones 문서, Decision, 계산한 뒤 달라진 것이 있었는지). 저장하지 못할 이유가 있으면 PlanningError이고 아무것도 저장하지 않는다.

    read_forecast는 demand.read, estimate는 dispatch.eta의 것이다.
    settings는 DEFAULTS의 값만 바꿀 수 있다. 세대나 통제 버전을 바꾸면 옛 스냅샷이 새 계획으로 저장된다.
    """
    settings = {**DEFAULTS, **(settings or {})}  # 부른 쪽이 계산하는 동안 고쳐도 바뀌지 않게 지금 값을 쓴다
    if unknown := set(settings) - set(DEFAULTS):
        raise ValueError(f"모르는 설정: {sorted(unknown)}")
    async with connect() as conn:
        s = await _snapshot(conn, venue_id, origins, read_forecast)
    doc = await asyncio.to_thread(_forecast_doc, venue_id, s)  # 호출이 많으면 오래 걸린다. 통제 반영이 멈추지 않게 한다
    geo = await site_map.build(s["map"], s["centers"], walk)
    spots = await asyncio.to_thread(generate, doc, geo, s["previous"], s["pinned"])
    await site_map.measure(spots, s["centers"], walk)
    walks = await site_map.measure_calls({c["call"]: c["point"] for c in s["ledger"]}, geo, spots, walk)
    doc["rows"] = [{**r, "parties": [{**p, "walks": walks[p["id"]]} if p["id"] in walks else p for p in r["parties"]]} for r in doc["rows"]]
    # 팀이 많으면 몇 초가 걸린다. 그동안 통제 반영이 멈추지 않게 다른 스레드에서 돌린다
    zones = await asyncio.to_thread(build_zones, doc, settings, geo, generated=spots, asked=s["asked"], accepted=s["accepted"])
    supply = await fleet.locate(s["fleet"], zones, estimate, s["now"], s["offered"])
    basis = {"start": s["start"], "centers": s["centers"], "ledger": s["ledger"], "free": s["map"]["free"], "settings": settings}
    async with connect() as conn:
        zones, made, is_partial = await ledger.publish(conn, zones, supply, basis)
    log.info("승차 지점 계획: %s 세대 %d, %s, 목표 %d대, 확보 %d대, 새 추천 %d건, 후보 부족 %d대", venue_id, s["generation"], "예측 사용" if doc["context"]["forecast_id"] else "실제 호출만",
             *(sum(r[k] for r in made.rows) for k in ("target", "secured")), len(made.offers), sum(r["no_candidate"] for r in made.rows))
    return zones, made, is_partial
