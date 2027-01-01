"""한 장소의 계획을 한 번 계산한다: 한 시점의 스냅샷 → 예측 → 승차 지점과 목표 → 도착 시간 → 추천.

DB 연결은 읽을 때와 저장할 때만 쥔다. 예측·보행·길찾기는 연결 없이 돌고, 저장하기 직전에 통제·지도·세대·기사 자격을 다시 본다.
실제 호출의 배차는 dispatch가 한다. 여기서는 운행을 만들지 않는다.
"""
import asyncio
import copy
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta

from core.http import utc_z
from dispatch import repository as repo
from planning.contract import DEFAULTS, LIFETIME_SECONDS, SLOT_SECONDS, PlanningError, check_document
from planning.spatial import site_map
from planning.spatial.curb import generate, split_candidate_id
from planning.spatial.zones import build_zones
from planning.supply import calls, fleet, ledger

log = logging.getLogger("uvicorn.error")
LIFETIME = timedelta(seconds=LIFETIME_SECONDS)  # 예측이 계획의 유효 기간으로 적을 수 있는 가장 긴 시간
LEAD = timedelta(minutes=10)  # 추천받은 차가 올 시간. 이보다 가까운 구간은 이미 앞에서 계산했다

Forecast = Callable[[dict], Awaitable[dict]]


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


async def _snapshot(conn, venue_id: str, origins: list[str]) -> dict:
    """통제·호출·공급·지도를 같은 시점에서 읽는다. 격리 수준을 여기서 정하므로 트랜잭션 밖에서 부른다."""
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read read only")
        now = await repo.clock(conn)
        saved = await repo.row(conn, "select control_version, blocks from planning_controls where event_venue_id = %s", venue_id)
        if not saved:
            raise PlanningError("CONTROL_UNKNOWN")  # 통제를 한 번도 읽지 못했으면 열려 있다고 보지 않는다
        last = await repo.row(conn, "select plan_id, generation from planning_runs where event_venue_id = %s order by generation desc limit 1", venue_id)
        points = await repo.rows(conn, "select distinct candidate_id from planning_targets where plan_id = %s", last["plan_id"]) if last else []
        pinned = await (await conn.execute(PINNED, {"venue": venue_id})).fetchall()
        start, centers = window_start(now), await site_map.read_centers(conn, origins)
        found = await site_map.read_places(conn, venue_id)
        ledger = await calls.read_ledger(conn, venue_id, start, centers, found)
        return {"now": now, "start": start, "control_version": saved["control_version"], "generation": last["generation"] + 1 if last else 1,
                "centers": centers, "previous": dict(filter(None, (split_candidate_id(p["candidate_id"]) for p in points))), "pinned": dict(pinned),
                "map": await site_map.read(conn, found, start, saved["blocks"], calls.proposals_of(ledger)), "fleet": await fleet.read(conn, now),
                "ledger": ledger, "assigned": await calls.read_assigned(conn, venue_id), "asked": await calls.read_asked(conn, venue_id)}


def _request(venue_id: str, s: Mapping) -> dict:
    """예측에 넘기는 값. 답의 context가 이 값과 같아야 받는다."""
    return {"venue_id": venue_id, "generation": s["generation"], "control_version": s["control_version"], "map_version": s["map"]["map_version"],
            "fleet_id": s["fleet"]["snapshot_id"], "issued_at": utc_z(s["now"]), "bucket_at": utc_z(s["start"]), "origins": list(s["centers"])}


async def run(connect, venue_id: str, origins: list[str], forecast: Forecast, estimate, *, walk=site_map.find_walk, settings: Mapping | None = None,
              is_dropped: Callable[[], bool] = lambda: False):
    """(zones 문서, Decision, 계산한 뒤 달라진 것이 있었는지). 저장하지 못할 이유가 있으면 PlanningError이고 아무것도 저장하지 않는다.

    forecast에는 {context, ledger, assigned}를 넘기고 forecast 문서를 받는다. estimate는 dispatch.eta의 것이다.
    settings는 DEFAULTS의 값만 바꿀 수 있다. 세대나 통제 버전을 바꾸면 옛 스냅샷이 새 계획으로 저장된다.
    is_dropped가 참이 된 회차는 취소에 응하지 않고 늦게 끝나도 저장하지 않는다.
    """
    settings = {**DEFAULTS, **(settings or {})}  # 부른 쪽이 계산하는 동안 고쳐도 바뀌지 않게 지금 값을 쓴다
    if unknown := set(settings) - set(DEFAULTS):
        raise ValueError(f"모르는 설정: {sorted(unknown)}")
    async with connect() as conn:
        s = await _snapshot(conn, venue_id, origins)
    asked = _request(venue_id, s)
    # 받은 쪽이 고쳐도 비교할 원본이 바뀌지 않게 사본을 넘긴다
    doc = copy.deepcopy(await forecast(copy.deepcopy({"context": asked, "ledger": calls.hide(s["ledger"]), "assigned": s["assigned"]})))
    context = check_document(doc, "forecast")
    if any(context.get(k) != v for k, v in asked.items()):
        raise PlanningError("FORECAST_MISMATCH")
    doc = calls.put_back(doc, s["ledger"])
    geo = await site_map.build(s["map"], s["centers"], walk)
    spots = generate(doc, geo, s["previous"], s["pinned"])
    await site_map.measure(spots, s["centers"], walk)
    walks = await site_map.measure_calls({c["call"]: c["point"] for c in s["ledger"]}, geo, spots, walk)
    doc["rows"] = [{**r, "parties": [{**p, "walks": walks[p["id"]]} if p["id"] in walks else p for p in r["parties"]]} for r in doc["rows"]]
    # 팀이 많으면 몇 초가 걸린다. 그동안 통제 반영이 멈추지 않게 다른 스레드에서 돌린다
    zones = await asyncio.to_thread(build_zones, doc, settings, geo, generated=spots, asked=s["asked"])
    supply = await fleet.locate(s["fleet"], zones, estimate, s["now"])
    if is_dropped():
        raise PlanningError("DROPPED")
    basis = {"start": s["start"], "centers": s["centers"], "ledger": s["ledger"], "free": s["map"]["free"], "settings": settings}
    async with connect() as conn:
        zones, made, is_partial = await ledger.publish(conn, zones, supply, basis)
    log.info("승차 지점 계획: %s 세대 %d, 목표 %d대, 확보 %d대, 새 추천 %d건, 후보 부족 %d대", venue_id, context["generation"],
             *(sum(r[k] for r in made.rows) for k in ("target", "secured")), len(made.offers), sum(r["no_candidate"] for r in made.rows))
    return zones, made, is_partial
